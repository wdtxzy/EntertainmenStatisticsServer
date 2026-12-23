import asyncio
import logging
import os
import secrets
import sqlite3
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, time, timedelta
from pathlib import Path
from threading import Event
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi import Path as RoutePath
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .auth import (
    COOKIE_AUTH_ERROR,
    AuthRateLimiter,
    CurrentSession,
    cookie_session_middleware,
    get_identity,
    password_hasher,
)
from .auth import router as auth_router
from .config import ConfigurationError, load_ptgen_key
from .db import Database, initialize, is_database_unavailable
from .emby_history import router as emby_history_router
from .emby_sync import load_cipher, run_daily
from .home_tv import router as home_router
from .home_tv import run_weekly
from .notifications import router as notifications_router
from .tv_completion import router as tv_completion_router
from .tv_completion import run_completion_scheduler
from .models import (
    Activity,
    CalendarDate,
    DailyReport,
    DailyStats,
    EmbyMovieSyncStatus,
    StatsResponse,
)
from .observability import Observability, metrics
from .prd import router as prd_router
from .workouts import router as workouts_router
from .weread import router as weread_router

log = logging.getLogger("uvicorn.error.activity")


@asynccontextmanager
async def lifespan(app: FastAPI):
    initialize(app.state.database_path)
    app.state.dummy_password_hash = password_hasher.hash(secrets.token_urlsafe(32))
    stop = Event()
    app.state.sync_stop = stop
    tasks = []
    weekly_enabled = os.environ.get("ACTIVITY_TV_REFRESH_ENABLED", "0") == "1"
    ptgen_key = ""
    if weekly_enabled:
        try:
            ptgen_key = load_ptgen_key()
        except ConfigurationError as exc:
            log.warning("%s. Continuing with PTGen disabled.", exc)
            ptgen_key = ""
    app.state.emby_sync_enabled = os.environ.get("ACTIVITY_EMBY_SYNC_ENABLED", "0") == "1"
    try:
        cipher = load_cipher(app.state.database_path)
    except (OSError, ValueError):
        log.error("Emby credentials unavailable because their encryption key could not be opened")
        if weekly_enabled:
            tasks.append(asyncio.create_task(run_weekly(app.state.database_path, ptgen_key, stop)))
    else:
        app.state.emby_sync_cipher = cipher
        if weekly_enabled:
            tasks.append(asyncio.create_task(run_weekly(app.state.database_path, ptgen_key, stop, cipher)))
        if app.state.emby_sync_enabled:
            tasks.append(asyncio.create_task(run_daily(app.state.database_path, cipher, stop)))
        if weekly_enabled:
            tasks.append(asyncio.create_task(run_completion_scheduler(app.state.database_path, cipher, stop)))
    try:
        yield
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task


def create_app(database_path: Path | None = None) -> FastAPI:
    app = FastAPI(title="Activity Statistics API", version="0.1.0", lifespan=lifespan)
    app.state.database_path = database_path or Path(
        os.environ.get("ACTIVITY_DB_PATH", "data/activity.sqlite3")
    )
    app.state.auth_rate_limiter = AuthRateLimiter()
    app.state.emby_sync_cipher = None
    app.state.observability = Observability()
    app.middleware("http")(cookie_session_middleware)
    app.include_router(auth_router)
    business_api = APIRouter(
        dependencies=[Depends(get_identity)], responses={401: COOKIE_AUTH_ERROR}
    )
    business_api.include_router(prd_router)
    business_api.include_router(home_router)
    business_api.include_router(notifications_router)
    business_api.include_router(tv_completion_router)
    business_api.include_router(workouts_router)
    business_api.include_router(emby_history_router)
    business_api.include_router(weread_router)
    app.add_exception_handler(RequestValidationError, validation_error)
    app.add_exception_handler(sqlite3.OperationalError, database_error)
    app.add_api_route("/healthz", health, methods=["GET"], tags=["health"])
    app.add_api_route("/metrics", metrics, methods=["GET"], include_in_schema=False)
    business_api.add_api_route(
        "/v1/daily-reports/{date}/{activity}",
        report_daily,
        methods=["PUT"],
        status_code=204,
        tags=["reports"],
        responses={
            409: {"description": "The report revision conflicts with the saved revision"},
            503: {"description": "Statistics service temporarily unavailable"},
        },
    )
    business_api.add_api_route(
        "/v1/daily-stats", daily_stats, methods=["GET"], tags=["statistics"]
    )
    business_api.add_api_route(
        "/v1/emby/movie-days/{date}", emby_movie_sync_status, methods=["GET"], tags=["statistics"]
    )
    app.include_router(business_api)
    return app


