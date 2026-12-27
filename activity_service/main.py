import asyncio
import hmac
import logging
import os
import secrets
import sqlite3
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, time, timedelta
from ipaddress import ip_address, ip_network
from pathlib import Path
from threading import Event
from time import time as unix_time
from typing import Annotated
from zoneinfo import ZoneInfo

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi import Path as RoutePath
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import community, community_policy, stats
from .auth import (
    COOKIE_AUTH_ERROR,
    AuthRateLimiter,
    CurrentSession,
    cookie_session_middleware,
    get_identity,
    password_hasher,
)
from .auth import router as auth_router
from .compression import ApiGZipMiddleware
from .config import ConfigurationError, load_musicops, load_ptgen_key, music_cutoff
from .db import Database, initialize, is_database_unavailable
from .emby_history import router as emby_history_router
from .emby_identity import backfill
from .emby_sync import load_emby_keys, run_daily
from .home_feed import router as home_router
from .home_tv import run_daily_tv
from .models import (
    Activity,
    CalendarDate,
    DailyReport,
    DailyStats,
    EmbyMovieSyncStatus,
    StatsResponse,
)
from .musicops import router as musicops_router
from .musicops_sync import MusicOpsSync
from .notifications import router as notifications_router
from .observability import (
    Observability,
    ObservedRoute,
    current_observer,
    metrics,
    readiness,
)
from .prd import check_music_report, manual_movie_error
from .prd import router as prd_router
from .tv_completion import router as tv_completion_router
from .tv_completion import run_completion_scheduler
from .weread import router as weread_router
from .workouts import router as workouts_router

log = logging.getLogger("uvicorn.error.activity")


@asynccontextmanager
async def lifespan(app: FastAPI):
    music_cutoff()
    initialize(app.state.database_path)
    app.state.dummy_password_hash = password_hasher.hash(secrets.token_urlsafe(32))
    stop = Event()
    app.state.sync_stop = stop
    tasks = []
    tv_enabled = os.environ.get("ACTIVITY_TV_REFRESH_ENABLED", "0") == "1"
    ptgen_key = ""
    if tv_enabled:
        try:
            ptgen_key = load_ptgen_key()
        except ConfigurationError as exc:
            log.warning("%s. Continuing with PTGen disabled.", exc)
            ptgen_key = ""
    app.state.emby_sync_enabled = os.environ.get("ACTIVITY_EMBY_SYNC_ENABLED", "0") == "1"
    app.state.jobs_started_at = unix_time()
    app.state.enabled_jobs = (["daily_tv", "completion"] if tv_enabled else [])
    if app.state.emby_sync_enabled:
        app.state.enabled_jobs.append("daily_emby")
    binding = current_observer.set(app.state.observability)
    try:
        musicops_config = load_musicops()
    except ConfigurationError:
        log.warning("MusicOps disabled because its configuration is invalid")
        musicops_config = None
    if musicops_config is not None:
        app.state.musicops = MusicOpsSync(app.state.database_path, musicops_config, stop)
        tasks.append(asyncio.create_task(app.state.musicops.run()))
    else:
        app.state.musicops = None
    try:
        cipher, subkey = load_emby_keys(app.state.database_path)
        backfill(app.state.database_path, cipher, subkey)
    except (OSError, ValueError, InvalidToken):
        app.state.emby_sync_cipher = None
        log.error("Emby credentials unavailable because their encryption key could not be opened")
        if tv_enabled:
            tasks.append(asyncio.create_task(run_daily_tv(app.state.database_path, ptgen_key, stop)))
    else:
        app.state.emby_sync_cipher = cipher
        app.state.emby_fingerprint_key = subkey
        app.state.log_hmac_key = hmac.digest(subkey, b"activity/log-user/v1", "sha256")
        if tv_enabled:
            tasks.append(asyncio.create_task(run_daily_tv(app.state.database_path, ptgen_key, stop, cipher)))
        if app.state.emby_sync_enabled:
            tasks.append(asyncio.create_task(run_daily(app.state.database_path, cipher, stop)))
        if tv_enabled:
            tasks.append(asyncio.create_task(run_completion_scheduler(app.state.database_path, cipher, stop)))
    try:
        yield
    finally:
        current_observer.reset(binding)
        stop.set()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task


