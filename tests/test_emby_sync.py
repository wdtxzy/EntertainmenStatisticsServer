from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from threading import Event
from uuid import uuid4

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

    monkeypatch.setattr(emby_sync, "build_opener", lambda _: Upstream())
    start, end = date(2026, 4, 4), date(2026, 4, 5)
    assert emby_sync.read_days("example-key", "/me/stats/daily", start, end) == {
        start: 1200,
        end: None,
    }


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
    with TestClient(app) as client:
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

        assert (
            client.put(
                f"/v1/daily-reports/{yesterday}/movie",
                json={"duration_seconds": 1800, "revision": 1},
            ).status_code
            == 204
        )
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
