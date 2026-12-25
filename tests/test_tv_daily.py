from contextlib import closing
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest

from activity_service import home_tv, http_client, tv_sources
from activity_service.db import connect, initialize
from activity_service.periods import SHANGHAI

SLOT = datetime(2026, 12, 20, 5, tzinfo=SHANGHAI)
DAY = timedelta(days=1)


@pytest.fixture
def clock(monkeypatch, tmp_path):
    class Clock(datetime):
        instant = SLOT

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(home_tv, "datetime", Clock)
    monkeypatch.delenv("ACTIVITY_TV_REFRESH_TIME", raising=False)
    monkeypatch.setattr(
        http_client, "request_json", lambda *a, **kw: pytest.fail("unexpected HTTP")
    )
    path = tmp_path / "tv.db"
    initialize(path)
    return Clock, path


def test_latest_shanghai_slot(clock, monkeypatch, caplog):
    assert home_tv.latest_daily(SLOT.astimezone(UTC)) == SLOT
    assert home_tv.latest_daily(SLOT - timedelta(seconds=1)) == SLOT - DAY
    monkeypatch.setenv("ACTIVITY_TV_REFRESH_TIME", "06:35")
    assert home_tv.latest_daily(SLOT) == SLOT - DAY + timedelta(minutes=95)
    monkeypatch.setenv("ACTIVITY_TV_REFRESH_TIME", "25:61")
    assert home_tv.latest_daily(SLOT) == SLOT
    assert "Invalid ACTIVITY_TV_REFRESH_TIME" in caplog.text


def test_restart_retry_after_and_deadline(clock, monkeypatch, caplog):
    timer, path = clock
    attempts = []

    def chart(name):
        attempts.append(timer.instant)
        raise tv_sources.ProviderError("Douban", 429, 1200 if len(attempts) == 1 else 0)

    monkeypatch.setattr(tv_sources, "fetch_chart", chart)

    def run_at(minutes):
        timer.instant = SLOT + timedelta(minutes=minutes)
        return home_tv.refresh(path, "", timer.instant, Event(), scheduled=True)

    with pytest.raises(tv_sources.ProviderError):
        run_at(0)
    assert home_tv.refresh_delay(path, SLOT) == 1200
    assert not run_at(15)
    with pytest.raises(tv_sources.ProviderError):
        run_at(20)
    assert not run_at(64)
    with pytest.raises(tv_sources.ProviderError):
        run_at(65)
    assert "exhausted 3 attempts" in caplog.text
    assert not run_at(700)
    assert len(attempts) == 3
    assert home_tv.refresh_delay(path, SLOT + DAY) == 0
    with pytest.raises(tv_sources.ProviderError):
        run_at(1440)
    with closing(connect(path)) as db:
        assert tuple(
            db.execute("SELECT attempts,refresh_day FROM home_tv_attempts").fetchone()
        ) == (1, "2026-12-21")
        assert not db.execute("SELECT * FROM home_tv_refresh").fetchone()


def test_catch_up_only_most_recent_and_keep_week(clock, monkeypatch, caplog):
    timer, path = clock
    calls = []

    def chart(name):
        calls.append(name)
        return []

    caplog.set_level("INFO", logger="uvicorn.error.activity")
    monkeypatch.setattr(tv_sources, "fetch_chart", chart)
    timer.instant = SLOT + timedelta(hours=1)
    assert home_tv.refresh(path, "", timer.instant, Event(), scheduled=True)
    with closing(connect(path)) as db:
        assert tuple(
            db.execute("SELECT refresh_day, week FROM home_tv_refresh").fetchone()
        ) == ("2026-12-20", "2026-12-13")
    assert not home_tv.refresh(
        path, "", SLOT + timedelta(hours=6), Event(), scheduled=True
    )
    assert home_tv.refresh_delay(path, timer.instant) == 23 * 3600
    timer.instant += 8 * DAY
    assert home_tv.refresh_delay(path, timer.instant) == 0
    assert "26 hours" in caplog.text
    assert home_tv.refresh(path, "", timer.instant, Event(), scheduled=True)
    assert len(calls) == 8
    assert (
        "stage=charts success_at=" in caplog.text
        and "missing_rate=0.000 rate_limited=0" in caplog.text
    )
    with closing(connect(path)) as db:
        assert (
            db.execute("SELECT refresh_day FROM home_tv_refresh").fetchone()[0]
            == "2026-12-28"
        )