_INTERNAL_NETWORKS = tuple(
    ip_network(cidr)
    for cidr in (
        "127.0.0.0/8",
        "::1/128",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "fc00::/7",
    )
)


def internal_request(request: Request) -> bool:
    # A host proxy can itself be a trusted private peer. Reject forwarded
    # diagnostics even if its client address header was ignored by Uvicorn.
    if not request.client or any(
        h in request.headers
        for h in ("forwarded", "x-forwarded-for", "x-forwarded-proto")
    ):
        return False
    try:
        peer = ip_address(request.client.host)
    except ValueError:
        return False
    return any(peer in network for network in _INTERNAL_NETWORKS)


def create_app(database_path: Path | None = None) -> FastAPI:
    app = FastAPI(title="Activity Statistics API", version="0.1.0", lifespan=lifespan)
    app.state.database_path = database_path or Path(
        os.environ.get("ACTIVITY_DB_PATH", "data/activity.sqlite3")
    )
    app.state.auth_rate_limiter = AuthRateLimiter()
    app.state.community = community_policy.Settings.load()
    app.state.emby_sync_cipher = None
    app.state.observability = Observability()
    # Innermost, before BaseHTTPMiddleware turns short responses into streams.
    app.add_middleware(ApiGZipMiddleware)
    app.middleware("http")(cookie_session_middleware)
    app.add_middleware(community_policy.CommunityMiddleware)

    @app.middleware("http")
    async def internal_routes(request: Request, call_next):
        path = request.url.path.rstrip("/")
        if (
            path in {"/readyz", "/metrics", "/openapi.json", "/docs", "/redoc"}
            or path.startswith("/docs/")
        ) and not internal_request(request):
            return Response(status_code=404)
        return await call_next(request)

    app.include_router(auth_router)
    app.include_router(home_router)
    business_api = APIRouter(
        route_class=ObservedRoute, dependencies=[Depends(get_identity)], responses={401: COOKIE_AUTH_ERROR}
    )
    business_api.include_router(prd_router)
    business_api.include_router(community.router)
    business_api.include_router(notifications_router)
    business_api.include_router(tv_completion_router)
    business_api.include_router(workouts_router)
    business_api.include_router(emby_history_router)
    business_api.include_router(weread_router)
    business_api.include_router(musicops_router)
    app.add_exception_handler(RequestValidationError, validation_error)
    app.add_exception_handler(sqlite3.OperationalError, database_error)
    app.add_api_route("/healthz", health, methods=["GET"], tags=["health"])
    app.add_api_route("/readyz", readiness, methods=["GET"], tags=["health"])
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


async def validation_error(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    # Validation errors may contain the submitted password in their input or context.
    detail = [
        {key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": detail})


async def database_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, sqlite3.OperationalError)
    if is_database_unavailable(exc):
        if exc.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT:
            log.warning("stats_query_timeout query_type=%s", request.scope["route"].name)
        else:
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
    request: Request,
    report_date: Annotated[CalendarDate, RoutePath(alias="date")],
    activity: Activity,
    payload: DailyReport,
    session: CurrentSession,
    database: Database,
) -> Response:
    if activity == Activity.MOVIE:
        raise manual_movie_error()
    if activity == Activity.MUSIC:
        check_music_report(request.state.received_at)
    timezone = ZoneInfo(session.timezone)
    if report_date > datetime.now(timezone).date():
        raise HTTPException(422, "Report date is in the future in the account time zone")

    start = datetime.combine(report_date, time.min, timezone)
    end = datetime.combine(report_date + timedelta(days=1), time.min, timezone)
    # A change in UTC offset shortens or lengthens the local calendar day.
    start_offset, end_offset = start.utcoffset(), end.utcoffset()
    assert start_offset is not None and end_offset is not None  # Both use ZoneInfo.
    offset_change = end_offset - start_offset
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

    rows = stats.daily_durations(database, session.user_id, start_date, end_date)
    by_day = {
        start_date + timedelta(days=offset): dict.fromkeys(Activity, 0)
        for offset in range(number_of_days)
    }
    totals = dict.fromkeys(Activity, 0)
    for row in rows:
        day = date.fromisoformat(row["day"])
        activity = stats.Category(row["activity"]).dashboard_activity()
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
