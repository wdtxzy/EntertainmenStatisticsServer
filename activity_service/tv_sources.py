import json
import logging
import re
import unicodedata
from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from threading import Lock
from time import monotonic, sleep
from urllib.parse import quote, urlencode, urlsplit

from pydantic import JsonValue

from . import http_client
from .periods import SHANGHAI

log = logging.getLogger("uvicorn.error.activity")

DOUBAN_API = "https://m.douban.com/rexxar/api/v2"
CHART_LIMIT = 20
PTGEN_API = "https://cspt.top/api/ptgen/query"
TVMAZE_API = "https://api.tvmaze.com"
DOUBAN_ID = re.compile(r"[0-9]{1,20}")
COMPLETE = re.compile(r"(?:已?完结|已播完|已更完|全[1-9][0-9]*集|[1-9][0-9]*集全)")
AIRING = re.compile(r"(?:更新|更新至|更至)(?:第)?([1-9][0-9]*)集")


class ProviderError(RuntimeError):
    def __init__(self, provider: str, status: int | None = None, retry_after: float = 0) -> None:
        super().__init__(
            f"{provider} request failed"
            if status is None
            else f"{provider} returned HTTP {status}"
        )
        self.status = status
        self.retry_after = retry_after


def retry_seconds(value: str) -> float:
    try:
        if value.isdecimal():
            return float(int(value))
        return max(0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return 0


@dataclass
class Stage:
    expected: int
    received: int = 0
    limited: int = 0


_stage: ContextVar[Stage | None] = ContextVar("tv_stage", default=None)


@contextmanager
def stage(name: str, expected: int) -> Iterator[Stage]:
    stats = Stage(expected)
    binding = _stage.set(stats)
    start = monotonic()
    success_at = None
    try:
        yield stats
        success_at = datetime.now(SHANGHAI).isoformat()
    finally:
        _stage.reset(binding)
        log.info(
            "tv_refresh stage=%s success_at=%s seconds=%.3f missing_rate=%.3f rate_limited=%d",
            name, success_at, monotonic() - start,
            1 - stats.received / expected if expected else 0, stats.limited,
        )


class TVMazeThrottle:
    """One budget across refresh workers and the notification scanner."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.next_request = 0.0
        self.blocked_until = 0.0

    def wait(self) -> None:
        while True:
            with self.lock:
                now = monotonic()
                if self.blocked_until > now:
                    raise ProviderError("TVMaze", 429, self.blocked_until - now)
                remaining = self.next_request - now
                if remaining <= 0:
                    self.next_request = now + 1 / 1.5
                    return
            # A 429 from another in-flight request must be able to interrupt
            # this queue before the next caller takes a slot.
            sleep(remaining)

    def block(self, delay: float) -> None:
        with self.lock:
            self.blocked_until = max(self.blocked_until, monotonic() + max(10, delay))


_throttle = TVMazeThrottle()


@dataclass
class _Batch:
    lock: Lock = field(default_factory=Lock)
    requests: dict[str, Future[JsonValue]] = field(default_factory=dict)


_batch: ContextVar[_Batch | None] = ContextVar("tvmaze_batch", default=None)


@contextmanager
def tvmaze_batch() -> Iterator[None]:
    # Reuse both successes and failures across the old push check and new
    # schedule matcher. ordered_fetch copies this context to all worker threads.
    binding = _batch.set(_Batch())
    try:
        yield
    finally:
        _batch.reset(binding)


def _tvmaze(path: str) -> JsonValue:
    url = TVMAZE_API + path
    batch = _batch.get()
    if batch is None:
        return request_json(url, "TVMaze")
    with batch.lock:
        pending = batch.requests.get(path)
        if pending is None:
            future: Future[JsonValue] = Future()
            batch.requests[path] = future
    if pending is not None:
        return pending.result()
    try:
        future.set_result(request_json(url, "TVMaze"))
    except BaseException as exc:
        future.set_exception(exc)
        raise
    return future.result()


def search_tvmaze(term: str) -> JsonValue:
    return _tvmaze(f"/search/shows?{urlencode({'q': term})}")


def tvmaze_show(show_id: str) -> JsonValue:
    return _tvmaze(f"/shows/{quote(show_id, safe='')}?embed[]=episodes&embed[]=seasons&embed[]=akas")


@dataclass(frozen=True)
class CompletionResult:
    completed: bool
    state: str
    label: str
    source: str
    episodes_count: int | None = None
    external_show_id: str | None = None
    last_episode_airdate: str | None = None


def _label(item: dict) -> str:
    value = item.get("episodes_info")
    return value.strip() if isinstance(value, str) else ""


def douban_url(douban_id: str) -> str:
    return f"https://movie.douban.com/subject/{douban_id}/"


def request_json(
    url: str, provider: str, *, data: dict[str, str] | None = None
) -> JsonValue:
    headers = {"Accept": "application/json", "User-Agent": "Mozilla/5.0"}
    payload = None
    if data is not None:
        payload = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    elif provider == "Douban":
        headers["Referer"] = "https://movie.douban.com/tv/"
    if provider == "TVMaze":
        _throttle.wait()
        headers["User-Agent"] = "ActivityStatistics/1.0"
    try:
        return http_client.request_json(
            provider.lower(), "POST" if data is not None else "GET", url,
            headers=headers, body=payload, timeout=7, max_bytes=1_000_000, retries=0,
        )
    except http_client.ExternalError as exc:
        delay = retry_seconds(exc.retry_after)
        if exc.status == 429:
            if (stats := _stage.get()) is not None:
                stats.limited += 1
            if provider == "TVMaze":
                _throttle.block(delay)
        raise ProviderError(provider, exc.status if exc.kind == "http_status" else None, delay) from None


def fetch_chart(source_type: str) -> list[dict]:
    query = urlencode(
        {
            "start": 0,
            "limit": CHART_LIMIT,
            "category": "tv",
            "type": source_type,
            "include_short_drama": "true",
        }
    )
    body = request_json(f"{DOUBAN_API}/subject/recent_hot/tv?{query}", "Douban")
    if not isinstance(body, dict) or body.get("type") != source_type:
        raise ProviderError("Douban chart")
    entries = body.get("items")
    if not isinstance(entries, list) or (not entries and body.get("total") != 0):
        raise ProviderError("Douban chart")
    items: list[dict] = []
    for item in entries[:CHART_LIMIT]:
        if not isinstance(item, dict):
            raise ProviderError("Douban chart")
        show_id, title = item.get("id"), item.get("title")
        if not (isinstance(show_id, str) and DOUBAN_ID.fullmatch(show_id)
                and isinstance(title, str) and title.strip()):
            raise ProviderError("Douban chart")
        items.append(item)
    return items


def fetch_detail(douban_id: str) -> dict:
    body = request_json(f"{DOUBAN_API}/tv/{douban_id}", "Douban")
    if not isinstance(body, dict) or body.get("id") != douban_id:
        raise ProviderError("Douban show")
    return body


def episode_status(item: dict) -> tuple[bool, str]:
    label = _label(item)
    marker = "".join(unicodedata.normalize("NFKC", label).split())
    if item.get("is_released") is False:
        return False, label
    if COMPLETE.fullmatch(marker):
        return True, label
    airing = AIRING.fullmatch(marker)
    total = item.get("episodes_count")
    return bool(airing and type(total) is int and int(airing[1]) == total), label


def explicit_completion(item: dict) -> CompletionResult:
    label = _label(item)
    marker = "".join(unicodedata.normalize("NFKC", label).split())
    count = item.get("episodes_count")
    total = count if type(count) is int and count > 0 else None
    if item.get("is_released") is False:
        return CompletionResult(False, "pending", label, "douban", total)
    if COMPLETE.fullmatch(marker):
        return CompletionResult(True, "completed", label, "douban", total)
    airing = AIRING.fullmatch(marker)
    if airing and total is not None and int(airing[1]) >= total:
        return CompletionResult(True, "completed", label, "douban", total)
    if airing and total is not None and int(airing[1]) < total:
        return CompletionResult(False, "pending", label, "douban", total)
    return CompletionResult(False, "unknown", label, "douban", total)


def _normalized(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


def _title_terms(item: dict) -> list[str]:
    terms: list[str] = []
    for key in ("original_title", "title"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            terms.append(value.strip())
    aliases = item.get("aka")
    if isinstance(aliases, list):
        terms.extend(value.strip() for value in aliases if isinstance(value, str) and value.strip())
    return list(dict.fromkeys(terms))


def _country_matches(item: dict, show: dict) -> bool:
    countries = item.get("countries")
    country_names = {
        value.get("name") for value in countries if isinstance(value, dict) and isinstance(value.get("name"), str)
    } if isinstance(countries, list) else set()
    expected = {value for value in country_names if value}
    show_country = show.get("network", {}).get("country") if isinstance(show.get("network"), dict) else None
    show_country = show_country.get("name") if isinstance(show_country, dict) else None
    if not expected or not show_country:
        return True
    return show_country in expected


def _year_matches(item: dict, show: dict) -> bool:
    year = item.get("year")
    premiered = show.get("premiered")
    if not isinstance(year, str) or not premiered or not isinstance(premiered, str):
        return True
    return year[:4] == premiered[:4]


def _candidate_matches(item: dict, candidate: dict) -> bool:
    nested = candidate.get("show")
    show = nested if isinstance(nested, dict) else candidate
    name = show.get("name")
    if not isinstance(name, str):
        return False
    terms = {_normalized(term) for term in _title_terms(item)}
    if terms and _normalized(name) not in terms:
        return False
    return _country_matches(item, show) and _year_matches(item, show)


def _season_number(item: dict) -> int | None:
    match = re.search(r"第\s*([1-9][0-9]*)\s*季", str(item.get("title", "")))
    return int(match[1]) if match else None


def _parse_airdate(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _tvmaze_result(item: dict, show: dict, now: datetime) -> CompletionResult:
    embedded = show.get("_embedded")
    episodes = embedded.get("episodes") if isinstance(embedded, dict) else None
    if not isinstance(episodes, list):
        return CompletionResult(False, "unknown", _label(item), "tvmaze", item.get("episodes_count"), str(show.get("id")))
    season = _season_number(item)
    regular = [
        episode for episode in episodes
        if isinstance(episode, dict) and episode.get("type") != "special" and isinstance(episode.get("season"), int)
    ]
    if season is None:
        seasons = sorted({episode["season"] for episode in regular})
        season = seasons[-1] if seasons else None
    target = [episode for episode in regular if episode.get("season") == season]
    if not target:
        return CompletionResult(False, "unknown", _label(item), "tvmaze", item.get("episodes_count"), str(show.get("id")))
    today = now.astimezone(SHANGHAI).date() if now.tzinfo else now.date()
    dates = [_parse_airdate(episode.get("airdate")) for episode in target]
    valid_dates = [value for value in dates if value is not None]
    future = any(value is None or value > today for value in dates)
    numbers = {episode["number"] for episode in target if type(episode.get("number")) is int}
    count = item.get("episodes_count")
    # A weekly feed can stop at the most recently aired episode. Never
    # infer the total from its length, or trust contradictory season orders.
    total = count if type(count) is int and count > 0 else None
    seasons_data = embedded.get("seasons") if isinstance(embedded, dict) else None
    if isinstance(seasons_data, list):
        for entry in seasons_data:
            if isinstance(entry, dict) and entry.get("number") == season:
                order = entry.get("episodeOrder")
                if type(order) is int and order > 0:
                    total = max(total or 0, order)
    complete_numbers = (
        total is not None
        and len(target) == len(numbers) == total
        and min(numbers) == 1
        and max(numbers) == total
    )
    aired = [d for d in valid_dates if d <= today]
    last = max(aired).isoformat() if aired else None
    completed = not future and complete_numbers
    state = "completed" if completed else ("pending" if future or numbers else "unknown")
    return CompletionResult(completed, state, _label(item), "tvmaze", total, str(show.get("id")), last)


def fetch_tvmaze_completion(item: dict, now: datetime, external_show_id: str | None = None) -> CompletionResult:
    show: dict | None = None
    if external_show_id:
        body = tvmaze_show(external_show_id)
        show = body if isinstance(body, dict) else None
    else:
        for term in _title_terms(item)[:5]:
            body = search_tvmaze(term)
            if not isinstance(body, list):
                continue
            matches = [candidate for candidate in body if isinstance(candidate, dict) and _candidate_matches(item, candidate)]
            if len(matches) == 1:
                candidate = matches[0].get("show")
                if isinstance(candidate, dict) and candidate.get("id") is not None:
                    show_body = tvmaze_show(str(candidate["id"]))
                    if isinstance(show_body, dict):
                        show = show_body
                        break
    if show is None:
        return CompletionResult(False, "unknown", _label(item), "tvmaze", item.get("episodes_count"))
    return _tvmaze_result(item, show, now)


def poster_url(item: dict) -> str | None:
    pic = item.get("pic")
    if isinstance(pic, dict):
        value = pic.get("large") or pic.get("normal")
        if isinstance(value, str) and value.startswith("https://"):
            try:
                if urlsplit(value).hostname:
                    return value
            except ValueError:
                pass
    return None


def rating_value(item: dict) -> float | None:
    rating = item.get("rating")
    if isinstance(rating, dict):
        number = rating.get("value")
        if (type(number) is int or type(number) is float) and 0 < number <= 10:
            return number
    return None


def fetch_ptgen(douban_id: str, token: str) -> JsonValue:
    body = request_json(
        f"{PTGEN_API}/{quote(token, safe='')}",
        "PTGen",
        data={"url": douban_url(douban_id)},
    )
    if isinstance(body, dict):
        if body.get("success") is False or body.get("ok") is False:
            raise ProviderError("PTGen")
        if body.get("code") not in (None, 0, 200, "0", "200"):
            raise ProviderError("PTGen")
        # Deployments may return a data envelope, raw metadata, or a formatted description.
        body = body.get("data", body)
    if not isinstance(body, (dict, list, str)) or not body:
        raise ProviderError("PTGen")
    serialized = json.dumps(body, ensure_ascii=False)
    if token in serialized or quote(token, safe="") in serialized:
        raise ProviderError("PTGen")
    return body
