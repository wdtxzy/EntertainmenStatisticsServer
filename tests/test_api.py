import hashlib
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from activity_service.auth import (
    EMBY_PROFILE_MAX_BYTES,
    SESSION_COOKIE_NAME,
    SESSION_IDLE_SECONDS,
)
from activity_service.main import create_app
from activity_service.periods import SHANGHAI

PASSWORD = "a long test password"
DAY = "2025-01-01"
NEXT_DAY = "2025-01-02"
EMPTY = {"movie": 0, "reading": 0, "exercise": 0, "music": 0}
EMBY_USER = {
    "user_id": "emby-test-user",
    "user_name": "alice",
    "display_name": "Verified name",
    "avatar_url": "https://emby.example/avatar",
}
EMBY_KEY = {"Authorization": "Bearer test-api-key"}


@pytest.fixture
def database_path(tmp_path):
    return tmp_path / "activity.sqlite3"


@pytest.fixture
def client(database_path):
    with TestClient(create_app(database_path), client=("127.0.0.1", 50000)) as test_client:
        yield test_client


@pytest.fixture
def emby_source(monkeypatch):
    source = {
        "status": 200,
        "body": json.dumps({"ok": True, "data": EMBY_USER}).encode(),
        "headers": {},
        "requests": [],
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            source["requests"].append((self.path, self.headers.get("Authorization")))
            self.send_response(source["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(source["body"])))
            for key, value in source["headers"].items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(source["body"])

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr("activity_service.auth.EMBY_PROFILE_URL", f"{origin}/api/v1/me")
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield source
        finally:
            server.shutdown()
            thread.join()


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
    return cookie_headers(response)


def cookie_headers(response):
    value = response.cookies[SESSION_COOKIE_NAME]
    return {"Cookie": f"{SESSION_COOKIE_NAME}={value}"}


def report(client, auth, duration, revision=1, *, day=DAY, activity="music"):
    return client.put(
        f"/v1/daily-reports/{day}/{activity}",
        json={"duration_seconds": duration, "revision": revision},
        headers={"Cookie": "", **auth},
    )


def prd_report(
    client, auth, duration, session_id, *, client_timestamp="2026-06-17T09:00:00+08:00"
):
    return client.post(
        "/v1/reports",
        headers=auth,
        json={
            "type": "music",
            "durationSeconds": duration,
            "sessionId": session_id,
            "clientTimestamp": client_timestamp,
        },
    )


def stats(client, auth, start=DAY, end=DAY):
    return client.get(
        "/v1/daily-stats",
        params={"start_date": start, "end_date": end},
        headers={"Cookie": "", **auth},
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
    assert report(client, alice_first, 7200, activity="movie").status_code == 422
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
                    "movie": 0, "reading": 1200, "exercise": 900, "music": 3000
                },
            },
            {"date": NEXT_DAY, "durations_seconds": {**EMPTY, "music": 3600}},
            {"date": "2025-01-03", "durations_seconds": EMPTY},
        ],
        "totals_seconds": {"movie": 0, "reading": 1200, "exercise": 900, "music": 6600},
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


def test_workouts_accept_dst_transition_days_in_the_account_timezone(client, monkeypatch):
    register(client, "new-york", timezone="America/New_York")
    auth = login(client, "new-york")

    class FrozenDateTime(datetime):
        current = datetime(2025, 3, 9, 6, 30, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    monkeypatch.setattr("activity_service.workouts.datetime", FrozenDateTime)
    for day, duration, key, current in (
        ("2025-03-09", 23 * 3600, "spring-forward", datetime(2025, 3, 9, 6, 30, tzinfo=UTC)),
        ("2025-11-02", 25 * 3600, "fall-back", datetime(2025, 11, 2, 5, 30, tzinfo=UTC)),
    ):
        FrozenDateTime.current = current
        response = client.post(
            "/v1/workouts",
            json={
                "date": day,
                "duration_seconds": duration,
                "activity_type": 37,
                "calories_kcal": 240,
            },
            headers={**auth, "Idempotency-Key": key},
        )
        assert response.status_code == 204, response.text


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


def test_daily_stats_handles_leap_day_and_cross_year_boundaries(client):
    register(client, "alice")
    auth = login(client, "alice")
    assert report(client, auth, 120, day="2024-02-29", activity="reading").status_code == 204
    assert report(client, auth, 300, day="2024-12-31", activity="music").status_code == 204
    assert report(client, auth, 600, day="2025-01-01", activity="music").status_code == 204

    result = stats(client, auth, "2024-12-31", "2025-01-01")

    assert result.status_code == 200
    assert result.json()["days"] == [
        {"date": "2024-12-31", "durations_seconds": {**EMPTY, "music": 300}},
        {"date": "2025-01-01", "durations_seconds": {**EMPTY, "music": 600}},
    ]
    assert result.json()["totals_seconds"] == {**EMPTY, "music": 900}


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
    token_hash = hashlib.sha256(expired["Cookie"].split("=", 1)[1].encode()).digest()
    now = int(time.time())
    with closing(sqlite3.connect(database_path)) as database, database:
        database.execute("UPDATE sessions SET last_used_at = ?", (now - 86400,))
        database.execute(
            "UPDATE sessions SET last_used_at = ? WHERE token_hash = ?",
            (now - SESSION_IDLE_SECONDS, token_hash),
        )
    assert stats(client, expired).status_code == 401
    assert client.get("/v1/home/tv-shows", headers=expired).status_code == 401
    assert stats(client, auth).status_code == 200
    with closing(sqlite3.connect(database_path)) as database:
        latest = database.execute("SELECT max(last_used_at) FROM sessions").fetchone()[0]
    assert latest >= now


def test_emby_login_links_only_verified_id_and_preserves_daily_data(client, database_path, emby_source):
    register(client, "alice")
    local_auth = login(client, "alice")
    assert report(client, local_auth, 400, activity="reading").status_code == 204

    payload = {**EMBY_USER, "installation_id": str(uuid4())}
    assert client.post("/v1/auth/emby", json=payload).status_code == 401
    mismatched = client.post(
        "/v1/auth/emby", json={**payload, "user_id": "someone-else"}, headers=EMBY_KEY
    )
    assert mismatched.status_code == 403
    with closing(sqlite3.connect(database_path)) as database:
        assert database.execute("SELECT count(*) FROM emby_profiles").fetchone()[0] == 0

    first = client.post(
        "/v1/auth/emby", json={**payload, "display_name": "Unverified"}, headers=EMBY_KEY
    )
    assert first.status_code == 200, first.text
    assert first.headers["Cache-Control"] == "no-store"
    assert first.json()["profile"] == EMBY_USER
    assert first.json()["timezone"] == "Asia/Shanghai"
    assert set(first.json()) == {"timezone", "profile", "account_id", "alias_user_ids"}
    assert first.json()["alias_user_ids"] == [EMBY_USER["user_id"]]
    first_auth = cookie_headers(first)
    home = client.get("/v1/home/tv-shows", headers=first_auth)
    assert home.status_code == 200
    assert home.headers["Cache-Control"] == "no-store"
    assert stats(client, first_auth).json()["totals_seconds"]["movie"] == 0
    denied = report(client, first_auth, 9154, activity="movie")
    assert denied.status_code == 422
    assert denied.json()["detail"]["code"] == "MOVIE_MANUAL_REPORT_DISABLED"
    with closing(sqlite3.connect(database_path)) as database:
        emby_account_id = database.execute(
            "SELECT account_id FROM emby_profiles WHERE external_user_id = ?",
            (EMBY_USER["user_id"],),
        ).fetchone()[0]
        assert first.json()["account_id"] == str(emby_account_id)
        database.execute(
            "INSERT INTO daily_reports VALUES (?,?,'movie','legacy',9154,1)",
            (emby_account_id, DAY),
        )
        database.commit()
        row = database.execute(
            "SELECT display_name, length(token_hash) FROM prd_users WHERE user_id = ?",
            (f"emby:{emby_account_id}",),
        ).fetchone()
        assert tuple(row) == ("Verified name", 32)
    assert (
        client.post(
            "/v1/auth/prd",
            headers={
                "X-User-Id": f"emby:{emby_account_id}",
                "Authorization": "Bearer test-api-key",
            },
        ).status_code
        == 401
    )

    updated_profile = {**EMBY_USER, "display_name": "Renamed account"}
    emby_source["body"] = json.dumps({"ok": True, "data": updated_profile}).encode()
    second = client.post("/v1/auth/emby", json=payload, headers=EMBY_KEY)
    assert second.status_code == 200, second.text
    assert second.json()["profile"]["display_name"] == "Renamed account"
    assert second.json()["account_id"] == first.json()["account_id"]
    second_auth = cookie_headers(second)
    assert stats(client, first_auth).status_code == 401
    assert stats(client, second_auth).json()["totals_seconds"]["movie"] == 9154
    assert stats(client, local_auth).json()["totals_seconds"]["reading"] == 400
    with closing(sqlite3.connect(database_path)) as database:
        assert database.execute(
            "SELECT display_name FROM prd_users WHERE user_id = ?",
            (f"emby:{emby_account_id}",),
        ).fetchone()[0] == "Renamed account"
    assert emby_source["requests"] == [("/api/v1/me", EMBY_KEY["Authorization"])] * 3
    with closing(sqlite3.connect(database_path)) as database:
        assert database.execute("SELECT count(*) FROM users").fetchone()[0] == 2
        assert database.execute("SELECT count(*) FROM emby_profiles").fetchone()[0] == 1


def test_emby_single_weread_sync_and_music_report_feed_leaderboards_and_daily_stats(
    client, database_path, emby_source, monkeypatch
):
    now = datetime(2026, 6, 17, 10, tzinfo=SHANGHAI)
    monkeypatch.setattr("activity_service.observability.utc_now", lambda: now.astimezone(UTC))
    login = client.post(
        "/v1/auth/emby",
        json={**EMBY_USER, "installation_id": str(uuid4())},
        headers=EMBY_KEY,
    )
    assert login.status_code == 200, login.text
    auth = cookie_headers(login)
    days = [
        {"date": "2026-06-15", "duration_seconds": 50},
        {"date": "2026-06-16", "duration_seconds": 100},
        {"date": "2026-06-17", "duration_seconds": 40},
        {"date": "2026-06-01", "duration_seconds": 80},
        {"date": "2026-05-31", "duration_seconds": 70},
    ]
    response = client.put(
        "/v1/weread/reading-days",
        headers=auth,
        json={"source_account_hash": "weread-source", "days": days},
    )
    assert response.status_code == 200
    assert response.json() == {"upserted_days": 5}
    response = client.post(
        "/v1/reports",
        headers=auth,
        json={
            "type": "music",
            "durationSeconds": 30,
            "sessionId": "music-once",
            "clientTimestamp": "2026-06-17T09:00:00+08:00",
        },
    )
    assert response.status_code == 204

    expected = {
        "yesterday": {"reading": 100, "music": 0, "total": 100},
        "this_week": {"reading": 190, "music": 30, "total": 220},
        "this_month": {"reading": 270, "music": 30, "total": 300},
        "last_month": {"reading": 70, "music": 0, "total": 70},
    }
    with closing(sqlite3.connect(database_path)) as database:
        account_id = database.execute(
            "SELECT account_id FROM emby_profiles WHERE external_user_id = ?",
            (EMBY_USER["user_id"],),
        ).fetchone()[0]
    for period, values in expected.items():
        for activity in ("music", "reading", "total"):
            result = client.get(
                "/v1/leaderboards",
                headers=auth,
                params={"type": activity, "period": period},
            )
            assert result.status_code == 200, result.text
            body = result.json()
            assert body["me"]["durationSeconds"] == values[activity]
            if values[activity]:
                assert body["entries"][0]["userId"] == f"emby:{account_id}"
                assert body["entries"][0]["displayName"] == "Verified name"
                assert body["entries"][0]["durationSeconds"] == values[activity]
            else:
                assert body["entries"] == []

    daily = client.get(
        "/v1/daily-stats",
        headers=auth,
        params={"start_date": "2026-06-17", "end_date": "2026-06-17"},
    )
    assert daily.status_code == 200
    assert daily.json()["totals_seconds"]["music"] == 30
    assert daily.json()["totals_seconds"]["reading"] == 40

    legacy_token = "legacy-prd-token"
    with closing(sqlite3.connect(database_path)) as database:
        database.execute(
            "INSERT INTO prd_users (user_id, token_hash) VALUES (?, ?)",
            ("legacy", hashlib.sha256(legacy_token.encode()).digest()),
        )
        database.commit()
    legacy_login = client.post(
        "/v1/auth/prd",
        headers={"X-User-Id": "legacy", "Authorization": f"Bearer {legacy_token}"},
    )
    assert legacy_login.status_code == 204
    legacy_auth = cookie_headers(legacy_login)
    assert (
        client.post(
            "/v1/reports",
            headers=legacy_auth,
            json={
                "type": "music",
                "durationSeconds": 40,
                "sessionId": "legacy-music",
                "clientTimestamp": "2026-06-17T09:00:00+08:00",
            },
        ).status_code
        == 204
    )
    coexisting = client.get(
        "/v1/leaderboards",
        headers=auth,
        params={"type": "music", "period": "this_week"},
    ).json()
    assert {entry["userId"] for entry in coexisting["entries"]} == {
        f"emby:{account_id}",
        "legacy",
    }


def test_music_daily_stats_uses_report_source_when_daily_report_also_exists(
    client, emby_source, monkeypatch
):
    now = datetime(2026, 6, 15, 10, tzinfo=SHANGHAI)
    monkeypatch.setattr("activity_service.observability.utc_now", lambda: now.astimezone(UTC))
    login_response = client.post(
        "/v1/auth/emby",
        json={**EMBY_USER, "installation_id": str(uuid4())},
        headers=EMBY_KEY,
    )
    assert login_response.status_code == 200, login_response.text
    auth = cookie_headers(login_response)

    assert prd_report(client, auth, 900, "music-only-report").status_code == 204
    now = datetime(2026, 6, 17, 10, tzinfo=SHANGHAI)
    assert report(client, auth, 1200, day="2026-06-16").status_code == 204
    assert report(client, auth, 3600, day="2026-06-17").status_code == 204
    assert prd_report(client, auth, 1800, "music-and-daily-report").status_code == 204
    now = datetime(2026, 6, 18, 10, tzinfo=SHANGHAI)

    daily = client.get(
        "/v1/daily-stats",
        headers=auth,
        params={"start_date": "2026-06-15", "end_date": "2026-06-17"},
    )
    assert daily.status_code == 200, daily.text
    body = daily.json()
    assert [item["durations_seconds"]["music"] for item in body["days"]] == [
        900,
        1200,
        1800,
    ]
    assert body["totals_seconds"]["music"] == 3900

    leaderboard = client.get(
        "/v1/leaderboards",
        headers=auth,
        params={"type": "music", "period": "yesterday"},
    )
    assert leaderboard.status_code == 200, leaderboard.text
    assert leaderboard.json()["me"]["durationSeconds"] == 1800


def test_emby_dashboard_groups_multiple_installations_and_supports_corrections(client, emby_source):
    auth = []
    for _ in range(2):
        result = client.post(
            "/v1/auth/emby", json={**EMBY_USER, "installation_id": str(uuid4())}, headers=EMBY_KEY
        )
        assert result.status_code == 200, result.text
        auth.append(cookie_headers(result))
    first, second = auth
    assert report(client, first, 9154, activity="reading").status_code == 204
    assert report(client, first, 9154, activity="reading").status_code == 204
    assert report(client, first, 5000, activity="reading").status_code == 409
    assert report(client, second, 4000, activity="reading").status_code == 204
    assert report(client, first, 0, revision=2, activity="reading").status_code == 204
    assert report(client, first, 9154, activity="reading").status_code == 409
    assert (
        report(client, second, 2100, day=NEXT_DAY, activity="reading").status_code
        == 204
    )
    dashboard = stats(client, first, end="2025-01-03").json()
    assert dashboard == {
        "timezone": "Asia/Shanghai",
        "days": [
            {"date": DAY, "durations_seconds": {**EMPTY, "reading": 4000}},
            {"date": NEXT_DAY, "durations_seconds": {**EMPTY, "reading": 2100}},
            {"date": "2025-01-03", "durations_seconds": EMPTY},
        ],
        "totals_seconds": {**EMPTY, "reading": 6100},
    }


@pytest.mark.parametrize(
    ("upstream_status", "expected"), [(401, 401), (403, 401), (429, 503), (500, 503), (302, 503)]
)
def test_emby_auth_maps_upstream_failures_without_following_redirects(
    client, emby_source, upstream_status, expected
):
    emby_source["status"] = upstream_status
    emby_source["headers"] = {"Location": "/redirect-target"}
    response = client.post(
        "/v1/auth/emby", json={**EMBY_USER, "installation_id": str(uuid4())}, headers=EMBY_KEY
    )
    assert response.status_code == expected
    if expected == 401:
        assert response.headers["WWW-Authenticate"] == "Bearer"
    attempts = 1
    assert emby_source["requests"] == [("/api/v1/me", EMBY_KEY["Authorization"])] * attempts
    assert "test-api-key" not in response.text


def test_emby_rejects_invalid_profile_and_applies_rate_limit(client, emby_source, monkeypatch):
    monkeypatch.setattr("activity_service.auth.monotonic", lambda: 120.0)
    payload = {**EMBY_USER, "installation_id": str(uuid4())}
    rejected = client.post(
        "/v1/auth/emby", json={**payload, "user_name": "   "}, headers=EMBY_KEY
    )
    assert rejected.status_code == 422
    assert emby_source["requests"] == []

    emby_source["body"] += b" " * EMBY_PROFILE_MAX_BYTES
    assert client.post("/v1/auth/emby", json=payload, headers=EMBY_KEY).status_code == 503
    blank_profile = {**EMBY_USER, "display_name": "   "}
    emby_source["body"] = json.dumps({"ok": True, "data": blank_profile}).encode()
    assert client.post("/v1/auth/emby", json=payload, headers=EMBY_KEY).status_code == 503
    emby_source["status"] = 401
    for _ in range(28):
        assert client.post("/v1/auth/emby", json=payload, headers=EMBY_KEY).status_code == 401
    limited = client.post("/v1/auth/emby", json=payload, headers=EMBY_KEY)
    assert limited.status_code == 429
    assert limited.headers["Retry-After"] == "60"
    assert len(emby_source["requests"]) == 30


def test_database_persists_across_restarts(database_path):
    with TestClient(create_app(database_path), client=("127.0.0.1", 50000)) as client:
        register(client, "alice")
        auth = login(client, "alice")
        assert report(client, auth, 1800).status_code == 204

    with TestClient(create_app(database_path), client=("127.0.0.1", 50000)) as client:
        assert client.get("/healthz").json() == {"status": "ok"}
        assert "/v1/daily-reports/{date}/{activity}" in client.get("/openapi.json").json()["paths"]
        assert stats(client, auth).json()["totals_seconds"]["music"] == 1800


def test_workout_reporting_is_idempotent_across_installations(client, database_path):
    register(client, "alice")
    register(client, "bob")
    first = {**login(client, "alice"), "Idempotency-Key": "healthkit-run"}
    second = {**login(client, "alice"), "Idempotency-Key": "healthkit-run"}
    bob = {**login(client, "bob"), "Idempotency-Key": "healthkit-run"}
    run = {"date": DAY, "duration_seconds": 1800, "activity_type": 37, "calories_kcal": 243.5}

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(
            pool.map(
                lambda headers: client.post("/v1/workouts", json=run, headers=headers),
                (first, second),
            )
        )
    assert [response.status_code for response in responses] == [204, 204]
    assert client.post(
        "/v1/workouts", json={**run, "calories_kcal": 245}, headers=second
    ).status_code == 409
    assert client.post("/v1/workouts", json=run, headers=bob).status_code == 204

    strength = {"date": DAY, "duration_seconds": 300, "activity_type": 50, "calories_kcal": 0}
    unkeyed = {"Cookie": first["Cookie"]}
    for _ in range(2):
        assert client.post("/v1/workouts", json=strength, headers=unkeyed).status_code == 204
    assert report(client, first, 1500, activity="exercise").status_code == 204
    assert stats(client, first).json()["totals_seconds"]["exercise"] == 2400
    assert report(client, second, 2600, 2, activity="exercise").status_code == 204
    assert stats(client, first).json()["totals_seconds"]["exercise"] == 2600
    assert stats(client, bob).json()["totals_seconds"]["exercise"] == 1800

    with closing(sqlite3.connect(database_path)) as database:
        saved = database.execute(
            """
            SELECT day, duration_seconds, activity_type, calories_kcal
            FROM workout_reports JOIN users ON users.id = workout_reports.user_id
            WHERE users.username = 'alice' ORDER BY workout_reports.id
            """
        ).fetchall()
        assert saved == [(DAY, 1800, 37, 243.5), (DAY, 300, 50, 0.0), (DAY, 300, 50, 0.0)]


def test_workout_report_validates_its_four_fields(client):
    register(client, "alice")
    auth = login(client, "alice")
    payload = {"date": DAY, "duration_seconds": 1800, "activity_type": 84, "calories_kcal": 240}
    assert client.post("/v1/workouts", json=payload, headers={"Cookie": ""}).status_code == 401
    for overrides in [
        {"date": "2025-02-29"},
        {"date": "9999-12-31"},
        {"duration_seconds": 0},
        {"duration_seconds": 3.5},
        {"activity_type": 81},
        {"activity_type": 2998},
        {"activity_type": "37"},
        {"activity_type": True},
        {"calories_kcal": -1},
        {"calories_kcal": "240"},
        {"calories_kcal": None},
    ]:
        assert client.post(
            "/v1/workouts", json={**payload, **overrides}, headers=auth
        ).status_code == 422
    assert stats(client, auth).json()["totals_seconds"]["exercise"] == 0
    assert client.post("/v1/workouts", json=payload, headers=auth).status_code == 204
    assert client.post(
        "/v1/workouts", json={**payload, "activity_type": 3000}, headers=auth
    ).status_code == 204


def test_registration_is_rate_limited_by_ip(client, monkeypatch):
    monkeypatch.setattr("activity_service.auth.monotonic", lambda: 120.0)
    for number in range(10):
        register(client, f"alice{number}")
    response = client.post("/v1/auth/register", json={"username": "alice10", "password": PASSWORD})
    assert response.status_code == 429
    assert 1 <= int(response.headers["Retry-After"]) <= 60


def test_cookie_sessions_and_cross_origin_write_protection(database_path):
    with TestClient(create_app(database_path), base_url="https://testserver") as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/v1/home/tv-shows").status_code == 200
        register(client, "alice")
        login_request = {
            "username": "alice",
            "password": PASSWORD,
            "installation_id": str(uuid4()),
        }
        assert client.post(
            "/v1/auth/login", json=login_request, headers={"Origin": "https://malicious.example"}
        ).status_code == 403
        response = client.post(
            "/v1/auth/login", json=login_request, headers={"Origin": "https://testserver"}
        )
        assert response.status_code == 200
        assert response.json() == {"timezone": "Asia/Shanghai"}
        cookie = response.headers["Set-Cookie"].lower()
        for attribute in ("httponly", "secure", "samesite=lax", "path=/v1", "max-age=2592000"):
            assert attribute in cookie
        token = response.cookies[SESSION_COOKIE_NAME]
        assert client.get("/v1/home/tv-shows").status_code == 200
        assert client.get(
            "/v1/home/tv-shows", headers={"Cookie": "", "Authorization": f"Bearer {token}"}
        ).status_code == 401
        assert client.get("/v1/personal-stats").status_code == 403

        workout = {"date": DAY, "duration_seconds": 60, "activity_type": 37, "calories_kcal": 1}
        for headers in [
            {"Origin": "https://malicious.example"},
            {"Sec-Fetch-Site": "same-site"},
            {"Referer": "https://malicious.example/"},
        ]:
            assert client.post("/v1/workouts", json=workout, headers=headers).status_code == 403
        assert client.post(
            "/v1/workouts", json=workout, headers={"Origin": "https://testserver"}
        ).status_code == 204
        assert stats(client, cookie_headers(response)).json()["totals_seconds"]["exercise"] == 60

        logout = client.post("/v1/auth/logout")
        assert logout.status_code == 204 and "Max-Age=0" in logout.headers["Set-Cookie"]
        assert client.get("/v1/home/tv-shows", headers=cookie_headers(response)).status_code == 401


def test_trusted_proxy_cookie_origin_and_rate_limit(database_path, monkeypatch):
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    monkeypatch.setattr("activity_service.auth.monotonic", lambda: 100)
    server = create_app(database_path)
    app = ProxyHeadersMiddleware(server, trusted_hosts="172.18.0.1")
    proxy = {
        "X-Forwarded-Proto": "https",
        "X-Forwarded-For": "192.0.2.1",
        "Origin": "https://testserver",
    }
    with TestClient(app, client=("172.18.0.1", 80)) as client:
        for _ in range(10):
            assert client.post(
                "/v1/auth/register",
                headers=proxy,
                json={"username": "test", "password": PASSWORD},
            ).status_code in (201, 409)
        data = {"username": "other", "password": PASSWORD}
        assert (
            client.post("/v1/auth/register", headers=proxy, json=data).status_code
            == 429
        )
        headers = {**proxy, "X-Forwarded-For": "192.0.2.2"}
        assert (
            client.post("/v1/auth/register", headers=headers, json=data).status_code
            == 201
        )
        result = client.post(
            "/v1/auth/login",
            headers=headers,
            json={**data, "installation_id": str(uuid4())},
        )
        assert "secure" in result.headers["set-cookie"].lower()
        headers["Origin"] = "http://testserver"
        assert (
            client.post("/v1/auth/register", headers=headers, json=data).status_code
            == 403
        )
    with TestClient(app, client=("192.0.2.3", 80)) as client:
        assert (
            client.post("/v1/auth/register", headers=proxy, json=data).status_code
            == 403
        )


def test_concurrent_hash_and_verify_share_a_memory_limit(client, monkeypatch):
    from threading import Lock

    from activity_service import auth

    register(client, "alice")
    running = peak = 0
    lock = Lock()

    def track(fn):
        def wrapped(*args):
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
            try:
                time.sleep(0.015)
                return fn(*args)
            finally:
                with lock:
                    running -= 1

        return wrapped

    for method in ("hash", "verify"):
        monkeypatch.setattr(
            auth.PasswordHasher, method, track(getattr(auth.PasswordHasher, method))
        )

    def submit(i):
        if i % 2:
            return register(client, f"user{i}")
        return login(client, "alice")

    with ThreadPoolExecutor(10) as workers:
        list(workers.map(submit, range(10)))
    assert 1 < peak <= 3
    assert peak * auth.password_hasher.memory_cost <= 192 * 1024
    monkeypatch.setenv("ACTIVITY_ALLOW_REGISTRATION", "0")
    assert (
        client.post(
            "/v1/auth/register", json={"username": "other", "password": PASSWORD}
        ).status_code
        == 403
    )


def test_keyed_workout_withdrawal_and_optional_emby_requirement(
    client, emby_source, monkeypatch
):
    monkeypatch.setenv("ACTIVITY_REQUIRE_WORKOUT_KEY", "1")
    payload = {
        "date": DAY,
        "duration_seconds": 30,
        "activity_type": 37,
        "calories_kcal": 1,
    }
    emby = cookie_headers(
        client.post(
            "/v1/auth/emby",
            json={**EMBY_USER, "installation_id": str(uuid4())},
            headers=EMBY_KEY,
        )
    )
    assert client.post("/v1/workouts", headers=emby, json=payload).status_code == 422
    assert client.delete("/v1/workouts", headers=emby).status_code == 422
    register(client, "other")
    other = login(client, "other")
    key = {"Idempotency-Key": str(uuid4())}
    for user in (emby, other):
        assert (
            client.post(
                "/v1/workouts", headers={**user, **key}, json=payload
            ).status_code
            == 204
        )
    for _ in range(2):
        assert client.delete("/v1/workouts", headers={**emby, **key}).status_code == 204
    assert stats(client, emby).json()["totals_seconds"]["exercise"] == 0
    assert stats(client, other).json()["totals_seconds"]["exercise"] == 30
