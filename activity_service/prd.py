import hashlib
import secrets
import sqlite3
from datetime import UTC, datetime
from typing import Annotated, Literal, get_args

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)
from pydantic.alias_generators import to_camel

from .auth import bearer
from .db import Database, query_statistics
from .observability import ObservedRoute
from .periods import SHANGHAI, Period, period_window, utc_timestamp

router = APIRouter(
    prefix="/v1", tags=["activity statistics"], route_class=ObservedRoute
)
ActivityType = Literal["movie", "reading", "fitness", "music"]
ACTIVITIES = get_args(ActivityType)

DURATION_SOURCES = """
WITH durations AS (
    SELECT user_id, activity, duration_seconds FROM user_daily_duration
    WHERE stat_date >= :first_full_day AND stat_date < :end_day
    UNION ALL
    SELECT user_id, activity, duration_seconds FROM report_event
    WHERE received_at >= :leading_start AND received_at < :leading_end
    UNION ALL
    SELECT user_id, activity, duration_seconds FROM report_event
    WHERE received_at >= :trailing_start AND received_at < :trailing_end
)
"""


class ApiModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, validate_by_name=True)


class ActivityReport(ApiModel):
    activity: ActivityType = Field(alias="type")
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


def valid_user_id(user_id: str) -> bool:
    return 1 <= len(user_id) <= 64 and all("!" <= char <= "~" for char in user_id)


def report_user(
    request: Request,
    database: Database,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    user_id: Annotated[str, Header(alias="X-User-Id")] = "",
) -> str:
    if credentials is not None and valid_user_id(user_id):
        row = database.execute(
            "SELECT token_hash FROM prd_users WHERE user_id = ?", (user_id,)
        ).fetchone()
        token_hash = hashlib.sha256(credentials.credentials.encode()).digest()
        if row is not None and secrets.compare_digest(row["token_hash"], token_hash):
            request.state.prd_user = user_id
            return user_id
    raise HTTPException(
        401, "Invalid credentials", headers={"WWW-Authenticate": "Bearer"}
    )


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
                    duration_seconds = user_daily_duration.duration_seconds + excluded.duration_seconds,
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
        401: {"description": "Invalid credentials"},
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
    request.state.type = payload.activity
    await run_in_threadpool(
        record_event, database, user_id, payload, request.state.received_at
    )
    return Response(status_code=204)


@router.get("/personal-stats", name="personal_query")
def personal_stats(
    request: Request,
    user_id: ReportUser,
    database: Database,
    period: Period | None = None,
) -> PersonalStats:
    applied_period = period or "all_time"
    request.state.period = applied_period
    bounds = period_window(request.state.received_at, period).query_parameters()
    rows = query_statistics(
        database,
        DURATION_SOURCES
        + """
        SELECT activity, sum(duration_seconds) AS seconds
        FROM durations WHERE user_id = :user_id GROUP BY activity
        """,
        {**bounds, "user_id": user_id},
    )
    totals = dict.fromkeys(ACTIVITIES, 0)
    for row in rows:
        totals[row["activity"]] = row["seconds"]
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
    bounds = period_window(request.state.received_at, period).query_parameters()
    rows = query_statistics(
        database,
        DURATION_SOURCES
        + """
        SELECT user_id, sum(duration_seconds) AS seconds
        FROM durations WHERE activity = :activity GROUP BY user_id
        HAVING sum(duration_seconds) > 0 ORDER BY seconds DESC, user_id ASC
        """,
        {**bounds, "activity": activity},
    )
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
