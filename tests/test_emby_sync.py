import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from threading import Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from activity_service import emby_sync
from activity_service.db import connect
from activity_service.main import create_app
from activity_service.models import EmbyProfile
from activity_service.periods import SHANGHAI


def test_due_date_at_beijing_schedule():
    assert emby_sync.latest_due(datetime(2026, 12, 8, 16, 59, tzinfo=UTC)) == date(
        2026, 12, 7
    )


def test_sync_due_isolates_a_database_error_to_one_account(tmp_path, monkeypatch, caplog):
    database_path = tmp_path / "activity.sqlite3"
    with closing(connect(database_path)) as database:
        database.executescript(
            """
            CREATE TABLE emby_sync_accounts (
                account_id INTEGER PRIMARY KEY,
                encrypted_key BLOB NOT NULL,
                first_day TEXT NOT NULL,
                next_day TEXT NOT NULL,
                needs_login INTEGER NOT NULL DEFAULT 0,
                next_retry_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE emby_movie_pending_days (
                account_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                PRIMARY KEY (account_id, day)
            );
            """
        )
        database.executemany(
            "INSERT INTO emby_sync_accounts(account_id, encrypted_key, first_day, next_day) VALUES (?, ?, ?, ?)",
            [(1, b"one", "2026-04-01", "2026-04-01"), (2, b"two", "2026-04-01", "2026-04-01")],
        )

    calls = []

    def fail_first(database, cipher, account, due, stop):
        calls.append(account["account_id"])
        if account["account_id"] == 1:
            raise sqlite3.IntegrityError("account-local failure")

    monkeypatch.setattr(emby_sync, "sync_account", fail_first)
    emby_sync.sync_due(database_path, object(), date(2026, 4, 1), Event())

    assert calls == [1, 2]
    assert "account 1" in caplog.text


def test_sync_account_rolls_back_before_the_next_account_and_retries(
    tmp_path, monkeypatch
):
    database_path = tmp_path / "activity.sqlite3"
    app = create_app(database_path)
    profiles = {
        "one-key": EmbyProfile(user_id="one", user_name="one", display_name="One"),
        "two-key": EmbyProfile(user_id="two", user_name="two", display_name="Two"),
    }
    monkeypatch.setattr("activity_service.auth.emby_profile", profiles.__getitem__)
    monkeypatch.setenv("ACTIVITY_EMBY_SYNC_ENABLED", "0")

    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        for key, profile in profiles.items():
            response = client.post(
                "/v1/auth/emby",
                json={**profile.model_dump(mode="json"), "installation_id": str(uuid4())},
                headers={"Authorization": f"Bearer {key}"},
            )
            assert response.status_code == 200

        cipher = app.state.emby_sync_cipher
        with closing(connect(database_path)) as database:
            account_ids = dict(
                database.execute(
                    "SELECT external_user_id, account_id FROM emby_profiles"
                ).fetchall()
            )
            first = database.execute(
                "SELECT next_day FROM emby_sync_accounts LIMIT 1"
            ).fetchone()[0]
            due = date.fromisoformat(first)
            database.execute(
                "UPDATE emby_sync_accounts SET next_day = ? WHERE account_id = ?",
                (str(due + timedelta(days=1)), account_ids["one"]),
            )
            database.execute(
                "INSERT INTO emby_movie_days(account_id, day, duration_seconds) VALUES (?, ?, ?)",
                (account_ids["one"], first, 999),
            )
            database.execute(
                "INSERT INTO emby_movie_pending_days(account_id, day) VALUES (?, ?)",
                (account_ids["one"], first),
            )
            database.execute(
                f"""
                CREATE TRIGGER fail_first_movie
                BEFORE INSERT ON emby_movie_days
                WHEN NEW.account_id = {account_ids['one']}
                BEGIN
                    SELECT RAISE(ABORT, 'account-local failure');
                END
                """
            )

        def read_days(key, path, start, end):
            assert path == "/me/stats/daily"
            return {start: 120 if key == "one-key" else 240}

        monkeypatch.setattr(emby_sync, "read_days", read_days)
        emby_sync.sync_due(database_path, cipher, due, Event())

        with closing(connect(database_path)) as database:
            rows = database.execute(
                "SELECT account_id, next_day FROM emby_sync_accounts ORDER BY account_id"
            ).fetchall()
            movie_days = database.execute(
                "SELECT account_id, duration_seconds FROM emby_movie_days ORDER BY account_id"
            ).fetchall()
            pending = database.execute(
                "SELECT account_id, day FROM emby_movie_pending_days"
            ).fetchall()
            database.execute("DROP TRIGGER fail_first_movie")

        assert [tuple(row) for row in rows] == [
            (account_ids["one"], str(due + timedelta(days=1))),
            (account_ids["two"], str(due + timedelta(days=1))),
        ]
        assert [tuple(row) for row in movie_days] == [
            (account_ids["one"], 999),
            (account_ids["two"], 240),
        ]
        assert [tuple(row) for row in pending] == [(account_ids["one"], first)]

        emby_sync.sync_due(database_path, cipher, due, Event())

        with closing(connect(database_path)) as database:
            rows = database.execute(
                "SELECT account_id, next_day FROM emby_sync_accounts ORDER BY account_id"
            ).fetchall()
            movie_days = database.execute(
                "SELECT account_id, duration_seconds FROM emby_movie_days ORDER BY account_id"
            ).fetchall()
        assert [tuple(row) for row in rows] == [
            (account_ids["one"], str(due + timedelta(days=1))),
            (account_ids["two"], str(due + timedelta(days=1))),
        ]
        assert [tuple(row) for row in movie_days] == [
            (account_ids["one"], 120),
            (account_ids["two"], 240),
        ]


