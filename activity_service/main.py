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
from .home_tv import router as home_router
from .home_tv import run_weekly
from .models import Activity, CalendarDate, DailyReport, DailyStats, StatsResponse
from .observability import Observability, metrics
from .prd import router as prd_router
from .workouts import router as workouts_router

log = logging.getLogger("uvicorn.error.activity")


@asynccontextmanager
async def lifespan(app: FastAPI):
    initialize(app.state.database_path)
    app.state.dummy_password_hash = password_hasher.hash(secrets.token_urlsafe(32))
    stop = Event()
    task = None
    if os.environ.get("ACTIVITY_TV_REFRESH_ENABLED", "0") == "1":
        try:
            ptgen_key = load_ptgen_key()
        except ConfigurationError as exc:
            log.warning("%s. Continuing with PTGen disabled.", exc)
            ptgen_key = ""
        task = asyncio.create_task(run_weekly(app.state.database_path, ptgen_key, stop))
    try:
        yield
    finally:
        if task is not None:
            stop.set()
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


def create_app(database_path: Path | None = None) -> FastAPI:
    app = FastAPI(title="Activity Statistics API", version="0.1.0", lifespan=lifespan)
    app.state.database_path = database_path or Path(
        os.environ.get("ACTIVITY_DB_PATH", "data/activity.sqlite3")
    )
    app.state.auth_rate_limiter = AuthRateLimiter()
    app.state.observability = Observability()
    app.middleware("http")(cookie_session_middleware)
    app.include_router(auth_router)
    business_api = APIRouter(
        dependencies=[Depends(get_identity)], responses={401: COOKIE_AUTH_ERROR}
    )
    business_api.include_router(prd_router)
    business_api.include_router(home_router)
    business_api.include_router(workouts_router)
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
            FROM daily_reports
            WHERE user_id = :user_id AND day BETWEEN :start AND :end
            UNION ALL
            SELECT day, 'exercise' AS activity, sum(duration_seconds) AS duration_seconds
            FROM workout_reports
            WHERE user_id = :user_id AND day BETWEEN :start AND :end
            GROUP BY day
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


app = create_app()
