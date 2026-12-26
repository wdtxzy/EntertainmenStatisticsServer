from contextlib import closing
from datetime import date, datetime, timedelta
from itertools import count

import pytest
from fastapi.testclient import TestClient
from legacy_reports import legacy_movie

from activity_service.auth import Session, get_identity
from activity_service.db import connect
from activity_service.main import create_app
from activity_service.periods import SHANGHAI
from activity_service.stats import daily_durations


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
    if activity == "movie":
        legacy_movie(client, "emby:1", seconds, event_id)
        return
    response = client.post(
        "/v1/reports",
        json={
            "type": activity,
            "durationSeconds": seconds,
            "sessionId": event_id,
            "clientTimestamp": "2026-05-01T00:00:00Z",
        },
    )
    assert response.status_code == 204, response.text


def overview(client, start, end):
    response = client.get(
        "/v1/daily-stats", params={"start_date": start, "end_date": end}
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_cross_month_source_parity(stats_client):
    client, db, clock = stats_client
    may, june = "2026-05-31", "2026-06-01"
    db.executemany(
        "INSERT INTO daily_reports VALUES (1, ?, ?, ?, ?, 1)",
        [
            (may, "movie", "a", 9000),
            (may, "reading", "a", 1000),
            (may, "music", "a", 700),
            (june, "reading", "a", 22),
            (june, "music", "a", 400),
            (june, "music", "b", 330),
            (june, "exercise", "a", 80),
        ],
    )
    db.execute("INSERT INTO emby_movie_days VALUES (1, ?, 25)", (may,))
    db.execute("INSERT INTO weread_reading_days VALUES (1, ?, 10, 'src', '')", (may,))
    db.execute(
        "INSERT INTO prd_weread_reading_days VALUES ('emby:1', ?, 11, 'src', '')",
        (may,),
    )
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
            {
                "date": may,
                "durations_seconds": {
                    "movie": 25,
                    "reading": 10,
                    "exercise": 70,
                    "music": 123,
                },
            },
            {
                "date": june,
                "durations_seconds": {
                    "movie": 0,
                    "reading": 22,
                    "exercise": 80,
                    "music": 400,
                },
            },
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
            "period": period,
            "durationSeconds": durations,
            "totalDurationSeconds": total,
        }
        for activity, seconds in {**durations, "total": total}.items():
            me = {"rank": 1, "position": 1, "durationSeconds": seconds}
            assert client.get(
                "/v1/leaderboards", params={"type": activity, "period": period}
            ).json() == {
                "type": activity,
                "period": period,
                "me": me,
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
    assert overview(client, day, day)["totals_seconds"]["exercise"] == 86_400
    assert (
        client.get("/v1/personal-stats").json()["durationSeconds"]["fitness"] == 86_400
    )
    assert (
        db.execute("SELECT sum(duration_seconds) FROM workout_reports").fetchone()[0]
        == 90_000
    )


@pytest.mark.parametrize("synced", [0, 42])
def test_musicops_day_wins_across_all_statistics(stats_client, synced):
    client, db, clock = stats_client
    day = clock[0].date().isoformat()
    db.execute("INSERT INTO daily_reports VALUES (1, ?, 'music', 'a', 1800, 1)", (day,))
    for activity in ("music", "movie", "reading", "fitness"):
        post_event(client, activity, 90, activity)
    db.execute(
        "INSERT INTO musicops_listening_days VALUES (1, ?, ?, 0, 0, '', 0)",
        (day, synced),
    )
    assert overview(client, day, day)["totals_seconds"]["music"] == synced
    assert client.get("/v1/personal-stats").json()["totalDurationSeconds"] == synced + 270
    music = client.get("/v1/leaderboards?period=this_month&type=music").json()
    assert [entry["durationSeconds"] for entry in music["entries"]] == ([synced] if synced else [])
    assert client.get("/v1/leaderboards?period=this_month&type=total").json()["me"]["durationSeconds"] == synced + 270

    # The opening partial day suppresses both the snapshot and manual music.
    clock[0] += timedelta(days=180)
    assert client.get("/v1/personal-stats?period=last_180_days").json()["durationSeconds"]["music"] == 0


def test_report_rollups_and_partial_days_cap_each_category_separately(stats_client):
    client, db, clock = stats_client
    for activity in ("music", "movie", "fitness", "reading"):
        post_event(client, activity, 60_000, activity + "-1")
        post_event(client, activity, 40_000, activity + "-2")
        post_event(client, activity, 40_000, activity + "-2")
    assert [
        r[0] for r in db.execute("SELECT duration_seconds FROM user_daily_duration")
    ] == [86_400] * 4
    assert (
        db.execute("SELECT sum(duration_seconds) FROM report_event").fetchone()[0]
        == 400_000
    )
    assert client.get("/v1/personal-stats").json()["totalDurationSeconds"] == 4 * 86_400
    assert (
        client.get("/v1/leaderboards?period=this_month&type=total").json()["me"][
            "durationSeconds"
        ]
        == 4 * 86_400
    )

    # Simulate an existing oversized rollup and a 25-hour manual calendar day.
    db.execute("UPDATE user_daily_duration SET duration_seconds = 100000")
    db.execute(
        "INSERT INTO daily_reports VALUES (1, '2026-05-31', 'reading', 'a', 90000, 1)"
    )
    clock[0] += timedelta(days=1)
    post_event(client, "music", 400, "june")
    assert overview(client, "2026-05-31", "2026-06-01")["totals_seconds"] == {
        "movie": 0,
        "exercise": 0,
        "reading": 86_400,
        "music": 86_800,
    }
    assert (
        client.get("/v1/personal-stats").json()["totalDurationSeconds"]
        == 4 * 86_400 + 400
    )
    assert (
        db.execute(
            "SELECT min(duration_seconds) FROM user_daily_duration WHERE stat_date = '2026-05-31'"
        ).fetchone()[0]
        == 100_000
    )
    rows = daily_durations(db, "emby:1", date(2026, 5, 31), date(2026, 6, 1))
    assert {(r["day"], r["activity"]): r["duration_seconds"] for r in rows} == {
        **{("2026-05-31", k): 86_400 for k in ("movie", "fitness", "music", "reading")},
        ("2026-06-01", "music"): 400,
    }


def test_event_only_music_and_zero_synced_days(stats_client):
    client, db, clock = stats_client
    day = "2026-05-31"
    db.executemany(
        "INSERT INTO daily_reports VALUES (1, ?, ?, 'a', 800, 1)",
        [(day, "music"), (day, "reading")],
    )
    db.execute("INSERT INTO weread_reading_days VALUES (1, ?, 0, 'src', '')", (day,))
    db.execute(
        "INSERT INTO prd_weread_reading_days VALUES ('emby:1', ?, 0, 'src', '')", (day,)
    )
    post_event(client, "reading", 900, "manual")
    post_event(client, "music", 20, "music")
    db.execute("DELETE FROM user_daily_duration WHERE activity = 'music'")
    assert overview(client, day, day)["totals_seconds"] == dict.fromkeys(
        ("movie", "exercise", "reading", "music"), 0
    )
    assert client.get("/v1/personal-stats").json()["totalDurationSeconds"] == 20
    clock[0] -= timedelta(minutes=1)
    assert client.get("/v1/personal-stats").json()["totalDurationSeconds"] == 0
    clock[0] += timedelta(days=1)
    assert (
        client.get("/v1/personal-stats?period=yesterday").json()["totalDurationSeconds"]
        == 0
    )


def test_rolling_first_day_counts_only_eligible_events(stats_client):
    client, db, clock = stats_client
    day = clock[0].date().isoformat()
    db.execute("INSERT INTO emby_movie_days VALUES (1, ?, 400)", (day,))
    db.execute("INSERT INTO daily_reports VALUES (1, ?, 'music', 'a', 800, 1)", (day,))
    post_event(client, "movie", 90, "manual")
    post_event(client, "reading", 70, "at-boundary")
    clock[0] += timedelta(days=180)
    assert client.get("/v1/personal-stats?period=last_180_days").json() == {
        "period": "last_180_days",
        "durationSeconds": {"movie": 0, "fitness": 0, "reading": 70, "music": 0},
        "totalDurationSeconds": 70,
    }


@pytest.mark.parametrize(
    ("path", "query_type"),
    [
        ("/v1/daily-stats?start_date=2026-05-31&end_date=2026-05-31", "daily_stats"),
        ("/v1/personal-stats", "personal_query"),
        ("/v1/leaderboards?period=this_month&type=total", "leaderboard_query"),
    ],
)
def test_statistics_timeout_response(
    stats_client, monkeypatch, caplog, path, query_type
):
    client, db, _ = stats_client
    db.executemany(
        "INSERT INTO workout_reports (user_id, day, duration_seconds, activity_type, calories_kcal)"
        " VALUES (1, '2026-05-31', ?, 1, 1)",
        [(1,)] * 1000,
    )
    # Let the real SQLite progress handler expire on its first VM callback.
    ticks = count(0, 6)
    with monkeypatch.context() as patch:
        patch.setattr("activity_service.db.monotonic", lambda: next(ticks))
        response = client.get(path)
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    assert [r.getMessage() for r in caplog.records if r.levelname == "WARNING"] == [
        f"stats_query_timeout query_type={query_type}",
    ]
    assert client.get(path).status_code == 200


def test_music_cutoff_at_shanghai_midnight(stats_client,monkeypatch):
    client,db,clock=stats_client
    cutoff="ACTIVITY_MUSIC_MANUAL_CUTOFF_DATE"
    monkeypatch.setenv(cutoff,"2026-06-01")
    may="2026-05-31"
    june="2026-06-01"
    path=f"/v1/daily-reports/{may}/music"
    payload={"duration_seconds":70,"revision":1}
    assert client.put(path,json=payload).status_code==204
    post_event(client,"music",91,"prior")
    clock[0]=datetime(2026,6,1,tzinfo=SHANGHAI)
    report={"type":"music","sessionId":"prior","durationSeconds":70,"clientTimestamp":"2026-05-01T00:00:00Z"}
    for response in (client.post("/v1/reports",json=report),client.put(path,json={**payload,"revision":2})):
        assert response.status_code==422 and response.json()["detail"]["code"]=="MUSIC_MANUAL_REPORT_DISABLED"
    assert db.execute("SELECT revision FROM daily_reports").fetchone()[0]==1
    assert db.execute("SELECT count(*) FROM report_event").fetchone()[0]==1
    clock[0]+=timedelta(hours=1)
    monkeypatch.delenv(cutoff)
    post_event(client,"music",101,"imported")
    db.execute("INSERT INTO daily_reports VALUES (1,?,'music','b',60,1)",(june,))
    monkeypatch.setenv(cutoff,june)
    post_event(client,"reading",19,"read")
    assert overview(client,may,june)["totals_seconds"]["music"]==91
    assert client.get("/v1/personal-stats?period=this_month").json()["durationSeconds"]["music"]==0
    assert not client.get("/v1/leaderboards?period=this_month&type=music").json()["entries"]
    assert client.get("/v1/leaderboards?period=this_month&type=total").json()["me"]["durationSeconds"]==19
    db.execute("INSERT INTO musicops_listening_days VALUES (1, ?, 0, 0, 1, '', 0)",(may,))
    assert overview(client,may,june)["totals_seconds"]["music"]==0
    db.execute("DELETE FROM report_event WHERE stat_date=?",(june,))
    db.execute("DELETE FROM user_daily_duration WHERE stat_date=?",(june,))
    assert overview(client,may,june)["totals_seconds"]["music"]==0
