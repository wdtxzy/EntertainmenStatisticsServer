import os
import re
import sqlite3
from datetime import UTC, date, datetime, timedelta
from time import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, SecretStr

from .auth import CurrentSession
from .db import Database
from .models import CalendarDate
from .musicops_artwork import NoArtwork
from .musicops_client import (
    BadRequest,
    HistoryResponse,
    MusicOpsError,
    RateLimited,
    ReauthRequired,
    count_event,
)
from .musicops_delta import clear_workspace
from .musicops_sync import (
    MusicOpsSync,
    mark_reauth,
    queued_attempt_at,
    schedule_window,
    shanghai_today,
)
from .observability import ObservedRoute
from .periods import DAY
from .prd_users import ensure_prd_user_for_emby

router = APIRouter(prefix="/v1/musicops", tags=["musicops"], route_class=ObservedRoute)
MANUAL_COOLDOWN = 30 * 60


def account_id(session: CurrentSession) -> int:
    if not session.is_emby:
        raise HTTPException(403, {"code": "EMBY_REQUIRED"})
    return session.user_id


def service(request: Request) -> MusicOpsSync:
    sync = request.app.state.musicops
    if sync is None:
        raise HTTPException(503, {"code": "MUSICOPS_DISABLED"})
    return sync


Account = Annotated[int, Depends(account_id)]
Service = Annotated[MusicOpsSync, Depends(service)]


class BindingInput(BaseModel):
    token: SecretStr


class BindingState(BaseModel):
    bound: bool = False
    binding_version: int | None = None
    phase: Literal["backfill", "rebuilding", "ready", "paused"] | None = None
    backfill_to: date | None = None
    status: Literal["active", "reauth_required"] | None = None
    display_name: str | None = None
    backfill_from: date | None = None
    backfill_done_through: date | None = None
    last_success_at: datetime | None = None
    next_attempt_at: datetime | None = None
    next_manual_sync_at: datetime | None = None


class TopTrackItem(BaseModel):
    rank: int
    title: str
    artist: str
    album: str
    play_count: int
    played_seconds: int
    artwork_url: str | None = None


class TopTracksResponse(BaseModel):
    date: date
    status: Literal["ready", "pending"]
    truncated: bool
    items: list[TopTrackItem]
    computed_at: str | None
    binding_status: str


def binding(db: sqlite3.Connection, owner: int) -> sqlite3.Row | None:
    return db.execute(
        """SELECT b.*, s.rebuilding FROM musicops_bindings b
           LEFT JOIN musicops_sync_state s USING(account_id,binding_version)
           WHERE b.account_id=? AND b.status<>'disabled'""",
        (owner,),
    ).fetchone()


def state(row: sqlite3.Row | None, sync: MusicOpsSync, now: int) -> BindingState:
    if row is None:
        return BindingState()
    next_attempt = None
    next_manual = None
    if row["status"] == "active":
        previous, following = schedule_window(now, sync.config.sync_times)
        queued = queued_attempt_at(row, previous)
        due = following if queued is None else min(following, queued)
        if (
            sync.client.path
            and row["last_error_code"] == "RATE_LIMITED"
            and row["next_attempt_at"]
        ):
            due = row["next_attempt_at"]
        next_attempt = datetime.fromtimestamp(due, UTC)
        requested = row["last_requested_at"]
        if requested is not None and requested + MANUAL_COOLDOWN > now:
            next_manual = datetime.fromtimestamp(requested + MANUAL_COOLDOWN, UTC)
    return BindingState(
        bound=True,
        binding_version=row["binding_version"],
        backfill_to=row["backfill_to"],
        phase=(
            "paused"
            if row["status"] != "active"
            else ("rebuilding" if row["last_success_at"] else "backfill")
            if (
                row["rebuilding"] != 0
                if sync.config.incremental
                else row["backfill_done_through"] != row["backfill_to"]
            )
            else "ready"
        ),
        status=row["status"],
        display_name=row["display_name"],
        backfill_from=row["backfill_from"],
        backfill_done_through=row["backfill_done_through"],
        last_success_at=row["last_success_at"],
        next_attempt_at=next_attempt,
        next_manual_sync_at=next_manual,
    )


