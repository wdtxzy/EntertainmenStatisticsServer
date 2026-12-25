import logging
from io import BytesIO
from urllib.error import HTTPError, URLError

import pytest
from prometheus_client import generate_latest

from activity_service import http_client
from activity_service.observability import Observability, current_observer


@pytest.mark.parametrize(
    ("method", "failure", "outcome", "waits"),
    [
        ("GET", TimeoutError(), "timeout", [0.25, 0.5]),
        ("GET", URLError(ConnectionRefusedError()), "network", [0.25, 0.5]),
        ("GET", 429, "http_4xx", [5, 5]),
        ("GET", 503, "http_5xx", [5, 5]),
        ("GET", 401, "http_4xx", []),
        ("POST", 503, "http_5xx", []),
        ("POST", TimeoutError(), "timeout", []),
    ],
)
def test_failure_attempts_redaction_and_metrics(
    method, failure, outcome, waits, monkeypatch, caplog
):
    url = "https://example.org/bot123:secret/sendMessage?api_key=private&token=hidden"
    delays = []

    class Upstream:
        def open(self, req, timeout):
            assert timeout == 8
            if isinstance(failure, int):
                raise HTTPError(
                    url, failure, "secret", {"Retry-After": "3600"}, BytesIO()
                )
            raise failure

    monkeypatch.setattr(http_client, "build_opener", lambda _: Upstream())
    monkeypatch.setattr(http_client, "sleep", delays.append)
    monkeypatch.setattr(http_client.random, "uniform", lambda a, b: 0)
    observer = Observability()
    token = current_observer.set(observer)
    try:
        with pytest.raises(http_client.ExternalError), caplog.at_level(logging.WARNING):
            http_client.request_json(
                "telegram", method, url, headers={}, timeout=8, max_bytes=100
            )
    finally:
        current_observer.reset(token)
    assert delays == waits
    metrics = generate_latest(observer.registry).decode()
    assert (
        f'activity_external_requests_total{{outcome="{outcome}",provider="telegram"}} {1 + len(waits)}.0'
        in metrics
    )
    assert all(secret not in caplog.text for secret in ("private", "secret", "hidden"))


def test_retry_statuses_filters_http_retries(monkeypatch):
    calls = []

    class Upstream:
        def open(self, req, timeout):
            calls.append(1)
            raise HTTPError(
                "https://example.org", 429, "x", {"Retry-After": "1"}, BytesIO()
            )

    monkeypatch.setattr(http_client, "build_opener", lambda _: Upstream())
    monkeypatch.setattr(http_client, "sleep", lambda _: pytest.fail("unexpected retry"))
    with pytest.raises(http_client.ExternalError):
        http_client.request_json(
            "musicops",
            "GET",
            "https://example.org",
            headers={},
            timeout=8,
            max_bytes=100,
            retries=2,
            retry_statuses=frozenset({503}),
        )
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("body", "limit", "detail"),
    [(b"{", 10, "invalid_json"), (b"null", 3, "payload_too_large")],
)
def test_parse_failures_not_retried(body, limit, detail, monkeypatch):
    class Response(BytesIO):
        status = 200

    class Upstream:
        def open(self, req, timeout):
            return Response(body)

    monkeypatch.setattr(http_client, "build_opener", lambda _: Upstream())
    monkeypatch.setattr(http_client, "sleep", lambda _: pytest.fail("unexpected retry"))
    with pytest.raises(http_client.ExternalError) as caught:
        http_client.request_json(
            "douban",
            "GET",
            "https://example.org",
            headers={},
            timeout=7,
            max_bytes=limit,
        )
    assert caught.value.kind == "parse"
    assert caught.value.detail == detail


def test_trickling_response_has_an_attempt_deadline():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from time import monotonic, sleep

    class Slow(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    sleep(0.02)
            except OSError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Slow) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            started = monotonic()
            with pytest.raises(http_client.ExternalError) as caught:
                http_client.request_json(
                    "emby",
                    "GET",
                    f"http://127.0.0.1:{server.server_port}/",
                    headers={},
                    timeout=0.2,
                    max_bytes=100,
                    retries=0,
                )
            assert caught.value.kind == "timeout"
            assert monotonic() - started < 1
        finally:
            server.shutdown()
            thread.join()
