import logging
from datetime import date
from typing import Annotated, Literal

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
)

from .auth import CurrentSession
from .db import Database
from .emby_sync import (
    EmbyNeedsLogin,
    EmbyRateLimited,
    EmbyUnavailable,
    read_personal_api,
)
from .models import CalendarDate
from .observability import ObservedRoute

router = APIRouter(route_class=ObservedRoute, prefix="/v1/emby", tags=["statistics"])
MAX_HISTORY_BYTES = 2 * 1024 * 1024
log = logging.getLogger("uvicorn.error.activity")


class HistoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_date: CalendarDate | None = Field(default=None, alias="from")
    to_date: CalendarDate | None = Field(default=None, alias="to")
    media_kind: Literal["movie", "episode", "series"] | None = None
    q: str | None = Field(default=None, min_length=1, max_length=256)
    include_untrusted: bool = False
    limit: int = Field(default=50, ge=1, le=200)
    offset: int | None = Field(default=None, ge=0, le=2**63 - 1)
    cursor: str | None = Field(default=None, pattern=r"^[0-9]{1,19}$")


def _history_year(value: int | None) -> int | None:
    # Upstream uses zero for unknown years, including on nested series.
    return value if value is not None and value > 0 else None


HistoryYear = Annotated[int | None, AfterValidator(_history_year)]


class HistorySeries(BaseModel):
    id: str
    title: str
    year: HistoryYear = None


class HistoryImages(BaseModel):
    poster: str | None = None
    backdrop: str | None = None


class HistoryMedia(BaseModel):
    item_id: str
    type: str
    title: str
    episode_title: str | None = None
    series: HistorySeries | None = None
    season_number: int | None = None
    episode_number: int | None = None
    year: HistoryYear = None
    genres: list[str] | None = None
    runtime_seconds: int | float | None = None
    community_rating: float | None = None
    official_rating: str | None = None
    images: HistoryImages | None = None


class HistoryPlayback(BaseModel):
    effective_watch_seconds: int | float
    wall_seconds: int | float | None = None
    progress_seconds: int | float | None = None
    excluded_seconds: int | float | None = None
    progress_percent: int | float | None = None
    completed: bool | None = None
    client_name: str | None = None
    device_name: str | None = None
    quality: str | None = None
    confidence: str | None = None
    settlement_source: str | None = None


class HistoryRecord(BaseModel):
    session_id: str
    watched_at: AwareDatetime
    day_key: date
    media: HistoryMedia
    playback: HistoryPlayback


class HistoryPagination(BaseModel):
    total: int = Field(ge=0)
    limit: int = Field(ge=1, le=200)
    offset: int = Field(ge=0)
    next_cursor: str | None = None
    has_more: bool


class HistoryPage(BaseModel):
    data: list[HistoryRecord]
    meta: HistoryPagination


def needs_emby_login() -> HTTPException:
    return HTTPException(
        403, detail={"code": "emby_reauthorize", "message": "Sign in with Emby again"}
    )


@router.get(
    "/history",
    response_model_exclude_unset=True,
    responses={
        403: {
            "description": "An Emby session and a valid personal API key are required"
        },
        429: {"description": "Emby history rate limit reached"},
        503: {"description": "Emby history is temporarily unavailable"},
    },
)
def emby_history(
    request: Request,
    session: CurrentSession,
    database: Database,
    query: Annotated[HistoryQuery, Query()],
) -> HistoryPage:
    if not session.is_emby:
        raise HTTPException(
            403,
            detail={"code": "emby_required", "message": "An Emby account is required"},
        )
    if (
        query.from_date
        and query.to_date
        and not 1 <= (query.to_date - query.from_date).days <= 366
    ):
        raise HTTPException(422, "Use a date range of 1 to 366 days, with to excluded")
    if query.offset is not None and query.cursor is not None:
        raise HTTPException(422, "Use either offset or cursor")
    if query.cursor is not None and int(query.cursor) > 2**63 - 1:
        raise HTTPException(422, "Cursor is out of range")

    cipher = request.app.state.emby_sync_cipher
    if cipher is None:
        raise HTTPException(503, "Emby credentials are temporarily unavailable")
    credential = database.execute(
        "SELECT encrypted_key, needs_login FROM emby_sync_accounts WHERE account_id = ?",
        (session.user_id,),
    ).fetchone()
    if credential is None or credential["needs_login"]:
        raise needs_emby_login()
    encrypted_key = credential["encrypted_key"]
    parameters = query.model_dump(
        mode="json", by_alias=True, exclude={"include_untrusted"}, exclude_none=True
    )
    if query.include_untrusted:
        parameters["include_untrusted"] = 1
    try:
        api_key = cipher.decrypt(encrypted_key).decode("ascii")
        data = read_personal_api(
            api_key, "/me/history", parameters, max_bytes=MAX_HISTORY_BYTES
        )
        return HistoryPage.model_validate(data)
    except (EmbyNeedsLogin, InvalidToken, UnicodeError):
        database.execute(
            "UPDATE emby_sync_accounts SET needs_login = 1 WHERE account_id = ? AND encrypted_key = ?",
            (session.user_id, encrypted_key),
        )
        raise needs_emby_login() from None
    except EmbyRateLimited as error:
        raise HTTPException(
            429,
            "Emby history rate limit reached",
            headers={"Retry-After": error.retry_after},
        ) from None
    except (EmbyUnavailable, ValidationError) as error:
        error_reason = getattr(error, "reason", "")
        reason = (
            error_reason
            if isinstance(error, EmbyUnavailable)
            and error_reason
            in {
                "timeout",
                "network_error",
                "upstream_status",
                "payload_too_large",
                "invalid_json",
                "validation_error",
            }
            else "validation_error"
        )
        upstream_status = (
            getattr(error, "upstream_status", None)
            if isinstance(error, EmbyUnavailable)
            else None
        )
        log.warning(
            "Emby history upstream unavailable reason=%s from=%s to=%s limit=%d upstream_status=%s",
            reason,
            query.from_date.isoformat() if query.from_date else None,
            query.to_date.isoformat() if query.to_date else None,
            query.limit,
            upstream_status,
        )
        raise HTTPException(503, "Emby history is temporarily unavailable") from None