def active_binding(db: sqlite3.Connection, owner: int) -> sqlite3.Row:
    row = binding(db, owner)
    if row is None:
        raise HTTPException(404, {"code": "MUSICOPS_NOT_BOUND"})
    if row["status"] == "reauth_required":
        raise HTTPException(409, {"code": "MUSICOPS_REAUTH_REQUIRED"})
    return row


def api_error(exc: MusicOpsError) -> HTTPException:
    if isinstance(exc, BadRequest):
        return HTTPException(
            400, {"code": "MUSICOPS_INVALID_REQUEST", "field": exc.field}
        )
    if isinstance(exc, RateLimited):
        return HTTPException(
            429,
            {"code": "MUSICOPS_RATE_LIMITED"},
            headers={"Retry-After": str(exc.retry_after)},
        )
    return HTTPException(503, {"code": "MUSICOPS_UNAVAILABLE"})


@router.get("/binding")
def musicops_binding(owner: Account, sync: Service, database: Database) -> BindingState:
    return state(binding(database, owner), sync, int(time()))


@router.put("/binding")
def bind_musicops(
    payload: BindingInput, owner: Account, sync: Service, database: Database
) -> BindingState:
    token = payload.token.get_secret_value()
    if not re.fullmatch(r"mops_[A-Za-z0-9_-]{43}", token):
        raise HTTPException(422, {"code": "MUSICOPS_TOKEN_INVALID"})
    try:
        profile = sync.client.profile(token)
    except ReauthRequired:
        raise HTTPException(422, {"code": "MUSICOPS_TOKEN_INVALID"}) from None
    except MusicOpsError as exc:
        raise api_error(exc) from None

    now = int(time())
    today = shanghai_today(now)
    first = profile.first_date or today
    if not sync.config.incremental:
        first = max(first, today - timedelta(days=365))
    if first > today:
        raise HTTPException(503, {"code": "MUSICOPS_UNAVAILABLE"})
    encrypted = sync.config.cipher.encrypt(token.encode("ascii"))
    ensure_prd_user_for_emby(database, owner)
    database.execute("BEGIN IMMEDIATE")
    with database:
        if database.execute(
            "SELECT 1 FROM musicops_bindings WHERE upstream_user_id=? AND account_id<>?",
            (profile.user_id, owner),
        ).fetchone():
            raise HTTPException(409, {"code": "MUSICOPS_ALREADY_BOUND"})
        previous = binding(database, owner)
        clear_workspace(database, owner)
        if (
            previous
            and sync.config.incremental
            and previous["upstream_user_id"] == profile.user_id
            and previous["backfill_from"]
        ):
            first = min(first, date.fromisoformat(previous["backfill_from"]))
        if (
            previous is not None
            and previous["upstream_user_id"] != profile.user_id
            and os.getenv("ACTIVITY_MUSICOPS_CLEAR_ON_CHANGE") == "1"
        ):
            database.execute(
                "DELETE FROM musicops_listening_days WHERE account_id=?", (owner,)
            )
        if (
            sync.config.incremental
            or sync.config.artwork
            or (previous and previous["upstream_user_id"] != profile.user_id)
        ):
            database.execute(
                "DELETE FROM musicops_top_tracks WHERE account_id=?", (owner,)
            )
        database.execute(
            """INSERT INTO musicops_bindings
                   (account_id, upstream_user_id, display_name, encrypted_token, status,
                    backfill_from, backfill_to, next_attempt_at, last_scheduled_slot, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)
               ON CONFLICT(account_id) DO UPDATE SET upstream_user_id=excluded.upstream_user_id,
                   display_name=excluded.display_name, encrypted_token=excluded.encrypted_token,
                   status='active', binding_version=binding_version+1, backfill_from=excluded.backfill_from,
                   backfill_to=excluded.backfill_to, backfill_done_through=NULL, last_success_at=NULL,
                   next_attempt_at=excluded.next_attempt_at, last_error_code=NULL, consecutive_failures=0,
                   last_requested_at=NULL, last_scheduled_slot=excluded.last_scheduled_slot,
                   updated_at=excluded.updated_at""",
            (
                owner,
                profile.user_id,
                profile.display_name,
                encrypted,
                first.isoformat(),
                today.isoformat(),
                now,
                schedule_window(now, sync.config.sync_times)[0],
                now,
                now,
            ),
        )
        sync.client.identify(database, token, profile.user_id, owner)
        result = state(binding(database, owner), sync, now)
    sync.artwork.clear(owner)
    sync.wake()
    return result


