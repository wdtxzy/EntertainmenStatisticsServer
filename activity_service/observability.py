import hashlib
import json
import logging
import sqlite3
from datetime import UTC, datetime
from time import perf_counter

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)
from starlette.exceptions import HTTPException

from .db import is_database_unavailable

log = logging.getLogger("uvicorn.error.activity")


def utc_now() -> datetime:
    return datetime.now(UTC)


class Observability:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "activity_api_requests_total",
            "Requests to PRD endpoints by event and HTTP response status",
            ["event", "status"],
            registry=self.registry,
        )
        self.latency = Histogram(
            "activity_api_duration_seconds",
            "Time spent processing PRD requests",
            ["event"],
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.15, 0.2, 0.3, 0.5, 1, 2.5, 5, 10),
            registry=self.registry,
        )


class ObservedRoute(APIRoute):
    def get_route_handler(self):
        handle_request = super().get_route_handler()

        async def observe(request: Request) -> Response:
            started = perf_counter()
            request.state.received_at = utc_now()
            status, reason = 500, "internal_error"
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
                observer = request.app.state.observability
                observer.requests.labels(self.name, str(status)).inc()
                observer.latency.labels(self.name).observe(elapsed)
                event = {
                    "event": self.name,
                    "status": status,
                    "reason": reason,
                    "duration_ms": round(elapsed * 1000, 3),
                }
                user_id = getattr(request.state, "prd_user", None)
                if user_id is not None:
                    event["user_id_hash"] = hashlib.sha256(user_id.encode()).hexdigest()
                for name in ("type", "period", "returned_count"):
                    value = getattr(request.state, name, None)
                    if value is not None:
                        event[name] = value
                log.info("%s", json.dumps(event))

        return observe


def metrics(request: Request) -> Response:
    return Response(
        generate_latest(request.app.state.observability.registry),
        headers={"Content-Type": CONTENT_TYPE_LATEST},
    )
