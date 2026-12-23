import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from http.client import HTTPException as HTTPProtocolError
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, build_opener

from pydantic import JsonValue

from .auth import NoRedirect

DOUBAN_API = "https://m.douban.com/rexxar/api/v2"
PTGEN_API = "https://cspt.top/api/ptgen/query"
TVMAZE_API = "https://api.tvmaze.com"
DOUBAN_ID = re.compile(r"[0-9]{1,20}")
COMPLETE = re.compile(r"(?:已?完结|已播完|已更完|全[1-9][0-9]*集|[1-9][0-9]*集全)")
AIRING = re.compile(r"(?:更新|更新至|更至)(?:第)?([1-9][0-9]*)集")


class ProviderError(RuntimeError):
    def __init__(self, provider: str, status: int | None = None) -> None:
        super().__init__(
            f"{provider} request failed"
            if status is None
            else f"{provider} returned HTTP {status}"
        )
        self.status = status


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


def reject_nonfinite_number(_value: str) -> None:
    raise ValueError("Non-finite JSON number")


def request_json(
    url: str, provider: str, *, data: dict[str, str] | None = None
) -> JsonValue:
    headers = {"Accept": "application/json", "User-Agent": "Mozilla/5.0"}
    payload = None
    if data is not None:
        payload = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    else:
        headers["Referer"] = "https://movie.douban.com/tv/"
    request = Request(url, data=payload, headers=headers)
    try:
        with build_opener(NoRedirect()).open(request, timeout=7) as response:
            body = response.read(1_000_001)
        if len(body) > 1_000_000:
            raise ValueError("Response is too large")
        return json.loads(body, parse_constant=reject_nonfinite_number)
    except HTTPError as exc:
        exc.close()
        raise ProviderError(provider, exc.code) from None
    except (OSError, ValueError, RecursionError, HTTPProtocolError):
        raise ProviderError(provider) from None


def fetch_chart(source_type: str) -> list[dict]:
    query = urlencode(
        {
            "start": 0,
            "limit": 20,
            "category": "tv",
            "type": source_type,
            "include_short_drama": "true",
        }
    )
    body = request_json(f"{DOUBAN_API}/subject/recent_hot/tv?{query}", "Douban")
    if (
        not isinstance(body, dict)
        or body.get("type") != source_type
        or not isinstance(body.get("items"), list)
    ):
        raise ProviderError("Douban chart")
    items = body["items"][:20]
    if not items and body.get("total") != 0:
        raise ProviderError("Douban chart")
    for item in items:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not DOUBAN_ID.fullmatch(item["id"])
            or not isinstance(item.get("title"), str)
            or not item["title"].strip()
        ):
            raise ProviderError("Douban chart")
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
    total = item.get("episodes_count") if type(item.get("episodes_count")) is int and item.get("episodes_count") > 0 else None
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
    show = candidate.get("show") if isinstance(candidate.get("show"), dict) else candidate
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
    today = now.date()
    dates = [_parse_airdate(episode.get("airdate")) for episode in target]
    valid_dates = [value for value in dates if value is not None]
    future = any(value is not None and value > today for value in dates)
    numbers = {episode.get("number") for episode in target if type(episode.get("number")) is int}
    total = item.get("episodes_count") if type(item.get("episodes_count")) is int and item.get("episodes_count") > 0 else len(target)
    complete_numbers = bool(total and numbers.issuperset(range(1, total + 1)))
    last = max(valid_dates).isoformat() if valid_dates else None
    status = show.get("status")
    ended = _parse_airdate(show.get("ended"))
    ended_show = status == "Ended" and ended is not None and ended <= today
    completed = not future and complete_numbers and (ended_show or len(target) >= total)
    state = "completed" if completed else ("pending" if future or numbers else "unknown")
    return CompletionResult(completed, state, _label(item), "tvmaze", total, str(show.get("id")), last)


def fetch_tvmaze_completion(item: dict, now: datetime, external_show_id: str | None = None) -> CompletionResult:
    show: dict | None = None
    if external_show_id:
        body = request_json(f"{TVMAZE_API}/shows/{quote(external_show_id, safe='')}?embed=episodes", "TVMaze")
        show = body if isinstance(body, dict) else None
    else:
        for term in _title_terms(item)[:5]:
            body = request_json(f"{TVMAZE_API}/search/shows?{urlencode({'q': term})}", "TVMaze")
            if not isinstance(body, list):
                continue
            matches = [candidate for candidate in body if isinstance(candidate, dict) and _candidate_matches(item, candidate)]
            if len(matches) == 1:
                candidate = matches[0].get("show")
                if isinstance(candidate, dict) and candidate.get("id") is not None:
                    show_body = request_json(f"{TVMAZE_API}/shows/{quote(str(candidate['id']), safe='')}?embed=episodes", "TVMaze")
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
        if type(number) in (int, float) and 0 < number <= 10:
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