@router.delete("/binding", status_code=204)
def unbind_musicops(owner: Account, sync: Service, database: Database) -> Response:
    database.execute("BEGIN IMMEDIATE")
    with database:
        database.execute(
            """UPDATE musicops_bindings SET upstream_user_id=NULL, quota_digest=NULL, display_name=NULL, encrypted_token=NULL,
                      status='disabled', binding_version=binding_version+1, backfill_from=NULL, backfill_to=NULL,
                      backfill_done_through=NULL, last_success_at=NULL, next_attempt_at=NULL, last_error_code=NULL,
                      consecutive_failures=0, last_requested_at=NULL, updated_at=?
               WHERE account_id=? AND status<>'disabled'""",
            (int(time()), owner),
        )
        database.execute("DELETE FROM musicops_top_tracks WHERE account_id=?", (owner,))
        if os.getenv("ACTIVITY_MUSICOPS_CLEAR_ON_CHANGE") == "1":
            database.execute(
                "DELETE FROM musicops_listening_days WHERE account_id=? AND finalized=0",
                (owner,),
            )
        clear_workspace(database, owner)
    sync.artwork.clear(owner)
    return Response(status_code=204)


@router.post("/sync", status_code=202)
def request_musicops_sync(
    owner: Account, sync: Service, database: Database
) -> BindingState:
    now = int(time())
    database.execute("BEGIN IMMEDIATE")
    with database:
        row = active_binding(database, owner)
        current = state(row, sync, now)
        previous, _ = schedule_window(now, sync.config.sync_times)
        queued = queued_attempt_at(row, previous)
        if (
            sync.client.path
            and row["last_error_code"] == "RATE_LIMITED"
            and (row["next_attempt_at"] or 0) > now
        ):
            return current
        if current.next_manual_sync_at or (
            row["last_error_code"] and queued is not None and queued > now
        ):
            return current
        database.execute(
            """UPDATE musicops_bindings SET last_requested_at=?, next_attempt_at=?, updated_at=?,
                      last_error_code=NULL WHERE account_id=?""",
            (now, now, now, owner),
        )
        result = state(binding(database, owner), sync, now)
    sync.wake()
    return result


