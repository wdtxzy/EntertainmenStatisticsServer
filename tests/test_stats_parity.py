from contextlib import closing
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from activity_service.auth import Session, get_identity
from activity_service.db import connect
from activity_service.main import create_app
from activity_service.periods import SHANGHAI


@pytest.fixture
def stats_client(tmp_path, monkeypatch):
    path = tmp_path / "stats.sqlite3"
    app = create_app(path)
    app.dependency_overrides[get_identity] = lambda: Session(
        1, "installation", "Asia/Shanghai", b"", True
    )
    clock = [datetime(2026, 5, 31, 12, tzinfo=SHANGHAI)]
    monkeypatch.setattr("activity_service.observability.utc_now", lambda: clock[0])
    with TestClient(app) as client, closing(connect(path)) as db:
        db.execute("INSERT INTO users VALUES (1, 'one', '', 'Asia/Shanghai')")
        db.execute("INSERT INTO emby_profiles VALUES ('one', 1, 'one', 'One', NULL)")
        db.execute("INSERT INTO prd_users VALUES ('emby:1', X'01', 'One')")
        yield client, db, clock


def post_event(client, activity, seconds, event_id):
    response = client.post("/v1/reports", json={
        "type": activity, "durationSeconds": seconds, "sessionId": event_id,
        "clientTimestamp": "2026-05-01T00:00:00Z",
    })
    assert response.status_code == 204, response.text


def overview(client, start, end):
    response = client.get("/v1/daily-stats", params={"start_date": start, "end_date": end})
    assert response.status_code == 200, response.text
    return response.json()


def test_cross_month_source_parity(stats_client):
    client, db, clock = stats_client
    may, june = "2026-05-31", "2026-06-01"
    db.executemany(
        "INSERT INTO daily_reports VALUES (1, ?, ?, ?, ?, 1)",
        [(may, "movie", "a", 9000), (may, "reading", "a", 1000),
         (may, "music", "a", 700), (june, "reading", "a", 22),
         (june, "music", "a", 400), (june, "music", "b", 330),
         (june, "exercise", "a", 80)],
    )
    db.execute("INSERT INTO emby_movie_days VALUES (1, ?, 25)", (may,))
    db.execute("INSERT INTO weread_reading_days VALUES (1, ?, 10, 'src', '')", (may,))
    db.execute("INSERT INTO prd_weread_reading_days VALUES ('emby:1', ?, 11, 'src', '')", (may,))
    db.executemany(
        "INSERT INTO workout_reports (user_id, day, duration_seconds, activity_type, calories_kcal)"
        " VALUES (1, ?, ?, 1, 1)",
        [(may, 40), (may, 30), (june, 60)],
    )
    for activity in ("movie", "reading", "fitness", "music"):
        post_event(client, activity, 123, activity)
    clock[0] = datetime(2026, 6, 1, 12, tzinfo=SHANGHAI)
    post_event(client, "reading", 17, "june-reading")
    post_event(client, "movie", 31, "june-movie")

    assert overview(client, may, june) == {
        "timezone": "Asia/Shanghai",
        "days": [
            {"date": may, "durations_seconds": {"movie": 25, "reading": 10, "exercise": 70, "music": 123}},
            {"date": june, "durations_seconds": {"movie": 0, "reading": 22, "exercise": 80, "music": 400}},
        ],
        "totals_seconds": {"movie": 25, "reading": 32, "exercise": 150, "music": 523},
    }
    expected = {
        "last_month": {"movie": 25, "reading": 11, "fitness": 70, "music": 123},
        "this_month": {"movie": 31, "reading": 17, "fitness": 60, "music": 400},
        "year_to_date": {"movie": 56, "reading": 28, "fitness": 130, "music": 523},
    }
    for period, durations in expected.items():
        total = sum(durations.values())
        assert client.get("/v1/personal-stats", params={"period": period}).json() == {
            "period": period, "durationSeconds": durations, "totalDurationSeconds": total,
        }
        for activity, seconds in {**durations, "total": total}.items():
            me = {"rank": 1, "position": 1, "durationSeconds": seconds}
            assert client.get("/v1/leaderboards", params={"type": activity, "period": period}).json() == {
                "type": activity, "period": period, "me": me,
                "entries": [{"userId": "emby:1", "displayName": "One", **me}],
            }


def test_same_day_workout_limit(stats_client):
    client, db, _ = stats_client
    day = "2026-05-31"
    db.executemany(
        "INSERT INTO workout_reports (user_id, day, duration_seconds, activity_type, calories_kcal)"
        " VALUES (1, ?, ?, 1, 1)",
        [(day, 70_000), (day, 20_000)],
    )
    assert overview(client, day, day)["totals_seconds"]["exercise"] == 90_000
    assert client.get("/v1/personal-stats").json()["durationSeconds"]["fitness"] == 86_400
