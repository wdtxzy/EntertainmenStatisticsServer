import hashlib
import io
import json
import logging
import secrets
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from itertools import chain, repeat

import pytest
from fastapi.testclient import TestClient
from legacy_reports import legacy_movie

from activity_service.auth import SESSION_COOKIE_NAME
from activity_service.db import (
    connect,
    initialize,
    is_database_unavailable,
    query_statistics,
)
from activity_service.main import create_app
from activity_service.periods import DAY, MICROSECOND, SHANGHAI
from activity_service.prd import ACTIVITIES
from activity_service.provision import main as provision_user

NOW = datetime(2026, 6, 15, 10, tzinfo=SHANGHAI)


@pytest.fixture
def database_path(tmp_path):
    return tmp_path / "prd.sqlite3"


@pytest.fixture
def clock(monkeypatch):
    clock = [NOW]
    monkeypatch.setattr("activity_service.observability.utc_now", lambda: clock[0])
    return clock


@pytest.fixture
def client(database_path, clock):
    with TestClient(create_app(database_path), client=("127.0.0.1", 50000)) as instance:
        yield instance


@pytest.fixture
def provision(client, database_path):
    def create(user_id):
        token = f"test-token-for-{user_id}"
        with closing(connect(database_path)) as connection:
            connection.execute(
                "INSERT INTO prd_users (user_id, token_hash) VALUES (?, ?)",
                (user_id, hashlib.sha256(token.encode()).digest()),
            )
        return login_prd(client, user_id, token)

    return create


