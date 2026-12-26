import sqlite3
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)
from pydantic.alias_generators import to_camel

from . import observability, stats
from .auth import CurrentIdentity, PrdSession, Session
from .config import music_cutoff
from .db import Database
from .observability import ObservedRoute
from .periods import SHANGHAI, Period, period_window, utc_timestamp
from .prd_users import ensure_prd_user_for_emby
from .weread import ReadingDaysPayload

router = APIRouter(
    prefix="/v1", tags=["activity statistics"], route_class=ObservedRoute
)
ActivityType = Literal["movie", "reading", "fitness", "music", "total"]
ACTIVITIES = tuple(stats.Category)
ReportActivityType = Literal["movie", "reading", "fitness", "music"]


def manual_movie_error() -> HTTPException:
    return HTTPException(
        422,
        {
            "code": "MOVIE_MANUAL_REPORT_DISABLED",
            "message": "观影时长由服务端每天北京时间 01:00 自动结算，不接受手动上报",
        },
    )


def check_music_report(received_at: datetime) -> None:
    cutoff = music_cutoff()
    if cutoff and received_at.astimezone(SHANGHAI).date().isoformat() >= cutoff:
        raise HTTPException(
            422,
            {
                "code": "MUSIC_MANUAL_REPORT_DISABLED",
                "message": "音乐时长由 MusicOps 自动同步，不再接受手动上报",
            },
        )


class ApiModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, validate_by_name=True)


class ActivityReport(ApiModel):
    # Accept the legacy category for a specific 422, but do not advertise it
    # as writable to generated clients.
    activity: ReportActivityType = Field(
        alias="type",
        json_schema_extra={
            "enum": ["reading", "fitness", "music"],
            "description": "music is disabled from the configured Shanghai cutoff date",
        },
    )
    duration_seconds: int = Field(strict=True, gt=0, le=86_400)
    session_id: str = Field(min_length=1, max_length=128)
    client_timestamp: AwareDatetime = Field(strict=True)

    @field_validator("client_timestamp")
    @classmethod
    def normalize_timestamp(cls, value: datetime) -> datetime:
        try:
            return value.astimezone(UTC)
        except OverflowError:
            raise ValueError("Timestamp is out of range in UTC") from None


class PersonalStats(ApiModel):
    period: Period | Literal["all_time"]
    duration_seconds: dict[ActivityType, int]
    total_duration_seconds: int


class LeaderboardEntry(ApiModel):
    user_id: str
    display_name: str | None
    rank: int
    position: int
    duration_seconds: int


class LeaderboardRank(ApiModel):
    rank: int | None
    position: int | None
    duration_seconds: int


class Leaderboard(ApiModel):
    activity: ActivityType = Field(alias="type")
    period: Period
    entries: list[LeaderboardEntry]
    me: LeaderboardRank


def report_user(request: Request, session: CurrentIdentity, database: Database) -> str:
    if isinstance(session, PrdSession):
        user_id = session.user_id
    elif isinstance(session, Session) and session.is_emby:
        user_id = ensure_prd_user_for_emby(database, session.user_id)
    else:
        raise HTTPException(403, "An Emby or PRD session is required")
    request.state.prd_user = user_id
    return user_id


ReportUser = Annotated[str, Depends(report_user)]


def record_event(
    database: sqlite3.Connection,
    user_id: str,
    payload: ActivityReport,
    received_at: datetime,
) -> None:
    stat_date = received_at.astimezone(SHANGHAI).date().isoformat()
    received = utc_timestamp(received_at)
    database.execute("BEGIN IMMEDIATE")
    with database:
        result = database.execute(
            """
            INSERT INTO report_event (user_id, session_id, activity, stat_date,
                                      duration_seconds, received_at, client_timestamp)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (user_id, session_id) DO NOTHING
            """,
            (
                user_id,
                payload.session_id,
                payload.activity,
                stat_date,
                payload.duration_seconds,
                received,
                utc_timestamp(payload.client_timestamp),
            ),
        )
        if result.rowcount:
            database.execute(
                """
                INSERT INTO user_daily_duration (user_id, activity, stat_date,
                                                 duration_seconds, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (user_id, activity, stat_date) DO UPDATE SET
                    duration_seconds = min(86400, user_daily_duration.duration_seconds
                                                  + excluded.duration_seconds),
                    updated_at = max(user_daily_duration.updated_at, excluded.updated_at)
                """,
                (
                    user_id,
                    payload.activity,
                    stat_date,
                    payload.duration_seconds,
                    received,
                ),
            )