@router.get("/top-tracks")
def musicops_top_tracks(
    owner: Account,
    sync: Service,
    database: Database,
    day: Annotated[CalendarDate | None, Query(alias="date")] = None,
) -> TopTracksResponse:
    row = binding(database, owner)
    if row is None:
        raise HTTPException(404, {"code": "MUSICOPS_NOT_BOUND"})
    today = shanghai_today(int(time()))
    target = day or today - DAY
    if target > today - DAY or target < today - timedelta(days=7):
        raise HTTPException(422, {"code": "MUSICOPS_INVALID_REQUEST", "field": "date"})
    rows = database.execute(
        """SELECT rank, title, artist, album, play_count, played_seconds,
                  computed_at, truncated, artwork_key
           FROM musicops_top_tracks WHERE account_id=? AND day=? ORDER BY rank""",
        (row["account_id"], target.isoformat()),
    ).fetchall()
    if not rows:
        return TopTracksResponse(
            date=target,
            status="pending",
            truncated=False,
            items=[],
            computed_at=None,
            binding_status=row["status"],
        )
    computed = max(r["computed_at"] for r in rows)
    computed_at = datetime.fromtimestamp(computed, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    items = [
        TopTrackItem(
            rank=r["rank"],
            artwork_url=(
                f"/v1/musicops/artwork/{r['artwork_key']}"
                if sync.config.artwork
                and row["status"] == "active"
                and r["artwork_key"]
                else None
            ),
            title=r["title"],
            artist=r["artist"],
            album=r["album"],
            play_count=r["play_count"],
            played_seconds=r["played_seconds"],
        )
        for r in rows
        if r["rank"] >= 1
    ]
    return TopTracksResponse(
        date=target,
        status="ready",
        truncated=bool(max(r["truncated"] for r in rows)),
        items=items,
        computed_at=computed_at,
        binding_status=row["status"],
    )


@router.get("/artwork/{key}", response_class=Response)
def musicops_artwork(
    key: str, owner: Account, sync: Service, database: Database
) -> Response:
    headers = {
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }

    def missing() -> HTTPException:
        count_event("artwork_missing")
        return HTTPException(
            404, {"code": "MUSICOPS_ARTWORK_NOT_FOUND"}, headers=headers
        )

    if not sync.config.artwork or not re.fullmatch("[0-9a-f]{32}", key):
        raise missing()
    row = active_binding(database, owner)

    def authorized() -> str:
        today = shanghai_today(int(time()))
        found = database.execute(
            """SELECT artwork_digest FROM musicops_top_tracks t
            JOIN musicops_bindings b USING(account_id)
            WHERE t.account_id=? AND b.status='active' AND b.binding_version=?
            AND t.artwork_key=? AND rank BETWEEN 1 AND 10 AND day>=? AND day<?""",
            (owner, row["binding_version"], key, str(today - 7 * DAY), str(today)),
        ).fetchone()
        if not found or not found[0]:
            raise missing()
        return str(found[0])

    digest = authorized()
    try:
        data = sync.artwork.load(
            (owner, row["binding_version"], digest), sync.token(row), authorized
        )
    except NoArtwork:
        raise missing() from None
    except ReauthRequired:
        sync.artwork.clear(owner)
        changed = mark_reauth(database, row, int(time()))
        raise HTTPException(
            409,
            {
                "code": "MUSICOPS_REAUTH_REQUIRED"
                if changed
                else "MUSICOPS_BINDING_CHANGED"
            },
            headers=headers,
        ) from None
    except MusicOpsError as exc:
        count_event("artwork_unavailable")
        error = api_error(exc)
        error.headers = {**headers, **(error.headers or {})}
        raise error from None
    if authorized() != digest:
        raise missing()
    count_event("artwork_ok")
    return Response(data, media_type="image/jpeg", headers=headers)


@router.get("/history")
def musicops_history(
    owner: Account,
    sync: Service,
    database: Database,
    start: Annotated[CalendarDate | None, Query(alias="from")] = None,
    end: Annotated[CalendarDate | None, Query(alias="to")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> HistoryResponse:
    if start and end and not 0 <= (end - start).days <= 365:
        raise HTTPException(
            422, {"code": "MUSICOPS_INVALID_REQUEST", "field": "from/to"}
        )
    row = active_binding(database, owner)
    try:
        result = sync.client.history(sync.token(row), start, end, limit, cursor)
    except ReauthRequired:
        sync.artwork.clear(owner)
        if not mark_reauth(database, row, int(time())):
            active_binding(database, owner)
            raise HTTPException(409, {"code": "MUSICOPS_BINDING_CHANGED"}) from None
        raise HTTPException(409, {"code": "MUSICOPS_REAUTH_REQUIRED"}) from None
    except MusicOpsError as exc:
        raise api_error(exc) from None
    if active_binding(database, owner)["binding_version"] != row["binding_version"]:
        raise HTTPException(409, {"code": "MUSICOPS_BINDING_CHANGED"})
    return result
