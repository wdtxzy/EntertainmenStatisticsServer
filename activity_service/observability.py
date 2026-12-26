import hmac
import json
import logging
import secrets
import sqlite3
from contextlib import closing
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter, time

from cryptography.fernet import InvalidToken
from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from starlette.exceptions import HTTPException

from .db import connect, is_database_unavailable

log = logging.getLogger("uvicorn.error.activity")
# Ephemeral fallback when the persistent key cannot be loaded.
_LOG_FALLBACK = secrets.token_bytes(32)


def utc_now() -> datetime:
    return datetime.now(UTC)


class Observability:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.musicops_events = Counter("activity_musicops_events_total", "MusicOps operations by outcome",
            ["outcome"], registry=self.registry)
        self.musicops_queue = Gauge("activity_musicops_queue", "MusicOps backlog and age (seconds)",
            ["measure"], registry=self.registry)
        self.musicops_sync = Counter(
            "activity_musicops_sync_total", "MusicOps account sync attempts by result",
            ["result"], registry=self.registry,
        )
        self.requests = Counter(
            "activity_api_requests_total",
            "Requests to API endpoints by event and HTTP response status",
            ["event", "status"],
            registry=self.registry,
        )
        self.latency = Histogram(
            "activity_api_duration_seconds",
            "Time spent processing API requests",
            ["event"],
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.15, 0.2, 0.3, 0.5, 1, 2.5, 5, 10),
            registry=self.registry,
        )

        self.http_requests = Counter(
            "activity_http_requests_total",
            "HTTP responses by route template",
            ["route", "method", "status"],
            registry=self.registry,
        )
        self.http_latency = Histogram(
            "activity_http_duration_seconds",
            "HTTP latency by route template",
            ["route", "method"],
            registry=self.registry,
        )
        self.external_requests = Counter(
            "activity_external_requests_total",
            "Outbound HTTP attempts",
            ["provider", "outcome"],
            registry=self.registry,
        )
        self.external_latency = Histogram(
            "activity_external_duration_seconds",
            "Outbound HTTP attempt duration",
            ["provider", "outcome"],
            registry=self.registry,
        )
        self.job_gauges = {
            column: Gauge(
                f"activity_job_{name}", description, ["job"], registry=self.registry
            )
            for column, name, description in (
                (
                    "last_success",
                    "last_success_timestamp_seconds",
                    "Last successful run (Unix time)",
                ),
                (
                    "last_failure",
                    "last_failure_timestamp_seconds",
                    "Last failed run (Unix time)",
                ),
                (
                    "consecutive_failures",
                    "consecutive_failures",
                    "Consecutive failed runs",
                ),
                ("duration", "last_duration_seconds", "Duration of the last run"),
            )
        }


current_observer: ContextVar[Observability | None] = ContextVar(
    "observer", default=None
)
JOB_WINDOWS = {"daily_tv": 26 * 3600, "daily_emby": 3600, "completion": 13 * 3600}
STARTUP_GRACE = 15 * 60


def record_run(path: Path, name: str, success: bool, duration: float) -> None:
    now = time()
    with closing(connect(path)) as db:
        db.execute(
            """
            INSERT INTO job_runs(job_name, last_success, last_failure, consecutive_failures, duration)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(job_name) DO UPDATE SET
                last_success = max(last_success, excluded.last_success),
                last_failure = max(last_failure, excluded.last_failure),
                consecutive_failures = CASE WHEN excluded.last_success > 0 THEN 0
                                            ELSE consecutive_failures + 1 END,
                duration = excluded.duration
            """,
            (
                name,
                now if success else 0,
                0 if success else now,
                int(not success),
                duration,
            ),
        )


