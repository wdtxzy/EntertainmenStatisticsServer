import hashlib
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from activity_service.auth import SESSION_IDLE_SECONDS
from activity_service.main import create_app

PASSWORD = "a long test password"
DAY = "2025-01-01"
NEXT_DAY = "2025-01-02"
EMPTY = {"movie": 0, "reading": 0, "exercise": 0, "music": 0}


@pytest.fixture
def database_path(tmp_path):
    return tmp_path / "activity.sqlite3"


@pytest.fixture
def client(database_path):
    with TestClient(create_app(database_path)) as test_client:
        yield test_client


def register(client, username, **fields):
    response = client.post(
        "/v1/auth/register", json={"username": username, "password": PASSWORD, **fields}
    )
    assert response.status_code == 201, response.text
    return response.json()


def login(client, username, installation_id=None):
    response = client.post(
        "/v1/auth/login",
        json={
            "username": username,
            "password": PASSWORD,
            "installation_id": str(installation_id or uuid4()),
        },
    )
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def report(client, auth, duration, revision=1, *, day=DAY, activity="music"):
    return client.put(
        f"/v1/daily-reports/{day}/{activity}",
        json={"duration_seconds": duration, "revision": revision},
        headers=auth,
    )


def stats(client, auth, start=DAY, end=DAY):
    return client.get(
        "/v1/daily-stats",
        params={"start_date": start, "end_date": end},
        headers=auth,
    )


def test_daily_max_totals_and_user_isolation(client):
    same_installation = uuid4()
    assert register(client, "Alice") == {"username": "alice", "timezone": "Asia/Shanghai"}
    register(client, "bob", timezone="America/New_York")
    alice_first = login(client, "ALICE", same_installation)
    alice_second = login(client, "alice")
    bob = login(client, "bob", same_installation)

    assert report(client, alice_first, 3000).status_code == 204
    assert report(client, alice_second, 2100).status_code == 204
    assert report(client, alice_second, 3600, day=NEXT_DAY).status_code == 204
    assert report(client, alice_first, 7200, activity="movie").status_code == 204
    assert report(client, alice_first, 1200, activity="reading").status_code == 204
    assert report(client, alice_second, 900, activity="exercise").status_code == 204
    assert report(client, bob, 1800).status_code == 204

    result = stats(client, alice_second, end="2025-01-03")
    assert result.status_code == 200, result.text
    assert result.json() == {
        "timezone": "Asia/Shanghai",
        "days": [
            {
                "date": DAY,
                "durations_seconds": {
                    "movie": 7200, "reading": 1200, "exercise": 900, "music": 3000
                },
            },
            {"date": NEXT_DAY, "durations_seconds": {**EMPTY, "music": 3600}},
            {"date": "2025-01-03", "durations_seconds": EMPTY},
        ],
        "totals_seconds": {"movie": 7200, "reading": 1200, "exercise": 900, "music": 6600},
    }
    bob_result = stats(client, bob).json()
    assert bob_result["timezone"] == "America/New_York"
    assert bob_result["totals_seconds"] == {**EMPTY, "music": 1800}


def test_retries_conflicts_and_downward_corrections(client):
    register(client, "alice")
    first = login(client, "alice")
    second = login(client, "alice")
    assert report(client, first, 3000, 2).status_code == 204
    assert report(client, second, 2100).status_code == 204
    assert report(client, first, 3000, 2).status_code == 204
    assert report(client, first, 4000, 2).status_code == 409
    assert report(client, first, 8000, 1).status_code == 409
    assert report(client, first, 0, 3).status_code == 204
    assert stats(client, first).json()["totals_seconds"]["music"] == 2100


def test_concurrent_reports_keep_the_highest_revision(client):
    register(client, "alice")
    auth = login(client, "alice")
    revisions = [9, 2, 1, 7, 6, 10, 8, 5, 4, 3]
    with ThreadPoolExecutor(max_workers=5) as executor:
        responses = list(executor.map(lambda rev: report(client, auth, rev, rev), revisions))
    assert all(response.status_code in (204, 409) for response in responses)
    assert responses[revisions.index(10)].status_code == 204
    assert stats(client, auth).json()["totals_seconds"]["music"] == 10


def test_date_and_duration_validation(client):
    register(client, "alice", timezone="America/New_York")
    auth = login(client, "alice")
    assert report(client, auth, 23 * 3600, day="2025-03-09").status_code == 204
    assert report(client, auth, 23 * 3600 + 1, 2, day="2025-03-09").status_code == 422
    assert report(client, auth, 25 * 3600, day="2025-11-02").status_code == 204
    assert report(client, auth, 25 * 3600 + 1, 2, day="2025-11-02").status_code == 422
    assert report(client, auth, 0, day="2025-02-29").status_code == 422
    assert report(client, auth, 0, day="0").status_code == 422
    assert report(client, auth, 0, day="9999-12-31").status_code == 422
    assert report(client, auth, 0, activity="walking").status_code == 422
    assert report(client, auth, "1").status_code == 422
    assert report(client, auth, -1).status_code == 422
    assert report(client, auth, 1, 0).status_code == 422
    assert report(client, auth, 1, 2**63).status_code == 422


