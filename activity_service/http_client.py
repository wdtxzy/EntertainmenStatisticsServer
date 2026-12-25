"""Bounded JSON requests. Metrics describe individual HTTP attempts."""

import errno
import json
import logging
import random
import socket
import ssl
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.client import (
    HTTPConnection,
    HTTPException,
    HTTPSConnection,
    IncompleteRead,
    RemoteDisconnected,
)
from threading import Timer
from time import perf_counter, sleep
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    Request,
    build_opener,
)

from .observability import current_observer

log = logging.getLogger("uvicorn.error.activity")


class NoRedirect(HTTPRedirectHandler, HTTPHandler, HTTPSHandler):
    """One deadline per attempt, including slow headers and chunked/error bodies."""

    def __init__(self, deadline: float):
        super().__init__()
        self.deadline = deadline
        self.timer: Timer | None = None

    def arm(self, sock: socket.socket) -> None:
        def interrupt() -> None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # Already closed.

        self.timer = Timer(max(0, self.deadline - perf_counter()), interrupt)
        self.timer.daemon = True
        self.timer.start()

    def http_open(self, req):
        handler = self

        class Connection(HTTPConnection):
            def connect(self):
                super().connect()
                handler.arm(self.sock)

        return self.do_open(Connection, req)

    def https_open(self, req):
        handler = self

        class Connection(HTTPSConnection):
            def connect(self):
                super().connect()
                handler.arm(self.sock)

        return self.do_open(Connection, req)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ExternalError(Exception):
    def __init__(
        self,
        kind: str,
        *,
        status: int | None = None,
        retry_after: str = "",
        retryable: bool = False,
        description: str = "",
        detail: str = "",
    ) -> None:
        super().__init__(kind)
        self.kind = kind
        self.status = status
        self.retry_after = retry_after
        self.retryable = retryable
        self.description = description  # Used only for Telegram's local error mapping.
        self.detail = detail

    @property
    def outcome(self) -> str:
        if self.kind != "http_status":
            return self.kind
        if self.status is not None and 400 <= self.status < 600:
            return f"http_{self.status // 100}xx"
        return "network"  # Unexpected protocol status, including blocked redirects.


def redacted_url(url: str) -> str:
    # Path segments can contain PTGen or Telegram credentials. Query strings,
    # userinfo and fragments are equally unnecessary for diagnosing retries.
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname}/[redacted]"


def _retry_delay(header: str, backoff: float, attempt: int) -> float:
    if header:
        try:
            if header.isascii() and header.isdigit():
                return min(float(header), 5.0)
            when = parsedate_to_datetime(header)
            return min(5.0, max(0.0, (when - datetime.now(UTC)).total_seconds()))
        except (OverflowError, TypeError, ValueError):
            pass
    base = min(5.0, backoff * 2**attempt)
    return min(5.0, base + random.uniform(0.0, base * 0.25))


def _reject_constant(value: str) -> None:
    raise ValueError("Non-finite JSON number")


def _read(request: Request, provider: str, timeout: float, max_bytes: int) -> Any:
    handler = NoRedirect(perf_counter() + timeout)
    try:
        return _read_response(handler, request, provider, timeout, max_bytes)
    finally:
        if handler.timer:
            handler.timer.cancel()
        # shutdown can surface as EOF, a short body or a network exception.
        if perf_counter() >= handler.deadline:
            raise ExternalError("timeout", retryable=True) from None


def _read_response(
    handler: NoRedirect, request: Request, provider: str, timeout: float, max_bytes: int
) -> Any:
    try:
        with build_opener(handler).open(request, timeout=timeout) as response:
            status = response.status
            raw = response.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise ExternalError("parse", detail="payload_too_large")
            if status != 200:
                raise ExternalError("http_status", status=status)
        try:
            if provider in {"douban", "tvmaze", "ptgen", "musicops"}:
                return json.loads(raw, parse_constant=_reject_constant)
            return json.loads(raw)
        except (ValueError, RecursionError):
            raise ExternalError("parse", status=status, detail="invalid_json") from None
    except HTTPError as exc:
        with exc:
            description = ""
            field = ""
            if provider == "musicops" and exc.code == 400:
                try:
                    payload = json.loads(exc.read(4097))
                    if isinstance(payload, dict) and payload.get("field") in (
                        "cursor", "limit", "tz", "from", "to", "from/to"
                    ):
                        field = payload["field"]
                except (ValueError, RecursionError, OSError, HTTPException):
                    pass
            if provider == "telegram":
                try:
                    payload = json.loads(exc.read(64_001))
                    if isinstance(payload, dict):
                        description = str(payload.get("description", ""))
                except (ValueError, RecursionError, OSError, HTTPException):
                    pass
            raise ExternalError(
                "http_status",
                status=exc.code,
                description=description,
                detail=field,
                retry_after=exc.headers.get("Retry-After", "") if exc.headers else "",
                retryable=exc.code in (429, 502, 503, 504),
            ) from None
    except (OSError, HTTPException) as exc:
        reason = exc.reason if isinstance(exc, URLError) else exc
        if isinstance(reason, TimeoutError):
            raise ExternalError("timeout", retryable=True) from None
        transient = isinstance(
            reason,
            (ConnectionError, socket.gaierror, IncompleteRead, RemoteDisconnected),
        )
        if isinstance(reason, OSError) and not isinstance(reason, ssl.SSLError):
            transient |= reason.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH)
        raise ExternalError("network", retryable=transient) from None


def request_json(
    provider: str,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    body: bytes | None = None,
    timeout: float,
    max_bytes: int,
    retries: int = 2,
    backoff: float = 0.25,
    retry_statuses: frozenset[int] | None = None,
) -> Any:
    request = Request(url, data=body, method=method)
    for key, value in headers.items():
        request.add_unredirected_header(key, value)
    attempts = 1 + (min(2, max(0, retries)) if method == "GET" else 0)
    observer = current_observer.get()
    for attempt in range(attempts):
        started = perf_counter()
        outcome = "ok"
        try:
            return _read(request, provider, timeout, max_bytes)
        except ExternalError as exc:
            outcome = exc.outcome
            log.warning(
                "External request provider=%s outcome=%s url=%s attempt=%d",
                provider,
                outcome,
                "[redacted]" if provider == "musicops" else redacted_url(url),
                attempt + 1,
            )
            if (
                attempt + 1 == attempts
                or not exc.retryable
                or (
                    retry_statuses is not None
                    and exc.kind == "http_status"
                    and exc.status not in retry_statuses
                )
            ):
                raise
            delay = _retry_delay(exc.retry_after, backoff, attempt)
        finally:
            if observer is not None:
                observer.external_requests.labels(provider, outcome).inc()
                observer.external_latency.labels(provider, outcome).observe(
                    perf_counter() - started
                )
        sleep(delay)
    raise AssertionError("No HTTP attempt made")