@pytest.mark.parametrize(
    "message",
    ["database is locked", "database or disk is full", "database disk image is malformed"],
)
def test_global_database_errors_abort_the_sync_round(tmp_path, monkeypatch, caplog, message):
    database_path = tmp_path / "activity.sqlite3"
    with closing(connect(database_path)) as database:
        database.executescript(
            """
            CREATE TABLE emby_sync_accounts (
                account_id INTEGER PRIMARY KEY,
                encrypted_key BLOB NOT NULL,
                first_day TEXT NOT NULL,
                next_day TEXT NOT NULL,
                needs_login INTEGER NOT NULL DEFAULT 0,
                next_retry_at INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE emby_movie_pending_days (
                account_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                PRIMARY KEY (account_id, day)
            );
            """
        )
        database.executemany(
            "INSERT INTO emby_sync_accounts(account_id, encrypted_key, first_day, next_day) VALUES (?, ?, ?, ?)",
            [(1, b"one", "2026-04-01", "2026-04-01"), (2, b"two", "2026-04-01", "2026-04-01")],
        )

    calls = []

    def fail_globally(database, cipher, account, due, stop):
        calls.append(account["account_id"])
        raise sqlite3.OperationalError(message)

    monkeypatch.setattr(emby_sync, "sync_account", fail_globally)
    emby_sync.sync_due(database_path, object(), date(2026, 4, 1), Event())

    assert calls == [1]
    assert "aborted" in caplog.text
    assert emby_sync.latest_due(datetime(2026, 12, 8, 17, 0, tzinfo=UTC)) == date(
        2026, 12, 8
    )


def test_daily_request_uses_exclusive_end_and_reads_only_finalized_seconds(monkeypatch):
    class UpstreamResponse(BytesIO):
        status = 200

    class Upstream:
        def open(self, request, timeout):
            assert request.full_url == (
                f"{emby_sync.EMBY_API_ROOT}/me/stats/daily?from=2026-04-04&to=2026-04-06"
            )
            assert request.get_header("Authorization") == "Bearer example-key"
            return UpstreamResponse(b"""{"ok":true,"data":[
                {"date":"2026-04-04","watch_seconds":1200,"finalized":true},
                {"date":"2026-04-05","watch_seconds":900,"finalized":false}
            ]}""")

    monkeypatch.setattr("activity_service.http_client.build_opener", lambda _: Upstream())
    monkeypatch.setattr("activity_service.http_client.sleep", lambda _: None)
    start, end = date(2026, 4, 4), date(2026, 4, 5)
    assert emby_sync.read_days("example-key", "/me/stats/daily", start, end) == {
        start: 1200,
        end: None,
    }


