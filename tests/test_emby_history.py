import json
import logging
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from activity_service import emby_sync
from activity_service.auth import SESSION_COOKIE_NAME
from activity_service.main import create_app
from activity_service.models import EmbyProfile


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ACTIVITY_EMBY_SYNC_ENABLED", "0")
    monkeypatch.setattr(
        "activity_service.auth.emby_profile",
        lambda key: EmbyProfile(
            user_id=key.removesuffix("-key"), user_name=key, display_name=key
        ),
    )
    with TestClient(create_app(tmp_path / "activity.sqlite3"), client=("127.0.0.1", 50000)) as client:
        yield client


def login(client, name):
    key = f"{name}-key"
    response = client.post(
        "/v1/auth/emby",
        json={
            "user_id": name,
            "user_name": name,
            "display_name": name,
            "installation_id": str(uuid4()),
        },
        headers={"Authorization": f"Bearer {key}"},
    )
    assert response.status_code == 200
    return {"Cookie": f"{SESSION_COOKIE_NAME}={response.cookies[SESSION_COOKIE_NAME]}"}


def test_history_uses_logged_in_accounts_key_filters_and_pagination(
    client, monkeypatch
):
    calls = []

    class UpstreamResponse(BytesIO):
        status = 200

    class Upstream:
        def open(self, request, timeout):
            url = urlsplit(request.full_url)
            assert url.netloc == urlsplit(emby_sync.EMBY_API_ROOT).netloc
            assert url.path == "/api/v1/me/history"
            authorization = request.get_header("Authorization")
            calls.append((authorization, parse_qs(url.query)))
            return UpstreamResponse(
                json.dumps(
                    {
                        "ok": True,
                        "data": [
                            {
                                "session_id": "911",
                                "watched_at": "2026-12-03T21:10:00+08:00",
                                "day_key": "2026-12-03",
                                "media": {
                                    "item_id": "283",
                                    "type": "episode",
                                    "title": "一部剧",
                                    "private_field": authorization,
                                },
                                "playback": {"effective_watch_seconds": 2430},
                            }
                        ],
                        "meta": {
                            "total": 21,
                            "limit": 10,
                            "offset": 10,
                            "next_cursor": "20",
                            "has_more": True,
                        },
                    }
                ).encode()
            )

    monkeypatch.setattr("activity_service.http_client.build_opener", lambda _: Upstream())
    monkeypatch.setattr("activity_service.http_client.sleep", lambda _: None)
    path = "/v1/emby/history"
    assert client.get(path).status_code == 401
    alice = login(client, "alice")
    bob = login(client, "bob")
    response = client.get(
        path,
        headers=alice,
        params={
            "from": "2026-12-01",
            "to": "2026-12-04",
            "media_kind": "episode",
            "q": "一部剧",
            "limit": 10,
            "cursor": "10",
            "include_untrusted": 1,
        },
    )
    assert response.status_code == 200, response.json()
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {
        "data": [
            {
                "session_id": "911",
                "watched_at": "2026-12-03T21:10:00+08:00",
                "day_key": "2026-12-03",
                "media": {"item_id": "283", "type": "episode", "title": "一部剧"},
                "playback": {"effective_watch_seconds": 2430},
            }
        ],
        "meta": {
            "total": 21,
            "limit": 10,
            "offset": 10,
            "next_cursor": "20",
            "has_more": True,
        },
    }
    assert client.get(path, headers=bob).status_code == 200
    assert calls == [
        (
            "Bearer alice-key",
            {
                "from": ["2026-12-01"],
                "to": ["2026-12-04"],
                "media_kind": ["episode"],
                "q": ["一部剧"],
                "limit": ["10"],
                "cursor": ["10"],
                "include_untrusted": ["1"],
            },
        ),
        ("Bearer bob-key", {"limit": ["50"]}),
    ]
    invalid = [
        {"user_id": "bob"},
        {"limit": 201},
        {"cursor": "one"},
        {"cursor": "0", "offset": 0},
        {"from": "2026-12-04", "to": "2026-12-01"},
        {"from": "2025-12-01", "to": "2026-12-04"},
    ]
    for query in invalid:
        assert client.get(path, headers=alice, params=query).status_code == 422
    assert len(calls) == 2


def test_history_preserves_retry_after_and_requires_reauthorization(
    client, monkeypatch
):
    headers = login(client, "alice")
    statuses = [429] + [503] * 3 + [401]

    class Upstream:
        def open(self, request, timeout):
            status = statuses.pop(0)
            raise HTTPError(
                request.full_url, status, "upstream error", {"Retry-After": "12"}, None
            )

    monkeypatch.setattr("activity_service.http_client.build_opener", lambda _: Upstream())
    monkeypatch.setattr("activity_service.http_client.sleep", lambda _: None)
    path = "/v1/emby/history"
    limited = client.get(path, headers=headers)
    assert limited.status_code == 429
    assert limited.headers["Retry-After"] == "12"
    assert client.get(path, headers=headers).status_code == 503
    for _ in range(2):
        response = client.get(path, headers=headers)
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "emby_reauthorize"
    assert statuses == []


@pytest.mark.parametrize(
    ("year", "series_year", "expected"),
    [
        (0, 0, (None, None)),
        (-1, 2026, (None, 2026)),
        (2025, -1, (2025, None)),
        (None, None, (None, None)),
        (1999, 1998, (1999, 1998)),
    ],
)
def test_history_normalizes_unknown_years_independently(
    client, monkeypatch, year, series_year, expected
):
    headers = login(client, "alice")
    data = {
        "ok": True,
        "data": [
            {
                "session_id": "1",
                "watched_at": "2026-12-26T14:00:00+08:00",
                "day_key": "2026-12-26",
                "media": {
                    "item_id": "a",
                    "type": "episode",
                    "title": "测试剧",
                    "runtime_seconds": 2700,
                    "year": year,
                    "series": {"id": "s", "title": "测试剧", "year": series_year},
                },
                "playback": {"effective_watch_seconds": 8000},
            }
        ],
        "meta": {"total": 1, "limit": 50, "offset": 0, "has_more": False},
    }
    monkeypatch.setattr("activity_service.http_client.request_json", lambda *a, **kw: data)
    response = client.get("/v1/emby/history", headers=headers)
    assert response.status_code == 200
    record = response.json()["data"][0]
    assert (record["media"]["year"], record["media"]["series"]["year"]) == expected
    assert record["playback"]["effective_watch_seconds"] == 8000


def test_history_503_logs_redacted_failure_context(client, monkeypatch, caplog):
    headers = login(client, "alice")

    class Upstream:
        def open(self, request, timeout):
            raise HTTPError(
                request.full_url,
                503,
                "upstream failure secret-token",
                {},
                None,
            )

    monkeypatch.setattr("activity_service.http_client.build_opener", lambda _: Upstream())
    monkeypatch.setattr("activity_service.http_client.sleep", lambda _: None)
    with caplog.at_level(logging.WARNING, logger="uvicorn.error.activity"):
        response = client.get(
            "/v1/emby/history",
            headers=headers,
            params={"from": "2026-12-01", "to": "2026-12-02", "limit": 7},
        )
    assert response.status_code == 503
    metrics = client.get("/metrics").text
    assert 'activity_external_requests_total{outcome="http_5xx",provider="emby"} 3.0' in metrics
    assert "reason=upstream_status" in caplog.text
    assert "from=2026-12-01" in caplog.text
    assert "to=2026-12-02" in caplog.text
    assert "limit=7" in caplog.text
    assert "upstream_status=503" in caplog.text
    assert "secret-token" not in caplog.text