def login_prd(client, user_id, token):
    response = client.post(
        "/v1/auth/prd", headers={"X-User-Id": user_id, "Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 204, response.text
    return {"Cookie": f"{SESSION_COOKIE_NAME}={response.cookies[SESSION_COOKIE_NAME]}"}


def report(client, auth, session_id, seconds, activity="reading", **extra):
    return client.post(
        "/v1/reports",
        headers=auth,
        json={
            "type": activity,
            "sessionId": session_id,
            "durationSeconds": seconds,
            "clientTimestamp": "2025-08-01T00:00:00+08:00",
            **extra,
        },
    )


def rank(client, auth, activity="reading", period="this_week"):
    return client.get(
        "/v1/leaderboards", headers=auth, params={"type": activity, "period": period}
    )


def test_prd_home_feed_renews_session_without_account_subscriptions(
    client, provision, database_path
):
    with closing(connect(database_path)) as db:
        db.execute(
            "INSERT INTO home_tv_shows (douban_id, title, episodes_info, completed) "
            "VALUES ('111', 'Test', '', 0)"
        )
        db.execute("INSERT INTO home_tv_charts VALUES ('domestic', '111', 1, 1)")
    public = client.get("/v1/home/tv-shows")
    auth = provision("viewer")
    response = client.get("/v1/home/tv-shows", headers=auth)
    assert response.status_code == 200
    assert response.json() == public.json()
    assert response.json()["categories"][0]["items"][0]["subscribed"] is False
    assert response.headers["Cache-Control"] == "no-store"
    assert SESSION_COOKIE_NAME in response.cookies
    assert client.get("/v1/home/tv-subscriptions", headers=auth).status_code == 403


def test_session_id_is_per_user_and_server_assigns_the_day(
    client, provision, clock, database_path
):
    alice = provision("alice")
    bob = provision("bob")
    clock[0] = datetime(2026, 6, 14, 23, 59, 59, tzinfo=SHANGHAI)
    assert report(client, alice, "session-1", 10).status_code == 204
    assert report(client, alice, "session-2", 20).status_code == 204
    assert report(client, bob, "session-1", 70).status_code == 204
    clock[0] = NOW
    assert report(client, alice, "session-1", 10).status_code == 204
    assert report(client, alice, "session-1", 99, activity="music").status_code == 204
    assert report(client, alice, "session-3", 45, activity="fitness").status_code == 204

    assert client.get("/v1/personal-stats", headers=alice).json() == {
        "period": "all_time",
        "durationSeconds": {"movie": 0, "reading": 30, "fitness": 45, "music": 0},
        "totalDurationSeconds": 75,
    }
    assert (
        client.get("/v1/personal-stats?period=yesterday", headers=alice).json()[
            "totalDurationSeconds"
        ]
        == 30
    )
    assert (
        client.get("/v1/personal-stats", headers=bob).json()["totalDurationSeconds"]
        == 70
    )
    with closing(connect(database_path)) as database:
        events = database.execute(
            "SELECT stat_date, duration_seconds FROM report_event WHERE user_id = 'alice' "
            "ORDER BY session_id"
        ).fetchall()
        assert [tuple(row) for row in events] == [
            ("2026-06-14", 10),
            ("2026-06-14", 20),
            ("2026-06-15", 45),
        ]
        assert (
            database.execute(
                "SELECT sum(duration_seconds) FROM user_daily_duration WHERE user_id = 'alice'"
            ).fetchone()[0]
            == 75
        )


def test_concurrent_events_and_retries_are_atomic(client, provision, database_path):
    alice = provision("alice")
    session_ids = [str(i) for i in range(12)] * 2
    with ThreadPoolExecutor(max_workers=8) as workers:
        responses = list(
            workers.map(lambda session: report(client, alice, session, 3), session_ids)
        )
    assert all(response.status_code == 204 for response in responses)
    with closing(connect(database_path)) as database:
        assert database.execute("SELECT count(*) FROM report_event").fetchone()[0] == 12
        assert (
            database.execute(
                "SELECT duration_seconds FROM user_daily_duration"
            ).fetchone()[0]
            == 36
        )


def test_all_24_leaderboards_and_period_boundaries(client, provision, clock):
    auth = provision("alice")
    rolling_start = NOW - 180 * DAY
    midnight = datetime(2026, 6, 15, tzinfo=SHANGHAI)
    events = {
        rolling_start - MICROSECOND: 512,
        rolling_start: 1,
        datetime(2026, 1, 1, tzinfo=SHANGHAI): 2,
        datetime(2026, 5, 1, tzinfo=SHANGHAI): 4,
        datetime(2026, 6, 1, tzinfo=SHANGHAI) - MICROSECOND: 8,
        datetime(2026, 6, 1, tzinfo=SHANGHAI): 16,
        midnight - MICROSECOND: 32,
        midnight: 64,
        NOW: 128,
        NOW + MICROSECOND: 256,
    }
    for moment, duration in events.items():
        clock[0] = moment
        for factor, activity in enumerate(ACTIVITIES, 1):
            if activity == "movie":
                legacy_movie(
                    client, "alice", duration * factor, f"{activity}-{duration}"
                )
                continue
            assert (
                report(
                    client, auth, f"{activity}-{duration}", duration * factor, activity
                ).status_code
                == 204
            )

    clock[0] = NOW
    expected = {
        "yesterday": 32,
        "this_week": 192,
        "this_month": 240,
        "last_month": 12,
        "last_180_days": 255,
        "year_to_date": 254,
    }
    for period, seconds in expected.items():
        for factor, activity in enumerate(ACTIVITIES, 1):
            result = rank(client, auth, activity, period)
            assert result.status_code == 200, result.text
            assert result.json() == {
                "type": activity,
                "period": period,
                "entries": [
                    {
                        "userId": "alice",
                            "displayName": None,
                        "rank": 1,
                        "position": 1,
                        "durationSeconds": factor * seconds,
                    }
                ],
                "me": {"rank": 1, "position": 1, "durationSeconds": factor * seconds},
            }
        total = rank(client, auth, "total", period)
        assert total.status_code == 200
        assert total.json()["entries"] == [
            {
                "userId": "alice",
                "displayName": None,
                "rank": 1,
                "position": 1,
                "durationSeconds": seconds * 10,
            }
        ]
        assert total.json()["me"] == {
            "rank": 1,
            "position": 1,
            "durationSeconds": seconds * 10,
        }
        personal = client.get(
            "/v1/personal-stats", headers=auth, params={"period": period}
        )
        assert personal.json()["totalDurationSeconds"] == seconds * 10


def test_top_20_ties_rank_outside_the_list_and_empty_data(client, provision):
    alpha = provision("alpha")
    beta = provision("beta")
    zero = provision("zero")
    assert rank(client, zero).json() == {
        "type": "reading",
        "period": "this_week",
        "entries": [],
        "me": {"rank": None, "position": None, "durationSeconds": 0},
    }
    assert client.get("/v1/personal-stats", headers=zero).json()[
        "durationSeconds"
    ] == dict.fromkeys(ACTIVITIES, 0)

    assert report(client, beta, "session", 100).status_code == 204
    assert report(client, alpha, "session", 100).status_code == 204
    for duration in range(1, 21):
        auth = provision(f"user-{duration:02}")
        assert report(client, auth, "session", duration).status_code == 204
        if duration == 1:
            last = auth

    result = rank(client, last).json()
    assert len(result["entries"]) == 20
    assert [(r["userId"], r["rank"], r["position"]) for r in result["entries"][:3]] == [
        ("alpha", 1, 1),
        ("beta", 1, 2),
        ("user-20", 3, 3),
    ]
    assert result["me"] == {"rank": 22, "position": 22, "durationSeconds": 1}
    assert rank(client, beta).json()["me"] == {
        "rank": 1,
        "position": 2,
        "durationSeconds": 100,
    }
    assert rank(client, zero).json()["me"] == {
        "rank": 23,
        "position": None,
        "durationSeconds": 0,
    }


def test_validation_and_authentication_priority(client, provision):
    alice = provision("alice")
    provision("bob")
    wrong_user = {"Cookie": "", "X-User-Id": "bob", "Authorization": "Bearer test-token-for-alice"}
    assert client.post("/v1/auth/prd", headers=wrong_user).status_code == 401
    assert client.get("/v1/personal-stats", headers=wrong_user).status_code == 401
    assert client.post("/v1/reports", content="{", headers={"Cookie": ""}).status_code == 401
    assert (
        client.post("/v1/reports", content="{", headers=wrong_user).status_code == 401
    )
    assert client.post("/v1/reports", content="{", headers=alice).status_code == 422
    assert client.post("/v1/reports", json={}, headers=alice).status_code == 422
    for invalid in (0, -1, 86401, "12", 3.5, True):
        assert report(client, alice, "session", invalid).status_code == 422
    assert report(client, alice, "session", 5, activity="exercise").status_code == 422
    assert report(client, alice, "", 5).status_code == 422
    for timestamp in (1234, "2026-06-01T03:00:00", "0001-01-01T00:00:00+14:00"):
        assert (
            report(client, alice, "session", 5, clientTimestamp=timestamp).status_code
            == 422
        )
    result = client.get("/v1/personal-stats", headers=alice)
    assert result.json()["totalDurationSeconds"] == 0
    assert report(client, alice, "session", 86400).status_code == 204
    assert rank(client, alice, activity="exercise").status_code == 422
    assert rank(client, alice, period="unrecognized").status_code == 422


def test_metrics_and_sanitized_observability(client, provision, caplog):
    alice = provision("alice")
    with caplog.at_level(logging.INFO, logger="uvicorn.error.activity"):
        assert report(client, alice, "session", 10).status_code == 204
        assert report(client, alice, "session", 0).status_code == 422
        assert rank(client, alice).status_code == 200
        assert client.get("/v1/personal-stats", headers=alice).status_code == 200
    events = [json.loads(record.getMessage()) for record in caplog.records]
    assert events[0]["event"] == "report_received" and events[0]["type"] == "reading"
    assert events[0]["user_id_hash"] != hashlib.sha256(b"alice").hexdigest()
    assert events[0]["user_id_hash"] == events[2]["user_id_hash"]
    assert events[1]["reason"] == "invalid_request"
    assert events[2]["returned_count"] == 1 and events[2]["period"] == "this_week"
    assert events[3]["event"] == "personal_query"
    assert "test-token-for-alice" not in caplog.text
    assert '"alice"' not in caplog.text
    metrics = client.get("/metrics").text
    assert (
        'activity_api_requests_total{event="report_received",status="204"} 1.0'
        in metrics
    )
    assert (
        'activity_api_requests_total{event="report_received",status="422"} 1.0'
        in metrics
    )
    assert (
        'activity_api_duration_seconds_bucket{event="leaderboard_query",le="0.5"}'
        in metrics
    )


def test_database_contention_is_reported_as_unavailable(
    client, provision, database_path, monkeypatch, caplog
):
    alice = provision("alice")

    def connect_quickly(path):
        connection = connect(path)
        connection.execute("PRAGMA busy_timeout = 20")
        return connection

    monkeypatch.setattr("activity_service.db.connect", connect_quickly)
    with closing(connect(database_path)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        result = report(client, alice, "blocked", 10)
    assert result.status_code == 503
    assert result.headers["Retry-After"] == "1"
    assert "SQLite timeout or contention" in caplog.text
    assert report(client, alice, "blocked", 10).status_code == 204


def test_statistics_queries_have_a_deadline(monkeypatch):
    simulated_clock = chain([0.0], repeat(6.0))
    monkeypatch.setattr("activity_service.db.monotonic", lambda: next(simulated_clock))
    with closing(sqlite3.connect(":memory:")) as database:
        with pytest.raises(sqlite3.OperationalError) as caught:
            query_statistics(
                database,
                """
                WITH RECURSIVE counts(i) AS (
                    SELECT 1 UNION ALL SELECT i + 1 FROM counts WHERE i < 10000
                ) SELECT sum(i) FROM counts
                """,
                {},
            )
        assert is_database_unavailable(caught.value)
        assert database.execute("SELECT 1").fetchone() == (1,)


def test_provisioning_cli_preserves_existing_credentials(
    client, database_path, monkeypatch, capsys
):
    monkeypatch.setenv("ACTIVITY_DB_PATH", str(database_path))
    monkeypatch.setattr("sys.argv", ["provision", "external-user", "--token-stdin"])
    monkeypatch.setattr("sys.stdin", io.StringIO("assigned-upstream-token\n"))
    provision_user()
    assert capsys.readouterr().out == ""
    auth = login_prd(client, "external-user", "assigned-upstream-token")
    assert client.get("/v1/personal-stats", headers=auth).status_code == 200
    monkeypatch.setattr("sys.stdin", io.StringIO("replacement-token\n"))
    with pytest.raises(SystemExit, match="1"):
        provision_user()
    assert client.get("/v1/personal-stats", headers=auth).status_code == 200
    assert client.post("/v1/auth/logout", headers=auth).status_code == 204
    assert client.get("/v1/personal-stats", headers=auth).status_code == 401


def test_prd_nickname_is_returned_and_can_change_without_rotating_token(
    client, database_path, monkeypatch, capsys
):
    monkeypatch.setenv("ACTIVITY_DB_PATH", str(database_path))
    monkeypatch.setattr(
        "sys.argv", ["provision", "named-user", "--token-stdin", "--display-name", "初音"]
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("assigned-token\n"))
    provision_user()
    auth = login_prd(client, "named-user", "assigned-token")
    assert report(client, auth, "named-session", 10).status_code == 204
    assert rank(client, auth).json()["entries"][0]["displayName"] == "初音"

    monkeypatch.setattr("sys.argv", ["provision", "named-user", "--display-name", "新昵称"])
    provision_user()
    assert login_prd(client, "named-user", "assigned-token")
    assert rank(client, auth).json()["entries"][0]["displayName"] == "新昵称"


def test_provision_nickname_token_check_trim_and_clear(
    client, database_path, monkeypatch, capsys
):
    monkeypatch.setenv("ACTIVITY_DB_PATH", str(database_path))
    monkeypatch.setattr(
        "sys.argv", ["provision", "boundary-user", "--token-stdin", "--display-name", "  Nick  "]
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("boundary-token\n"))
    provision_user()
    assert capsys.readouterr().out == ""

    monkeypatch.setattr(
        "sys.argv", ["provision", "boundary-user", "--token-stdin", "--display-name", "Wrong"]
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("wrong-token\n"))
    with pytest.raises(SystemExit, match="1"):
        provision_user()
    assert capsys.readouterr().out == ""
    with closing(connect(database_path)) as database:
        row = database.execute(
            "SELECT display_name, token_hash FROM prd_users WHERE user_id = 'boundary-user'"
        ).fetchone()
        assert row["display_name"] == "Nick"
        assert row["token_hash"] == hashlib.sha256(b"boundary-token").digest()

    monkeypatch.setattr(
        "sys.argv", ["provision", "boundary-user", "--clear-display-name"]
    )
    provision_user()
    assert capsys.readouterr().out == ""
    with closing(connect(database_path)) as database:
        assert database.execute(
            "SELECT display_name FROM prd_users WHERE user_id = 'boundary-user'"
        ).fetchone()[0] is None

    for invalid in ("\nname", "\x00name", " "):
        monkeypatch.setattr("sys.argv", ["provision", "new-user", "--display-name", invalid])
        with pytest.raises(SystemExit, match="2"):
            provision_user()


def test_emby_session_lazily_accesses_prd_leaderboard_and_local_session_is_rejected(
    client, database_path
):
    cookie = secrets.token_urlsafe(32)
    local_cookie = secrets.token_urlsafe(32)
    with closing(connect(database_path)) as database:
        database.execute(
            "INSERT INTO users (id, username, password_hash, timezone) VALUES (1, 'emby-user', 'hash', 'Asia/Shanghai')"
        )
        database.execute(
            "INSERT INTO emby_profiles (external_user_id, account_id, user_name, display_name) "
            "VALUES ('emby-id', 1, 'emby-user', 'Emby User')"
        )
        database.execute(
            "INSERT INTO weread_reading_days "
            "(account_id, day, duration_seconds, source_account_hash, updated_at) "
            "VALUES (1, '2026-06-14', 321, 'legacy-source', '2026-06-14T10:00:00+00:00')"
        )
        database.execute(
            "INSERT INTO sessions (user_id, installation_id, token_hash, last_used_at) VALUES (?, ?, ?, ?)",
            (1, "installation", hashlib.sha256(cookie.encode()).digest(), 2**31),
        )
        database.execute(
            "INSERT INTO users (id, username, password_hash, timezone) VALUES (2, 'local-user', 'hash', 'Asia/Shanghai')"
        )
        database.execute(
            "INSERT INTO sessions (user_id, installation_id, token_hash, last_used_at) VALUES (?, ?, ?, ?)",
            (2, "installation", hashlib.sha256(local_cookie.encode()).digest(), 2**31),
        )
    response = client.get(
        "/v1/leaderboards", headers={"Cookie": f"{SESSION_COOKIE_NAME}={cookie}"},
        params={"type": "movie", "period": "this_week"},
    )
    assert response.status_code == 200
    with closing(connect(database_path)) as database:
        row = database.execute(
            "SELECT user_id, display_name, length(token_hash) AS token_size "
            "FROM prd_users WHERE user_id = 'emby:1'"
        ).fetchone()
        assert tuple(row) == ("emby:1", "Emby User", 32)
        assert database.execute(
            "SELECT duration_seconds FROM prd_weread_reading_days "
            "WHERE user_id = 'emby:1' AND stat_date = '2026-06-14'"
        ).fetchone()[0] == 321
    response = client.get(
        "/v1/leaderboards",
        headers={"Cookie": f"{SESSION_COOKIE_NAME}={local_cookie}"},
        params={"type": "movie", "period": "this_week"},
    )
    assert response.status_code == 403


def test_reports_reject_total_activity(client, provision):
    auth = provision("report-total")
    assert report(client, auth, "total-session", 10, activity="total").status_code == 422


def test_old_prd_users_table_is_upgraded_idempotently(tmp_path):
    database_path = tmp_path / "old.sqlite3"
    with closing(sqlite3.connect(database_path)) as database:
        database.execute("CREATE TABLE prd_users (user_id TEXT PRIMARY KEY, token_hash BLOB NOT NULL UNIQUE)")
        database.execute("INSERT INTO prd_users VALUES ('legacy', X'00')")
        database.commit()
    initialize(database_path)
    initialize(database_path)
    with closing(connect(database_path)) as database:
        columns = [row["name"] for row in database.execute("PRAGMA table_info(prd_users)")]
        assert "display_name" in columns
        assert tuple(
            database.execute("SELECT user_id, display_name FROM prd_users").fetchone()
        ) == ("legacy", None)


def test_emby_movie_fitness_reading_music_and_total_leaderboards(
    client, database_path, clock, provision
):
    emby_cookie = secrets.token_urlsafe(32)
    with closing(connect(database_path)) as database:
        database.execute(
            "INSERT INTO users (id, username, password_hash, timezone) "
            "VALUES (1, 'emby-user', 'hash', 'Asia/Shanghai')"
        )
        database.execute(
            "INSERT INTO emby_profiles (external_user_id, account_id, user_name, display_name) "
            "VALUES ('emby-id', 1, 'emby-user', 'Emby User')"
        )
        database.execute(
            "INSERT INTO sessions (user_id, installation_id, token_hash, last_used_at) "
            "VALUES (?, ?, ?, ?)",
            (1, "installation", hashlib.sha256(emby_cookie.encode()).digest(), 2**31),
        )

    emby = {"Cookie": f"{SESSION_COOKIE_NAME}={emby_cookie}"}
    yesterday = "2026-06-14"
    today = "2026-06-15"

    clock[0] = datetime(2026, 6, 14, 12, tzinfo=SHANGHAI)
    assert report(client, emby, "old-fitness-manual", 333, "fitness").status_code == 204
    legacy_movie(client, "emby:1", 77, "old-movie-manual")

    clock[0] = NOW
    response = report(client, emby, "today-movie-manual", 88, "movie")
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "MOVIE_MANUAL_REPORT_DISABLED"
    schema = client.get("/openapi.json").json()["paths"]["/v1/reports"]["post"][
        "requestBody"
    ]
    assert (
        "movie"
        not in schema["content"]["application/json"]["schema"]["properties"]["type"][
            "enum"
        ]
    )
    for category in ("movie", "total"):
        assert rank(client, emby, category).json()["me"]["durationSeconds"] == 0
    assert report(client, emby, "today-fitness-manual", 444, "fitness").status_code == 204
    assert report(client, emby, "today-music-event", 800, "music").status_code == 204

    with closing(connect(database_path)) as database:
        database.executemany(
            "INSERT INTO emby_movie_days (account_id, day, duration_seconds) VALUES (?, ?, ?)",
            [(1, yesterday, 1_000), (1, today, 2_000)],
        )
        database.executemany(
            "INSERT INTO workout_reports "
            "(user_id, idempotency_key, day, duration_seconds, activity_type, calories_kcal) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, "old-workout-a", yesterday, 60_000, 1, 100),
                (1, "old-workout-b", yesterday, 30_000, 1, 100),
                (1, "today-workout-a", today, 500, 1, 100),
                (1, "today-workout-b", today, 700, 1, 100),
            ],
        )
        database.executemany(
            "INSERT INTO daily_reports "
            "(user_id, day, activity, installation_id, duration_seconds, revision) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (1, yesterday, "music", "old-installation-2", 350, 1),
                (1, yesterday, "music", "old-installation", 400, 1),
                (1, today, "music", "today-installation", 999, 1),
            ],
        )

    assert client.put(
        "/v1/prd/weread/reading-days",
        headers=emby,
        json={
            "sourceAccountHash": "test-weread-source",
            "days": [
                {"date": yesterday, "durationSeconds": 300},
                {"date": today, "durationSeconds": 600},
            ],
        },
    ).status_code == 200

    legacy = provision("legacy")
    assert report(client, legacy, "legacy-movie", 50, "movie").status_code == 422
    legacy_movie(client, "legacy", 50, "legacy-movie")

    expected = {
        "yesterday": {"movie": 1_000, "fitness": 86_400, "reading": 300, "music": 400},
        "this_week": {"movie": 2_000, "fitness": 1_200, "reading": 600, "music": 800},
        "this_month": {"movie": 3_000, "fitness": 87_600, "reading": 900, "music": 1_200},
    }
    for period, values in expected.items():
        values = {**values, "total": sum(values.values())}
        for activity, seconds in values.items():
            result = rank(client, emby, activity=activity, period=period)
            assert result.status_code == 200, result.text
            body = result.json()
            assert body["me"] == {
                "rank": 1,
                "position": 1,
                "durationSeconds": seconds,
            }
            assert body["entries"][0] == {
                "userId": "emby:1",
                "displayName": "Emby User",
                "rank": 1,
                "position": 1,
                "durationSeconds": seconds,
            }

    this_week_movie = rank(client, emby, activity="movie", period="this_week").json()
    assert [(entry["userId"], entry["durationSeconds"]) for entry in this_week_movie["entries"]] == [
        ("emby:1", 2_000),
        ("legacy", 50),
    ]
    this_week_total = rank(client, emby, activity="total", period="this_week").json()
    assert this_week_total["entries"][0]["durationSeconds"] == 4_600


def test_total_leaderboard_sums_all_four_activities(client, provision):
    first = provision("first")
    second = provision("second")
    for activity, seconds in zip(ACTIVITIES, (10, 20, 30, 40)):
        if activity == "movie":
            legacy_movie(client, "first", seconds, "first-movie")
            continue
        assert report(client, first, f"first-{activity}", seconds, activity).status_code == 204
    for activity, seconds in (("reading", 25), ("music", 35)):
        assert report(client, second, f"second-{activity}", seconds, activity).status_code == 204
    provision("movie-only")
    fitness_only = provision("fitness-only")
    legacy_movie(client, "movie-only", 100, "movie-only-session")
    assert report(client, fitness_only, "fitness-only-session", 100, "fitness").status_code == 204
    result = rank(client, first, activity="total").json()
    assert result["type"] == "total"
    assert [(entry["userId"], entry["durationSeconds"], entry["rank"]) for entry in result["entries"]] == [
        ("first", 100, 1),
        ("fitness-only", 100, 1),
        ("movie-only", 100, 1),
        ("second", 60, 4),
    ]
    assert result["me"] == {"rank": 1, "position": 1, "durationSeconds": 100}


def test_total_leaderboard_is_empty_without_four_category_data(client, provision):
    auth = provision("empty-total")
    assert rank(client, auth, activity="total").json() == {
        "type": "total",
        "period": "this_week",
        "entries": [],
        "me": {"rank": None, "position": None, "durationSeconds": 0},
    }


def test_reserved_prd_prefix_rejected_before_provisioning(database_path, monkeypatch):
    monkeypatch.setenv("ACTIVITY_DB_PATH", str(database_path))
    monkeypatch.setattr("sys.argv", ["provision", "emby:42"])
    with pytest.raises(SystemExit) as error:
        provision_user()
    assert error.value.code == 2
    assert not database_path.exists()


def test_expired_sessions_cleaned_and_reads_do_not_require_writer(
    client, provision, database_path
):
    first = provision("first")
    with closing(connect(database_path)) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            assert client.get("/v1/personal-stats", headers=first).is_success
        finally:
            db.rollback()
        db.execute("UPDATE prd_sessions SET last_used_at=0")
        db.execute("INSERT INTO users VALUES (1,'local','','UTC')")
        db.execute("INSERT INTO sessions VALUES(1,'old',randomblob(32),0)")
        assert client.get("/v1/personal-stats", headers=first).status_code == 401
        provision("second")
        assert db.execute("SELECT count(*) FROM prd_sessions").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
