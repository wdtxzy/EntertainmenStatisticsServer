import sqlite3
from datetime import UTC, datetime
from typing import Annotated, Literal, get_args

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

from .auth import CurrentIdentity, PrdSession, Session
from .db import Database, query_statistics
from . import observability
from .observability import ObservedRoute
from .periods import SHANGHAI, Period, period_window, utc_timestamp
from .prd_users import (
    emby_prd_user_id,
    ensure_prd_user_for_emby,
    upsert_prd_user_for_emby_in_tx,
)
from .weread import ReadingDaysPayload

router = APIRouter(
    prefix="/v1", tags=["activity statistics"], route_class=ObservedRoute
)
ActivityType = Literal["movie", "reading", "fitness", "music", "total"]
ACTIVITIES = get_args(ActivityType)[:-1]
ReportActivityType = Literal["movie", "reading", "fitness", "music"]
# Every activity available to the user contributes to the aggregate leaderboard.
TOTAL_ACTIVITIES: tuple[ReportActivityType, ...] = (
    "movie",
    "reading",
    "fitness",
    "music",
)

DURATION_SOURCES = """
WITH workout_days AS (
    SELECT 'emby:' || workout.user_id AS user_id,
           workout.day AS stat_date,
           min(86400, sum(workout.duration_seconds)) AS duration_seconds
    FROM workout_reports AS workout
    JOIN prd_users AS prd ON prd.user_id = 'emby:' || workout.user_id
    GROUP BY workout.user_id, workout.day
),
daily_report_music AS (
    SELECT 'emby:' || report.user_id AS user_id,
           report.day AS stat_date,
           max(report.duration_seconds) AS duration_seconds
    FROM daily_reports AS report
    JOIN emby_profiles AS profile ON profile.account_id = report.user_id
    JOIN prd_users AS prd ON prd.user_id = 'emby:' || report.user_id
    WHERE report.activity = 'music'
    GROUP BY report.user_id, report.day
),
durations AS (
    SELECT user_id, activity, duration_seconds FROM user_daily_duration AS daily
    WHERE stat_date >= :first_full_day AND stat_date < :end_day
      AND NOT (daily.activity = 'reading' AND EXISTS (
          SELECT 1 FROM prd_weread_reading_days AS weread
          WHERE weread.user_id = daily.user_id AND weread.stat_date = daily.stat_date
      ))
      AND NOT (daily.activity = 'movie' AND EXISTS (
          SELECT 1 FROM emby_movie_days AS movie
          WHERE daily.user_id = 'emby:' || movie.account_id
            AND movie.day = daily.stat_date
      ))
      AND NOT (daily.activity = 'fitness' AND EXISTS (
          SELECT 1 FROM workout_reports AS workout
          WHERE daily.user_id = 'emby:' || workout.user_id
            AND workout.day = daily.stat_date
      ))
    UNION ALL
    SELECT user_id, activity, duration_seconds FROM report_event AS event
    WHERE received_at >= :leading_start AND received_at < :leading_end
      AND NOT (event.activity = 'reading' AND EXISTS (
          SELECT 1 FROM prd_weread_reading_days AS weread
          WHERE weread.user_id = event.user_id AND weread.stat_date = event.stat_date
      ))
      AND NOT (event.activity = 'movie' AND EXISTS (
          SELECT 1 FROM emby_movie_days AS movie
          WHERE event.user_id = 'emby:' || movie.account_id
            AND movie.day = event.stat_date
      ))
      AND NOT (event.activity = 'fitness' AND EXISTS (
          SELECT 1 FROM workout_reports AS workout
          WHERE event.user_id = 'emby:' || workout.user_id
            AND workout.day = event.stat_date
      ))
    UNION ALL
    SELECT user_id, activity, duration_seconds FROM report_event AS event
    WHERE received_at >= :trailing_start AND received_at < :trailing_end
      AND NOT (event.activity = 'reading' AND EXISTS (
          SELECT 1 FROM prd_weread_reading_days AS weread
          WHERE weread.user_id = event.user_id AND weread.stat_date = event.stat_date
      ))
      AND NOT (event.activity = 'movie' AND EXISTS (
          SELECT 1 FROM emby_movie_days AS movie
          WHERE event.user_id = 'emby:' || movie.account_id
            AND movie.day = event.stat_date
      ))
      AND NOT (event.activity = 'fitness' AND EXISTS (
          SELECT 1 FROM workout_reports AS workout
          WHERE event.user_id = 'emby:' || workout.user_id
            AND workout.day = event.stat_date
      ))
    UNION ALL
    SELECT 'emby:' || movie.account_id AS user_id,
           'movie' AS activity,
           movie.duration_seconds
    FROM emby_movie_days AS movie
    JOIN prd_users AS prd ON prd.user_id = 'emby:' || movie.account_id
    WHERE movie.day >= :first_full_day AND movie.day < :end_day
    UNION ALL
    SELECT 'emby:' || movie.account_id AS user_id,
           'movie' AS activity,
           movie.duration_seconds
    FROM emby_movie_days AS movie
    JOIN prd_users AS prd ON prd.user_id = 'emby:' || movie.account_id
    WHERE movie.day = date(:trailing_start, '+8 hours')
      AND :trailing_end > :trailing_start
    UNION ALL
    SELECT user_id, 'fitness' AS activity, duration_seconds
    FROM workout_days
    WHERE stat_date >= :first_full_day AND stat_date < :end_day
    UNION ALL
    SELECT user_id, 'fitness' AS activity, duration_seconds
    FROM workout_days
    WHERE stat_date = date(:trailing_start, '+8 hours')
      AND :trailing_end > :trailing_start
    UNION ALL
    SELECT user_id, 'reading' AS activity, duration_seconds
    FROM prd_weread_reading_days
    WHERE stat_date >= :first_full_day AND stat_date < :end_day
    UNION ALL
    SELECT user_id, 'reading' AS activity, duration_seconds
    FROM prd_weread_reading_days
    WHERE stat_date = date(:trailing_start, '+8 hours')
      AND :trailing_end > :trailing_start
    UNION ALL
    SELECT user_id, 'music' AS activity, duration_seconds
    FROM daily_report_music AS report
    WHERE report.stat_date >= :first_full_day AND report.stat_date < :end_day
      AND NOT EXISTS (
          SELECT 1 FROM user_daily_duration AS daily
          WHERE daily.user_id = report.user_id
            AND daily.activity = 'music'
            AND daily.stat_date = report.stat_date
      )
      AND NOT EXISTS (
          SELECT 1 FROM report_event AS event
          WHERE event.user_id = report.user_id
            AND event.activity = 'music'
            AND event.stat_date = report.stat_date
      )
    UNION ALL
    SELECT user_id, 'music' AS activity, duration_seconds
    FROM daily_report_music AS report
    WHERE report.stat_date = date(:trailing_start, '+8 hours')
      AND :trailing_end > :trailing_start
      AND NOT EXISTS (
          SELECT 1 FROM user_daily_duration AS daily
          WHERE daily.user_id = report.user_id
            AND daily.activity = 'music'
            AND daily.stat_date = report.stat_date
      )
      AND NOT EXISTS (
          SELECT 1 FROM report_event AS event
          WHERE event.user_id = report.user_id
            AND event.activity = 'music'
            AND event.stat_date = report.stat_date
      )
)
"""


class ApiModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, validate_by_name=True)


class ActivityReport(ApiModel):
    activity: ReportActivityType = Field(alias="type")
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
    total_activity_parameters = {
        f"total_activity_{index}": activity_name
        for index, activity_name in enumerate(TOTAL_ACTIVITIES)
    }
    total_activity_placeholders = ", ".join(
        f":total_activity_{index}" for index in range(len(TOTAL_ACTIVITIES))
    )
    rows = query_statistics(
        database,
        DURATION_SOURCES
        + """
        SELECT durations.user_id, prd_users.display_name,
               sum(durations.duration_seconds) AS seconds
        FROM durations JOIN prd_users ON prd_users.user_id = durations.user_id
        WHERE durations.activity = :activity
           OR (:activity = 'total' AND durations.activity IN ("""
        + total_activity_placeholders
        + """))
        GROUP BY durations.user_id, prd_users.display_name
        HAVING sum(duration_seconds) > 0 ORDER BY seconds DESC, durations.user_id ASC
        """,
        {**bounds, "activity": activity, **total_activity_parameters},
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