def test_late_attempt_does_not_publish_after_next_slot(clock, monkeypatch):
    timer, path = clock

    def chart(name):
        timer.instant = SLOT + DAY
        return []

    monkeypatch.setattr(tv_sources, "fetch_chart", chart)
    assert not home_tv.refresh(path, "", SLOT, Event(), scheduled=True)
    assert home_tv.refresh_delay(path, SLOT + DAY) == 0
    with closing(connect(path)) as db:
        assert db.execute("SELECT count(*) FROM home_tv_refresh").fetchone()[0] == 0


def test_legacy_snapshot_migrates_once(tmp_path):
    path = tmp_path / "old.db"
    with closing(connect(path)) as db:
        db.execute(
            "CREATE TABLE home_tv_refresh (id INTEGER PRIMARY KEY, week TEXT, refreshed_at TEXT)"
        )
        db.execute(
            "INSERT INTO home_tv_refresh VALUES (1,'2026-12-13',?)", (SLOT.isoformat(),)
        )
    initialize(path)
    initialize(path)
    with closing(connect(path)) as db:
        assert tuple(
            db.execute(
                "SELECT week,refresh_day,refreshed_at FROM home_tv_refresh"
            ).fetchone()
        ) == ("2026-12-13", None, SLOT.isoformat())
        assert home_tv.next_attempt(db, SLOT) == SLOT


def test_throttle_shared_by_workers_honors_429(monkeypatch, caplog):
    now = [1.0]
    sent = []

    def send(*args, **kwargs):
        assert kwargs["retries"] == 0
        sent.append(now[0])
        if len(sent) == 2:
            raise http_client.ExternalError("http_status", status=429, retry_after="45")
        return []

    def advance(duration):
        now[0] += duration

    monkeypatch.setattr(tv_sources, "monotonic", lambda: now[0])
    monkeypatch.setattr(tv_sources, "sleep", advance)
    monkeypatch.setattr(tv_sources, "_throttle", tv_sources.TVMazeThrottle())
    monkeypatch.setattr(http_client, "request_json", send)
    caplog.set_level("INFO", logger="uvicorn.error.activity")
    with tv_sources.stage("details", 2), tv_sources.tvmaze_batch():
        assert home_tv.ordered_fetch(tv_sources.search_tvmaze, ["test", "test"]) == [
            [],
            [],
        ]
        with pytest.raises(tv_sources.ProviderError) as failure:
            tv_sources.tvmaze_show("17")
        assert failure.value.retry_after == 45
        with pytest.raises(tv_sources.ProviderError):
            tv_sources.tvmaze_show("17")
    with pytest.raises(tv_sources.ProviderError):
        tv_sources.search_tvmaze("another")
    assert sent == pytest.approx([1.0, 1.0 + 1 / 1.5])
    assert "rate_limited=1" in caplog.text
    advance(45)
    assert tv_sources.search_tvmaze("another") == []
    assert len(sent) == 3
    assert tv_sources.retry_seconds("invalid") == 0
    assert tv_sources.retry_seconds("Wed, 21 Oct 2015 07:28:00 GMT") == 0


def test_chart_retry_keeps_previous_snapshot_and_reuses_staged_charts(
    clock, monkeypatch
):
    timer, path = clock
    calls = []

    def chart(name):
        calls.append(name)
        if len(calls) == 3:
            raise tv_sources.ProviderError("Douban", 503)
        return []

    monkeypatch.setattr(tv_sources, "fetch_chart", chart)
    with closing(connect(path)) as db:
        db.execute(
            "INSERT INTO home_tv_refresh (id,week,refresh_day,refreshed_at) VALUES (1,'2026-12-13','2026-12-19',?)",
            ((SLOT - DAY).isoformat(),),
        )
    with pytest.raises(tv_sources.ProviderError):
        home_tv.refresh(path, "", SLOT, Event(), scheduled=True)
    with closing(connect(path)) as db:
        assert (
            db.execute("SELECT refresh_day FROM home_tv_refresh").fetchone()[0]
            == "2026-12-19"
        )
    timer.instant += timedelta(minutes=15)
    assert home_tv.refresh(path, "", timer.instant, Event(), scheduled=True)
    assert calls == [
        "tv_domestic",
        "tv_american",
        "tv_japanese",
        "tv_japanese",
        "tv_korean",
    ]
    with closing(connect(path)) as db:
        assert not db.execute("SELECT * FROM home_tv_attempts").fetchall()
        assert (
            db.execute("SELECT refresh_day FROM home_tv_refresh").fetchone()[0]
            == "2026-12-20"
        )