def test_sync_rate_limit_keeps_checkpoint_for_the_next_run(tmp_path, monkeypatch, caplog):
    database_path = tmp_path / "activity.sqlite3"
    app = create_app(database_path)
    profile = EmbyProfile(
        user_id="rate-limited", user_name="viewer", display_name="Viewer"
    )
    monkeypatch.setattr("activity_service.auth.emby_profile", lambda key: profile)
    monkeypatch.setenv("ACTIVITY_EMBY_SYNC_ENABLED", "0")
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        payload = {**profile.model_dump(mode="json"), "installation_id": str(uuid4())}
        assert (
            client.post(
                "/v1/auth/emby",
                json=payload,
                headers={"Authorization": "Bearer rate-limit-key"},
            ).status_code
            == 200
        )
        cipher = app.state.emby_sync_cipher
        with closing(connect(database_path)) as database:
            before = database.execute(
                "SELECT next_day FROM emby_sync_accounts"
            ).fetchone()[0]

        def rate_limited(*_args):
            raise emby_sync.EmbyRateLimited("12")

        monkeypatch.setattr(emby_sync, "read_days", rate_limited)
        emby_sync.sync_due(database_path, cipher, date.fromisoformat(before), Event())

        with closing(connect(database_path)) as database:
            after = database.execute(
                "SELECT next_day FROM emby_sync_accounts"
            ).fetchone()[0]
        assert after == before
        assert "EmbyRateLimited" in caplog.text


def test_emby_sync_retries_and_replaces_legacy_movie_totals(tmp_path, monkeypatch):
    database_path = tmp_path / "activity.sqlite3"
    app = create_app(database_path)
    profile = EmbyProfile(
        user_id="movie-account", user_name="viewer", display_name="Viewer"
    )
    monkeypatch.setattr("activity_service.auth.emby_profile", lambda key: profile)
    monkeypatch.setenv("ACTIVITY_EMBY_SYNC_ENABLED", "0")
    monkeypatch.delenv("ACTIVITY_EMBY_SYNC_KEY_PATH", raising=False)
    yesterday = datetime.now(SHANGHAI).date() - timedelta(days=1)
    first_day = yesterday - timedelta(days=3)
    following = yesterday + timedelta(days=1)
    monkeypatch.setattr(emby_sync, "TRUSTED_SINCE", first_day)
    monkeypatch.setattr(emby_sync, "BATCH_DAYS", 2)
    login_payload = {**profile.model_dump(mode="json"), "installation_id": str(uuid4())}
    calls = []
    mode = "unsettled"

    def read_days(key, path, start, end):
        calls.append((key, path, start, end))
        if mode == "expired":
            raise emby_sync.EmbyNeedsLogin
        if path == "/me/rankings/daily":
            return {
                start + timedelta(days=offset): 0
                for offset in range((end - start).days + 1)
            }
        records = {first_day: 3600, yesterday: None if mode == "unsettled" else 1200}
        return {day: seconds for day, seconds in records.items() if start <= day <= end}

    monkeypatch.setattr(emby_sync, "read_days", read_days)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        app.state.emby_sync_enabled = True
        key_file = database_path.with_suffix(".emby-sync.key")
        cipher = app.state.emby_sync_cipher = emby_sync.load_cipher(database_path)
        assert key_file.stat().st_mode & 0o777 == 0o600

        def login(key):
            assert (
                client.post(
                    "/v1/auth/emby",
                    json=login_payload,
                    headers={"Authorization": f"Bearer {key}"},
                ).status_code
                == 200
            )

        login("original-key")
        daily_calls = [
            (start, end) for _, path, start, end in calls if path == "/me/stats/daily"
        ]
        assert daily_calls == [
            (first_day, first_day + timedelta(days=1)),
            (yesterday - timedelta(days=1), yesterday),
        ]
        assert client.get(f"/v1/emby/movie-days/{first_day}").json() == {
            "date": str(first_day),
            "status": "synced",
            "duration_seconds": 3600,
        }
        with closing(connect(database_path)) as database:
            encrypted = database.execute(
                "SELECT encrypted_key FROM emby_sync_accounts"
            ).fetchone()[0]
        assert b"original-key" not in encrypted
        assert (
            emby_sync.load_cipher(database_path).decrypt(encrypted) == b"original-key"
        )

        with closing(connect(database_path)) as db:
            db.execute("INSERT INTO daily_reports VALUES(1,?,'movie','legacy',1800,1)", (str(yesterday),))
        status = f"/v1/emby/movie-days/{yesterday}"
        assert client.get(status).json()["status"] == "pending"

        emby_sync.sync_due(database_path, cipher, yesterday, Event())
        assert client.get(status).json()["status"] == "pending"
        emby_sync.sync_due(database_path, cipher, following, Event())
        assert client.get(status).json()["status"] == "pending"
        assert (
            client.get(f"/v1/emby/movie-days/{following}").json()["duration_seconds"]
            == 0
        )
        mode = "settled"
        emby_sync.sync_due(database_path, cipher, following, Event())
        assert client.get(status).json() == {
            "date": str(yesterday),
            "status": "synced",
            "duration_seconds": 1200,
        }
        stats = client.get(
            f"/v1/daily-stats?start_date={yesterday}&end_date={following}"
        ).json()
        assert stats["totals_seconds"]["movie"] == 1200
        before_retry = len(calls)
        emby_sync.sync_due(database_path, cipher, following, Event())
        assert len(calls) == before_retry

        next_day = following + timedelta(days=1)
        mode = "expired"
        emby_sync.sync_due(database_path, cipher, next_day, Event())
        assert calls[-1][2:] == (next_day, next_day)
        assert (
            client.get(f"/v1/emby/movie-days/{next_day}").json()["status"]
            == "reauthorize"
        )
        login("replacement-key")
        assert (
            client.get(f"/v1/emby/movie-days/{next_day}").json()["status"] == "pending"
        )
        with closing(connect(database_path)) as database:
            row = database.execute(
                "SELECT next_day, encrypted_key FROM emby_sync_accounts"
            ).fetchone()
        assert row["next_day"] == str(next_day)
        assert cipher.decrypt(row["encrypted_key"]) == b"replacement-key"


