import re
import sqlite3
from datetime import date, datetime, timedelta
from time import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, SecretStr

from .auth import CurrentSession
from .db import Database
from .models import CalendarDate
from .musicops_client import (
    BadRequest,
    HistoryResponse,
    MusicOpsError,
    RateLimited,
    ReauthRequired,
)
from .musicops_sync import MusicOpsSync, mark_reauth, shanghai_today
from .observability import ObservedRoute
from .prd_users import ensure_prd_user_for_emby

router = APIRouter(prefix="/v1/musicops", tags=["musicops"], route_class=ObservedRoute)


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
    status: Literal["active", "reauth_required"] | None = None
    display_name: str | None = None
    backfill_from: date | None = None
    backfill_done_through: date | None = None
    last_success_at: datetime | None = None
    next_attempt_at: datetime | None = None


def binding(db: sqlite3.Connection, owner: int) -> sqlite3.Row | None:
    return db.execute(
        "SELECT * FROM musicops_bindings WHERE account_id=? AND status<>'disabled'",
        (owner,),
    ).fetchone()


def state(row: sqlite3.Row | None) -> BindingState:
    if row is None:
        return BindingState()
    return BindingState(
        bound=True,
        **{key: row[key] for key in BindingState.model_fields if key != "bound"},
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
    return state(binding(database, owner))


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
    first = max(profile.first_date or today, today - timedelta(days=365))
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
        database.execute(
            """INSERT INTO musicops_bindings
                   (account_id, upstream_user_id, display_name, encrypted_token, status,
                    backfill_from, backfill_to, next_attempt_at, last_requested_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)
               ON CONFLICT(account_id) DO UPDATE SET upstream_user_id=excluded.upstream_user_id,
                   display_name=excluded.display_name, encrypted_token=excluded.encrypted_token,
                   status='active', binding_version=binding_version+1, backfill_from=excluded.backfill_from,
                   backfill_to=excluded.backfill_to, backfill_done_through=NULL, last_success_at=NULL,
                   next_attempt_at=excluded.next_attempt_at, last_error_code=NULL, consecutive_failures=0,
                   last_requested_at=excluded.last_requested_at, updated_at=excluded.updated_at""",
            (
                owner,
                profile.user_id,
                profile.display_name,
                encrypted,
                first.isoformat(),
                today.isoformat(),
                now,
                now,
                now,
                now,
            ),
        )
        result = state(binding(database, owner))
    sync.wake()
    return result


@router.delete("/binding", status_code=204)
def unbind_musicops(owner: Account, sync: Service, database: Database) -> Response:
    database.execute(
        """UPDATE musicops_bindings SET upstream_user_id=NULL, display_name=NULL, encrypted_token=NULL,
                  status='disabled', binding_version=binding_version+1, backfill_from=NULL, backfill_to=NULL,
                  backfill_done_through=NULL, last_success_at=NULL, next_attempt_at=NULL, last_error_code=NULL,
                  consecutive_failures=0, last_requested_at=NULL, updated_at=?
           WHERE account_id=? AND status<>'disabled'""",
        (int(time()), owner),
    )
    return Response(status_code=204)


@router.post("/sync", status_code=202)
def request_musicops_sync(
    owner: Account, sync: Service, database: Database
) -> BindingState:
    now = int(time())
    database.execute("BEGIN IMMEDIATE")
    with database:
        row = active_binding(database, owner)
        if (
            row["last_requested_at"] is not None
            and now - row["last_requested_at"] < 60
            or row["last_error_code"]
            and row["next_attempt_at"] > now
        ):
            return state(row)
        database.execute(
            "UPDATE musicops_bindings SET last_requested_at=?, next_attempt_at=?, updated_at=? WHERE account_id=?",
            (now, now, now, owner),
        )
        result = state(binding(database, owner))
    sync.wake()
    return result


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
        if not mark_reauth(database, row, int(time())):
            active_binding(database, owner)
            raise HTTPException(409, {"code": "MUSICOPS_BINDING_CHANGED"}) from None
        raise HTTPException(409, {"code": "MUSICOPS_REAUTH_REQUIRED"}) from None
    except MusicOpsError as exc:
        raise api_error(exc) from None
    if active_binding(database, owner)["binding_version"] != row["binding_version"]:
        raise HTTPException(409, {"code": "MUSICOPS_BINDING_CHANGED"})
    return result
