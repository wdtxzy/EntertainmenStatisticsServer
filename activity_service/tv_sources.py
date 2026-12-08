import json
import re
import unicodedata
from http.client import HTTPException as HTTPProtocolError
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, build_opener

from pydantic import JsonValue

from .auth import NoRedirect

DOUBAN_API = "https://m.douban.com/rexxar/api/v2"
PTGEN_API = "https://cspt.top/api/ptgen/query"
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
    value = item.get("episodes_info")
    label = value.strip() if isinstance(value, str) else ""
    marker = "".join(unicodedata.normalize("NFKC", label).split())
    if item.get("is_released") is False:
        return False, label
    if COMPLETE.fullmatch(marker):
        return True, label
    airing = AIRING.fullmatch(marker)
    total = item.get("episodes_count")
    return bool(airing and type(total) is int and int(airing[1]) == total), label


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
