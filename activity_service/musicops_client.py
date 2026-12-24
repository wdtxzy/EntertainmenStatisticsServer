"""Typed reads of the MusicOps v1.0.22 personal listening API."""

from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from math import ceil
from typing import Annotated, Literal, TypeVar
from urllib.parse import urlencode

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
)

from . import http_client
from .config import MusicOpsConfig
from .models import CalendarDate
from .periods import SHANGHAI


class MusicOpsError(Exception):
    pass


class Unavailable(MusicOpsError):
    pass


class ReauthRequired(MusicOpsError):
    pass


class BadRequest(MusicOpsError):
    def __init__(self, field: str):
        self.field = field
        super().__init__(field)


class RateLimited(MusicOpsError):
    def __init__(self, retry_after: int):
        self.retry_after = retry_after
        super().__init__(retry_after)


def _retry_after(header: str) -> int:
    if header.isascii() and header.isdigit() and len(header) <= 9:
        return int(header)
    try:
        deadline = parsedate_to_datetime(header)
        return max(0, ceil((deadline - datetime.now(UTC)).total_seconds()))
    except (OverflowError, TypeError, ValueError):
        return 60


class DTO(BaseModel):
    model_config = ConfigDict(strict=True)


class Success(DTO):
    ok: bool

    @field_validator("ok")
    @classmethod
    def require_success(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Unsuccessful response")
        return value


def _timestamp(value: str) -> str:
    if datetime.fromisoformat(value).tzinfo is None:
        raise ValueError("Expected timestamp with UTC offset")
    return value


Timestamp = Annotated[str, AfterValidator(_timestamp)]
Seconds = Annotated[int, Field(ge=0, le=86400)]
Count = Annotated[int, Field(ge=0, le=2**63 - 1)]


class Profile(DTO):
    user_id: str = Field(min_length=1)
    username: str
    display_name: str
    timezone: Literal["Asia/Shanghai"]
    sources: list[str]
    first_date: CalendarDate | None
    last_played_at: Timestamp | None


class ProfileResponse(Success):
    profile: Profile


class ListeningDay(DTO):
    date: CalendarDate
    duration_seconds: Seconds
    play_count: Count
    finalized: bool
    updated_at: Timestamp


class DaysResponse(Success):
    timezone: Literal["Asia/Shanghai"]
    start: CalendarDate = Field(alias="from")
    end: CalendarDate = Field(alias="to")
    total_duration_seconds: Count
    total_play_count: Count
    days: list[ListeningDay] = Field(max_length=366)


class Track(DTO):
    play_id: str
    played_at: Timestamp
    date: CalendarDate
    title: str
    artist: str
    album: str
    played_seconds: Seconds
    track_duration_seconds: Seconds
    artwork_url: (
        Annotated[str, Field(pattern=r"^/v1/media/artwork/[a-f0-9]{64}\.jpg$")] | None
    )
    source: str


class Pagination(DTO):
    limit: int = Field(ge=1, le=200)
    next_cursor: Annotated[str, Field(min_length=1)] | None
    has_more: bool


class HistoryResponse(Success):
    timezone: Literal["Asia/Shanghai"]
    items: list[Track] = Field(max_length=200)
    pagination: Pagination


T = TypeVar("T", bound=DTO)


class MusicOpsClient:
    def __init__(self, config: MusicOpsConfig):
        self._origin = config.origin

    def _get(
        self,
        token: str,
        suffix: Literal["", "/days", "/history"],
        params: dict[str, str],
        model: type[T],
    ) -> T:
        url = self._origin + "/v1/open/listening/me" + suffix
        if params:
            url += "?" + urlencode(params)
        try:
            raw = http_client.request_json(
                "musicops",
                "GET",
                url,
                headers={"Authorization": "Bearer " + token},
                timeout=15,
                max_bytes=1024 * 1024,
                retries=0 if suffix == "/days" else 1,
                # 429 carries the authoritative Retry-After and is backed off by
                # the sync scheduler instead; only transient statuses retry here.
                retry_statuses=frozenset({502, 503, 504}),
            )
            return model.model_validate(raw)
        except http_client.ExternalError as exc:
            if exc.status == 401:
                raise ReauthRequired from None
            if exc.status == 429:
                raise RateLimited(_retry_after(exc.retry_after)) from None
            if exc.status == 400:
                raise BadRequest(exc.detail or "unknown") from None
        except ValueError:
            # Both DTO validation and malformed upstream protocol values may
            # contain sensitive input. Return a domain error without either.
            pass
        raise Unavailable

    def profile(self, token: str) -> Profile:
        return self._get(token, "", {}, ProfileResponse).profile

    def days(self, token: str, start: date, end: date) -> list[ListeningDay]:
        count = (end - start).days + 1
        if not 1 <= count <= 366:
            raise BadRequest("from/to")
        result = self._get(
            token,
            "/days",
            {"from": start.isoformat(), "to": end.isoformat(), "tz": SHANGHAI.key},
            DaysResponse,
        )
        dates = {day.date for day in result.days}
        if (
            result.start != start
            or result.end != end
            or len(result.days) != count
            or len(dates) != count
            or min(dates) != start
            or max(dates) != end
            or sum(day.play_count for day in result.days) != result.total_play_count
            or sum(day.duration_seconds for day in result.days)
            != result.total_duration_seconds
        ):
            raise Unavailable
        return result.days

    def history(
        self,
        token: str,
        start: date | None,
        end: date | None,
        limit: int,
        cursor: str | None,
        *,
        keep_artwork: bool = False,
    ) -> HistoryResponse:
        params = {"tz": SHANGHAI.key, "limit": str(limit)}
        if start:
            params["from"] = start.isoformat()
        if end:
            params["to"] = end.isoformat()
        if cursor is not None:
            if token in cursor:
                raise BadRequest("cursor")
            params["cursor"] = cursor
        result = self._get(token, "/history", params, HistoryResponse)
        page = result.pagination
        if (
            page.limit != limit
            or len(result.items) > limit
            or page.has_more != (page.next_cursor is not None)
            or (page.has_more and len(result.items) != limit)
        ):
            raise Unavailable
        for track in result.items:
            if (start and track.date < start) or (end and track.date > end):
                raise Unavailable
            if not keep_artwork:
                track.artwork_url = None
        return result