def readiness(request: Request) -> JSONResponse:
    state = request.app.state
    checks = {name: False for name in state.enabled_jobs}
    readable_writable = False
    now = time()
    try:
        # mode=rw prevents a probe from creating a missing database file.
        uri = state.database_path.resolve().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("SELECT 1").fetchone()
            db.execute("INSERT INTO readiness_probe DEFAULT VALUES")
            runs = dict(db.execute("SELECT job_name, last_success FROM job_runs"))
            db.rollback()
        readable_writable = True
        for name in checks:
            checks[name] = (
                now - runs[name] <= JOB_WINDOWS[name]
                if name in runs
                else now - state.jobs_started_at <= STARTUP_GRACE
            )
    except (sqlite3.Error, OSError):
        pass
    cipher = False
    if state.emby_sync_cipher is not None:
        try:
            probe = b"readiness"
            cipher = (
                state.emby_sync_cipher.decrypt(state.emby_sync_cipher.encrypt(probe))
                == probe
            )
        except (InvalidToken, ValueError):
            pass
    ready = readable_writable and cipher and all(checks.values())
    return JSONResponse(
        {"database": readable_writable, "cipher": cipher, "jobs": checks},
        status_code=200 if ready else 503,
    )


def private_musicops_access(record: logging.LogRecord) -> bool:
    """Use ObservedRoute's template-only event instead of Uvicorn's raw target."""
    return not (isinstance(record.args,tuple) and len(record.args)>=3
                and str(record.args[2]).startswith("/v1/musicops/"))


logging.getLogger("uvicorn.access").addFilter(private_musicops_access)


class ObservedRoute(APIRoute):
    def get_route_handler(self):
        handle_request = super().get_route_handler()

        async def observe(request: Request) -> Response:
            observer = request.app.state.observability
            token = current_observer.set(observer)
            started = perf_counter()
            request.state.received_at = utc_now()
            reason: str | None = "internal_error"
            status = 500
            try:
                response = await handle_request(request)
                status, reason = response.status_code, None
                return response
            except RequestValidationError:
                status, reason = 422, "invalid_request"
                raise
            except HTTPException as exc:
                status = exc.status_code
                reason = {401: "authentication_failed", 422: "invalid_request"}.get(
                    status, "request_rejected"
                )
                raise
            except sqlite3.OperationalError as exc:
                if is_database_unavailable(exc):
                    status, reason = 503, "database_unavailable"
                raise
            finally:
                elapsed = perf_counter() - started
                current_observer.reset(token)
                observer.http_requests.labels(
                    self.path, request.method, str(status)
                ).inc()
                observer.http_latency.labels(self.path, request.method).observe(elapsed)
                observer.requests.labels(self.name, str(status)).inc()
                observer.latency.labels(self.name).observe(elapsed)
                event = {
                    "event": self.name,
                    "route": self.path,
                    "status": status,
                    "reason": reason,
                    "duration_ms": round(elapsed * 1000, 3),
                }
                user_id = getattr(request.state, "prd_user", None)
                if user_id is not None:
                    key = getattr(request.app.state, "log_hmac_key", _LOG_FALLBACK)
                    event["user_id_hash"] = hmac.digest(key, user_id.encode(), "sha256").hex()
                for name in ("type", "period", "returned_count"):
                    value = getattr(request.state, name, None)
                    if value is not None:
                        event[name] = value
                log.info("%s", json.dumps(event))

        return observe


def metrics(request: Request) -> Response:
    state = request.app.state
    try:
        uri = state.database_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            gauges = state.observability.musicops_queue
            for label, query in (
                (
                    "queued",
                    "SELECT count(*) FROM musicops_bindings WHERE status='active' AND next_attempt_at<=unixepoch()",
                ),
                (
                    "dirty_age_seconds",
                    "SELECT unixepoch()-min(oldest_dirty_at) FROM musicops_sync_state",
                ),
                (
                    "sync_lag_seconds",
                    "SELECT unixepoch()-min(coalesce(last_success_at,created_at)) FROM musicops_bindings WHERE status='active'",
                ),
                (
                    "active",
                    "SELECT count(*) FROM musicops_bindings WHERE status='active'",
                ),
                (
                    "yesterday_ready",
                    """SELECT count(DISTINCT account_id) FROM musicops_top_tracks JOIN musicops_bindings USING(account_id)
                    WHERE status='active' AND day=date('now','+8 hours','-1 day')""",
                ),
            ):
                gauges.labels(label).set(db.execute(query).fetchone()[0] or 0)
            for row in db.execute("SELECT * FROM job_runs"):
                for column, gauge in state.observability.job_gauges.items():
                    gauge.labels(row["job_name"]).set(row[column])
    except sqlite3.Error:
        pass
    return Response(
        generate_latest(request.app.state.observability.registry),
        headers={"Content-Type": CONTENT_TYPE_LATEST},
    )