def test_today_uses_the_account_timezone(client, monkeypatch):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2025, 1, 1, 12, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr("activity_service.main.datetime", FrozenDateTime)
    register(client, "east", timezone="Pacific/Kiritimati")
    register(client, "west", timezone="Pacific/Honolulu")
    eastern_date = "2025-01-02"
    assert report(client, login(client, "east"), 60, day=eastern_date).status_code == 204
    assert report(client, login(client, "west"), 60, day=eastern_date).status_code == 422


def test_inclusive_query_limits(client):
    register(client, "alice")
    auth = login(client, "alice")
    result = stats(client, auth, "2024-01-01", "2024-12-31")
    assert result.status_code == 200
    days = result.json()["days"]
    assert len(days) == 366
    assert days[0] == {"date": "2024-01-01", "durations_seconds": EMPTY}
    assert days[-1] == {"date": "2024-12-31", "durations_seconds": EMPTY}
    assert stats(client, auth, "2024-01-01", "2025-01-01").status_code == 422
    assert stats(client, auth, NEXT_DAY, DAY).status_code == 422
    assert stats(client, auth, "0", DAY).status_code == 422


def test_credentials_and_per_installation_sessions(client):
    register(client, "alice")
    duplicate = client.post("/v1/auth/register", json={"username": "ALICE", "password": PASSWORD})
    assert duplicate.status_code == 409
    for username, password in [("alice", "a wrong test password"), ("absent", PASSWORD)]:
        rejected = client.post(
            "/v1/auth/login",
            json={"username": username, "password": password, "installation_id": str(uuid4())},
        )
        assert rejected.status_code == 401
        assert rejected.json() == {"detail": "Invalid username or password"}

    rejected = client.post("/v1/auth/register", json={"username": "bob", "password": "private"})
    assert rejected.status_code == 422
    assert "private" not in rejected.text
    rejected = client.post(
        "/v1/auth/register",
        json={"username": "bob", "password": PASSWORD, "timezone": "localtime"},
    )
    assert rejected.status_code == 422
    unauthorized = stats(client, {})
    assert unauthorized.status_code == 401
    assert unauthorized.headers["WWW-Authenticate"] == "Bearer"
    assert report(client, {}, 120).status_code == 401

    device = uuid4()
    original = login(client, "alice", device)
    second = login(client, "alice")
    replacement = login(client, "alice", device)
    assert stats(client, original).status_code == 401
    assert report(client, replacement, 60).status_code == 204
    assert client.post("/v1/auth/logout", headers=replacement).status_code == 204
    assert stats(client, replacement).status_code == 401
    assert stats(client, second).json()["totals_seconds"]["music"] == 60


def test_session_expiration_and_renewal(client, database_path):
    register(client, "alice")
    auth = login(client, "alice")
    expired = login(client, "alice")
    token_hash = hashlib.sha256(expired["Authorization"].split()[1].encode()).digest()
    now = int(time.time())
    with closing(sqlite3.connect(database_path)) as database, database:
        database.execute("UPDATE sessions SET last_used_at = ?", (now - 86400,))
        database.execute(
            "UPDATE sessions SET last_used_at = ? WHERE token_hash = ?",
            (now - SESSION_IDLE_SECONDS, token_hash),
        )
    assert stats(client, expired).status_code == 401
    assert stats(client, auth).status_code == 200
    with closing(sqlite3.connect(database_path)) as database:
        latest = database.execute("SELECT max(last_used_at) FROM sessions").fetchone()[0]
    assert latest >= now


def test_database_persists_across_restarts(database_path):
    with TestClient(create_app(database_path)) as client:
        register(client, "alice")
        auth = login(client, "alice")
        assert report(client, auth, 1800).status_code == 204

    with TestClient(create_app(database_path)) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert "/v1/daily-reports/{date}/{activity}" in client.get("/openapi.json").json()["paths"]
        assert stats(client, auth).json()["totals_seconds"]["music"] == 1800


def test_registration_is_rate_limited_by_ip(client, monkeypatch):
    monkeypatch.setattr("activity_service.auth.monotonic", lambda: 120.0)
    for number in range(10):
        register(client, f"alice{number}")
    response = client.post("/v1/auth/register", json={"username": "alice10", "password": PASSWORD})
    assert response.status_code == 429
    assert 1 <= int(response.headers["Retry-After"]) <= 60