async def validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
    # Validation errors may contain the submitted password in their input or context.
    detail = [
        {key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": detail})


async def database_error(request: Request, exc: sqlite3.OperationalError) -> JSONResponse:
    if is_database_unavailable(exc):
        log.warning("SQLite timeout or contention while serving %s", request.url.path)
        return JSONResponse(
            status_code=503,
            content={"detail": "Database is busy"},
            headers={"Retry-After": "1"},
        )
    raise exc


def health(database: Database) -> dict[str, str]:
    database.execute("SELECT 1 FROM users LIMIT 1").fetchone()
    return {"status": "ok"}


def report_daily(
    report_date: Annotated[CalendarDate, RoutePath(alias="date")],
    activity: Activity,
    payload: DailyReport,
    session: CurrentSession,
    database: Database,
) -> Response:
    timezone = ZoneInfo(session.timezone)
    if report_date > datetime.now(timezone).date():
        raise HTTPException(422, "Report date is in the future in the account time zone")

    if session.is_emby and activity == Activity.MOVIE:
        day_seconds = 86_400
    else:
        start = datetime.combine(report_date, time.min, timezone)
        end = datetime.combine(report_date + timedelta(days=1), time.min, timezone)
        # A change in UTC offset shortens or lengthens the local calendar day.
        offset_change = end.utcoffset() - start.utcoffset()
        day_seconds = int((timedelta(days=1) - offset_change).total_seconds())
    if day_seconds <= 0 or payload.duration_seconds > day_seconds:
        raise HTTPException(422, "Duration exceeds the valid time for the report date")

    report_key = (session.user_id, report_date.isoformat(), activity, session.installation_id)
    database.execute("BEGIN IMMEDIATE")
    with database:
        cursor = database.execute(
            """
            INSERT INTO daily_reports (user_id, day, activity, installation_id,
                                       duration_seconds, revision)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (user_id, day, activity, installation_id) DO UPDATE SET
                duration_seconds = excluded.duration_seconds,
                revision = excluded.revision
            WHERE excluded.revision > daily_reports.revision
            """,
            (*report_key, payload.duration_seconds, payload.revision),
        )
        if cursor.rowcount == 0:
            stored = database.execute(
                """
                SELECT duration_seconds, revision FROM daily_reports
                WHERE user_id = ? AND day = ? AND activity = ? AND installation_id = ?
                """,
                report_key,
            ).fetchone()
            if (
                stored["revision"] != payload.revision
                or stored["duration_seconds"] != payload.duration_seconds
            ):
                raise HTTPException(409, "Report revision conflicts with the stored report")
    return Response(status_code=204)


def daily_stats(
    start_date: Annotated[CalendarDate, Query()],
    end_date: Annotated[CalendarDate, Query()],
    session: CurrentSession,
    database: Database,
) -> StatsResponse:
    number_of_days = (end_date - start_date).days + 1
    if not 1 <= number_of_days <= 366:
        raise HTTPException(422, "Use a date range of 1 to 366 days, inclusive")

    rows = database.execute(
        """
        SELECT day, activity, max(duration_seconds) AS duration_seconds
        FROM (
            SELECT day, activity, duration_seconds
            FROM daily_reports AS report
            WHERE report.user_id = :user_id AND report.day BETWEEN :start AND :end
                AND NOT (report.activity = 'movie' AND EXISTS (
                    SELECT 1 FROM emby_movie_days AS emby
                    WHERE emby.account_id = report.user_id AND emby.day = report.day
                ))
                AND NOT (report.activity = 'reading' AND EXISTS (
                    SELECT 1 FROM weread_reading_days AS weread
                    WHERE weread.account_id = report.user_id AND weread.day = report.day
                ))
                -- Keep the music fallback predicate aligned with prd.DURATION_SOURCES.
                AND NOT (report.activity = 'music' AND EXISTS (
                    SELECT 1 FROM user_daily_duration AS daily
                    WHERE daily.user_id = 'emby:' || report.user_id
                        AND daily.activity = 'music' AND daily.stat_date = report.day
                ))
                AND NOT (report.activity = 'music' AND EXISTS (
                    SELECT 1 FROM report_event AS event
                    WHERE event.user_id = 'emby:' || report.user_id
                        AND event.activity = 'music' AND event.stat_date = report.day
                ))
            UNION ALL
            SELECT day, 'movie' AS activity, duration_seconds
            FROM emby_movie_days
            WHERE account_id = :user_id AND day BETWEEN :start AND :end
            UNION ALL
            SELECT day, 'reading' AS activity, duration_seconds
            FROM weread_reading_days
            WHERE account_id = :user_id AND day BETWEEN :start AND :end
            UNION ALL
            SELECT day, 'exercise' AS activity, sum(duration_seconds) AS duration_seconds
            FROM workout_reports
            WHERE user_id = :user_id AND day BETWEEN :start AND :end
            GROUP BY day
            UNION ALL
            SELECT stat_date AS day, 'music' AS activity, duration_seconds
            FROM user_daily_duration
            WHERE user_id = 'emby:' || :user_id AND activity = 'music'
                AND stat_date BETWEEN :start AND :end
        ) AS daily_sources
        GROUP BY day, activity
        """,
        {
            "user_id": session.user_id,
            "start": start_date.isoformat(),
            "end": end_date.isoformat(),
        },
    )
    by_day = {
        start_date + timedelta(days=offset): dict.fromkeys(Activity, 0)
        for offset in range(number_of_days)
    }
    totals = dict.fromkeys(Activity, 0)
    for row in rows:
        day = date.fromisoformat(row["day"])
        activity = Activity(row["activity"])
        by_day[day][activity] = row["duration_seconds"]
        totals[activity] += row["duration_seconds"]

    return StatsResponse(
        timezone=session.timezone,
        days=[
            DailyStats(date=day, durations_seconds=durations)
            for day, durations in by_day.items()
        ],
        totals_seconds=totals,
    )


def emby_movie_sync_status(
    day: Annotated[CalendarDate, RoutePath(alias="date")],
    session: CurrentSession,
    database: Database,
) -> EmbyMovieSyncStatus:
    found = database.execute(
        """
        SELECT movie.duration_seconds, sync.first_day, sync.next_day, sync.needs_login,
               pending.day IS NOT NULL AS pending
        FROM emby_sync_accounts AS sync
        LEFT JOIN emby_movie_days AS movie ON movie.account_id = sync.account_id AND movie.day = :day
        LEFT JOIN emby_movie_pending_days AS pending ON pending.account_id = sync.account_id AND pending.day = :day
        WHERE sync.account_id = :account_id
        """,
        {"day": day.isoformat(), "account_id": session.user_id},
    ).fetchone()
    if found is None or day.isoformat() < found["first_day"]:
        return EmbyMovieSyncStatus(date=day, status="not_enrolled")
    if found["duration_seconds"] is not None:
        return EmbyMovieSyncStatus(date=day, status="synced", duration_seconds=found["duration_seconds"])
    if found["needs_login"]:
        return EmbyMovieSyncStatus(date=day, status="reauthorize")
    if found["pending"] or day.isoformat() >= found["next_day"]:
        return EmbyMovieSyncStatus(date=day, status="pending")
    return EmbyMovieSyncStatus(date=day, status="no_data")


app = create_app()