@router.post(
    "/reports",
    name="report_received",
    status_code=204,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": ActivityReport.model_json_schema()}
            },
        },
    },
    responses={
        422: {"description": "Invalid report"},
    },
)
async def report_activity(
    request: Request, user_id: ReportUser, database: Database
) -> Response:
    # Read the JSON after authentication so malformed bodies cannot mask a 401 response.
    try:
        payload = ActivityReport.model_validate_json(await request.body())
    except ValidationError as exc:
        raise RequestValidationError(
            [
                {**error, "loc": ("body", *error["loc"])}
                for error in exc.errors(
                    include_input=False, include_context=False, include_url=False
                )
            ]
        ) from None
    if payload.activity == 'movie':
        raise manual_movie_error()
    if payload.activity == 'music':
        check_music_report(request.state.received_at)
    request.state.type = payload.activity
    await run_in_threadpool(
        record_event, database, user_id, payload, request.state.received_at
    )
    return Response(status_code=204)


@router.put("/prd/weread/reading-days", name="prd_weread_reading_days")
def save_weread_reading_days(
    payload: ReadingDaysPayload, user_id: ReportUser, database: Database
) -> dict[str, int]:
    if len({item.date for item in payload.days}) != len(payload.days):
        raise HTTPException(422, "The same date may only appear once")
    today = observability.utc_now().astimezone(SHANGHAI).date()
    if any(item.date > today for item in payload.days):
        raise HTTPException(422, "Reading date cannot be in the future")
    updated_at = observability.utc_now().isoformat(timespec="microseconds")
    database.execute("BEGIN IMMEDIATE")
    with database:
        database.executemany(
            """
            INSERT INTO prd_weread_reading_days
                (user_id, stat_date, duration_seconds, source_account_hash, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (user_id, stat_date) DO UPDATE SET
                duration_seconds = excluded.duration_seconds,
                source_account_hash = excluded.source_account_hash,
                updated_at = excluded.updated_at
            """,
            (
                (
                    user_id,
                    item.date.isoformat(),
                    item.duration_seconds,
                    payload.source_account_hash,
                    updated_at,
                )
                for item in payload.days
            ),
        )
    return {"upsertedDays": len(payload.days)}


@router.get("/personal-stats", name="personal_query")
def personal_stats(
    request: Request,
    user_id: ReportUser,
    database: Database,
    period: Period | None = None,
) -> PersonalStats:
    applied_period = period or "all_time"
    request.state.period = applied_period
    window = period_window(request.state.received_at, period)
    totals = stats.personal_totals(database, user_id, window)
    return PersonalStats(
        period=applied_period,
        duration_seconds=totals,
        total_duration_seconds=sum(totals.values()),
    )


@router.get("/leaderboards", name="leaderboard_query")
def leaderboard(
    request: Request,
    user_id: ReportUser,
    database: Database,
    activity: Annotated[ActivityType, Query(alias="type")],
    period: Period,
) -> Leaderboard:
    request.state.type = activity
    request.state.period = period
    window = period_window(request.state.received_at, period)
    category = None if activity == "total" else stats.Category(activity)
    rows = stats.leaderboard_totals(database, window, category)
    personal_position = next(
        (
            position
            for position, row in enumerate(rows, start=1)
            if row["user_id"] == user_id
        ),
        None,
    )
    personal_seconds = (
        rows[personal_position - 1]["seconds"] if personal_position else 0
    )
    personal_rank = (
        sum(row["seconds"] > personal_seconds for row in rows) + 1 if rows else None
    )

    entries = []
    previous_seconds = None
    rank = 0
    for position, row in enumerate(rows[:20], start=1):
        if row["seconds"] != previous_seconds:
            rank = position
            previous_seconds = row["seconds"]
        entries.append(
            LeaderboardEntry(
                user_id=row["user_id"],
                display_name=row["display_name"],
                rank=rank,
                position=position,
                duration_seconds=row["seconds"],
            )
        )
    request.state.returned_count = len(entries)
    return Leaderboard(
        activity=activity,
        period=period,
        entries=entries,
        me=LeaderboardRank(
            rank=personal_rank,
            position=personal_position,
            duration_seconds=personal_seconds,
        ),
    )
