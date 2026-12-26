"""Typed reads of the MusicOps v1.0.31 personal listening API."""

import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from math import ceil
from pathlib import Path
from time import time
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
from .db import connect
from .models import CalendarDate
from .observability import current_observer
from .periods import SHANGHAI


class MusicOpsError(Exception):
    pass


class Unavailable(MusicOpsError):
    pass


class CursorExpired(MusicOpsError):
    pass


class PageTooLarge(Unavailable):
    pass


def count_event(outcome: str) -> None:
    observer = current_observer.get()
    if observer:
        observer.musicops_events.labels(outcome).inc()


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
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Expected timestamp with UTC offset")
    try:
        parsed.astimezone(SHANGHAI)
    except OverflowError:
        raise ValueError("Invalid local timestamp") from None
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


class Change(DTO):
    play_id: str = Field(min_length=1)
    op: Literal["upsert", "delete"]
    played_at: Timestamp | None
    date: CalendarDate | None
    updated_at: Timestamp
    title: str
    artist: str
    album: str
    played_seconds: Seconds
    track_duration_seconds: Seconds
    artwork_url: (
        Annotated[str, Field(pattern=r"^/v1/media/artwork/[a-f0-9]{64}\.jpg$")] | None
    )
    source: str


class SyncPage(Success):
    timezone: Literal["Asia/Shanghai"]
    items: list[Change] = Field(max_length=500)
    next_cursor: str = Field(min_length=1, max_length=4096)
    has_more: bool
    affected_dates: list[CalendarDate] = Field(max_length=500)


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
    def __init__(self, config: MusicOpsConfig, path: Path | None = None):
        self._origin = config.origin
        self.path = path if config.incremental or config.artwork else None

    def identify(
        self, db: sqlite3.Connection, token: str, user_id: str, owner: int
    ) -> None:
        if not self.path:
            return
        digest = hashlib.sha256(token.encode()).digest()
        user_bucket = hashlib.sha256(("user:" + user_id).encode()).digest()
        db.execute(
            "UPDATE musicops_quota SET bucket=? WHERE bucket=?", (user_bucket, digest)
        )
        db.execute(
            "UPDATE musicops_bindings SET quota_digest=? WHERE account_id=?",
            (digest, owner),
        )

    @contextmanager
    def budget(self, token: str, kind: str) -> Iterator[None]:
        # A new credential uses a provisional bucket until profile verifies
        # its owner. Rotation therefore shares the existing user's budget.
        if self.path is None:
            yield
            return
        now = int(time())
        bucket = hashlib.sha256(token.encode()).digest()
        with closing(connect(self.path)) as db:
            db.execute("BEGIN IMMEDIATE")
            with db:
                db.execute("DELETE FROM musicops_quota WHERE expires<=?", (now,))
                account = db.execute(
                    "SELECT upstream_user_id FROM musicops_bindings WHERE quota_digest=? AND status='active'",
                    (bucket,),
                ).fetchone()
                if account:
                    bucket = hashlib.sha256(("user:" + account[0]).encode()).digest()
                rows = db.execute(
                    "SELECT kind,expires FROM musicops_quota WHERE bucket=?", (bucket,)
                ).fetchall()
                blocked = max(
                    (r["expires"] for r in rows if r["kind"] == "blocked"), default=0
                )
                if (
                    blocked > now
                    or len(rows) >= 45
                    or (
                        kind == "background"
                        and sum(r["kind"] == "background" for r in rows) >= 30
                    )
                ):
                    count_event("local_limit")
                    raise RateLimited(
                        max(1, blocked - now, min(r["expires"] for r in rows) - now)
                    )
                db.execute(
                    "INSERT INTO musicops_quota VALUES (?,?,?)",
                    (bucket, now + 61, kind),
                )
            try:
                yield
            except RateLimited as exc:
                count_event("rate_limited")
                db.execute(
                    "INSERT INTO musicops_quota VALUES (?,?,'blocked')",
                    (bucket, int(time()) + max(60, exc.retry_after)),
                )
                raise
            except ReauthRequired:
                count_event("unauthorized")
                raise

    def changes(self, token: str, cursor: str | None) -> SyncPage:
        limit = 500
        params = {"tz": SHANGHAI.key}
        if cursor is not None:
            if token in cursor:
                raise BadRequest("cursor")
            params["cursor"] = cursor
        while True:
            params["limit"] = str(limit)
            try:
                result = self._get(token, "/sync", params, SyncPage)
                break
            except PageTooLarge:
                if limit == 1:
                    raise
                limit //= 2
        if (
            len(result.items) > limit
            or token in result.next_cursor
            or (result.has_more and len(result.items) != limit)
            or (result.items and result.next_cursor == cursor)
        ):
            raise Unavailable
        for item in result.items:
            day = (
                datetime.fromisoformat(item.played_at).astimezone(SHANGHAI).date()
                if item.played_at
                else None
            )
            if day != item.date:
                raise Unavailable
        count_event("page")
        return result

    def _get(
        self,
        token: str,
        suffix: Literal["", "/days", "/history", "/sync"],
        params: dict[str, str],
        model: type[T],
        background: bool = False,
    ) -> T:
        with self.budget(
            token,
            "background"
            if background or suffix in ("/days", "/sync")
            else "interactive",
        ):
            return self._request(token, suffix, params, model)

    def _request(
        self, token: str, suffix: str, params: dict[str, str], model: type[T]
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
                retries=0 if self.path or suffix in ("/days", "/sync") else 1,
                # 429 carries the authoritative Retry-After and is backed off by
                # the sync scheduler instead; only transient statuses retry here.
                retry_statuses=frozenset({502, 503, 504}),
            )
            return model.model_validate(raw)
        except http_client.ExternalError as exc:
            if suffix == "/sync" and exc.status == 410:
                raise CursorExpired from None
            if exc.detail == "payload_too_large":
                raise PageTooLarge from None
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
        result = self._get(
            token, "/history", params, HistoryResponse, background=keep_artwork
        )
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