def test_account_outage_backs_off_without_failing_readiness(tmp_path, monkeypatch):
    from activity_service.jobs import run_job

    path = tmp_path / "account.db"
    calls = []

    def unavailable(*args):
        calls.append(1)
        raise emby_sync.EmbyUnavailable()

    monkeypatch.setattr(emby_sync, "read_days", unavailable)
    with (
        TestClient(create_app(path), client=("127.0.0.1", 50000)) as client,
        closing(connect(path)) as db,
    ):
        client.app.state.enabled_jobs = ["daily_emby"]
        cipher = client.app.state.emby_sync_cipher
        db.execute("INSERT INTO users VALUES(1,'test','','UTC')")
        db.execute("INSERT INTO emby_profiles VALUES('test',1,'','',NULL)")
        emby_sync.enroll(db, cipher, 1, uuid4().hex)

        def sync():
            return emby_sync.sync_due(path, cipher, emby_sync.TRUSTED_SINCE, Event())

        for failures in (1, 2):
            db.execute("UPDATE emby_sync_accounts SET next_retry_at=0")
            assert run_job(path, "daily_emby", sync)
            assert sync()
            assert len(calls) == failures
            row = db.execute(
                "SELECT next_day, next_retry_at-unixepoch() FROM emby_sync_accounts"
            ).fetchone()
            assert row[0] == str(emby_sync.TRUSTED_SINCE)
            assert row[1] >= 900 * failures - 2
            assert client.get("/readyz").status_code == 200


def test_daily_scheduler_records_runs_and_retries_on_schedule(tmp_path, monkeypatch):
    import asyncio

    from activity_service.db import initialize

    path = tmp_path / "daily.sqlite3"
    initialize(path)
    stop = Event()
    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        stop.set()

    from types import SimpleNamespace

    monkeypatch.setattr(
        emby_sync, "asyncio", SimpleNamespace(sleep=sleep, to_thread=asyncio.to_thread)
    )
    asyncio.run(emby_sync.run_daily(path, emby_sync.load_cipher(path), stop))
    assert 0 < waits[0] <= 900
    with closing(connect(path)) as db:
        assert (
            db.execute(
                "SELECT last_success FROM job_runs WHERE job_name='daily_emby'"
            ).fetchone()[0]
            > 0
        )
