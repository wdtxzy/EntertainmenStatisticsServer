"""Exercise schedule collection and the read-only API using recorded shapes only."""

from contextlib import closing
from datetime import datetime, timedelta
from threading import Event
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from activity_service import (
    home_feed,
    home_tv,
    http_client,
    tv_schedule,
    tv_sources,
)
from activity_service.db import connect
from activity_service.main import create_app
from activity_service.periods import SHANGHAI

NOW = datetime(2026, 12, 21, 12, tzinfo=SHANGHAI)
CALENDAR = "/v1/home/tv-calendar"
FEED = "/v1/home/tv-shows"


def episode(number, hour=None, day="2026-12-21", **extra):
    return {
        "id": 500 + number,
        "number": number,
        "season": 4,
        "type": "regular",
        "airdate": day,
        "airtime": f"{hour:02d}:00" if hour is not None else "",
        "airstamp": f"{day}T{hour:02d}:00:00+08:00" if hour is not None else None,
        **extra,
    }


def series(*episodes, zone="Asia/Shanghai", status="Running", total=3):
    return {
        "id": 17,
        "name": "Original",
        "premiered": "2022-01-02",
        "status": status,
        "ended": "2026-12-21" if status == "Ended" else None,
        "network": {"country": {"code": "CN", "timezone": zone}},
        "_embedded": {
            "akas": [{"name": "本地译名"}],
            "seasons": [
                {"id": 1, "number": 1, "premiereDate": "2022-01-02"},
                {
                    "id": 99,
                    "number": 4,
                    "premiereDate": "2026-12-01",
                    "episodeOrder": total,
                },
            ],
            "episodes": list(episodes),
        },
    }


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(
        http_client, "request_json", lambda *a, **kw: pytest.fail("unexpected HTTP")
    )
    monkeypatch.setattr(home_feed, "_now", lambda: NOW)


@pytest.fixture
def app(tmp_path):
    path = tmp_path / "test.sqlite3"
    with TestClient(create_app(path)) as client:
        yield path, client


def publish(path, data, show_id="101", visible=True, **fields):
    with closing(connect(path)) as db:
        db.execute(
            "INSERT INTO home_tv_shows (douban_id,title,episodes_info,completed,episodes_count,is_released)"
            " VALUES (?, '示例 第四季', ?, ?, ?, ?)",
            (
                show_id,
                fields.get("progress", ""),
                fields.get("completed", False),
                fields.get("count"),
                fields.get("released"),
            ),
        )
        db.execute(
            "INSERT INTO home_tv_charts VALUES ('domestic', ?, 1, ?)",
            (show_id, visible),
        )
        if data is not None:
            target = tv_schedule._target({"title": "示例 第四季"}, data, None)
            schedule = tv_schedule._schedule({}, data, target)
            tv_schedule.save_schedule(db, show_id, schedule, NOW)


def first(client):
    return client.get(FEED).json()["categories"][0]["items"][0]


@pytest.mark.parametrize(
    ("zone", "day", "stamp", "expected"),
    [
        (
            "America/New_York",
            "2026-12-20",
            "2026-12-21T02:00:00Z",
            "2026-12-21T10:00:00+08:00",
        ),
        (
            "Asia/Seoul",
            "2026-12-22",
            "2026-12-22T00:30:00+09:00",
            "2026-12-21T23:30:00+08:00",
        ),
        (
            "Asia/Tokyo",
            "2026-12-21",
            "2026-12-20T15:15:00Z",
            "2026-12-20T23:15:00+08:00",
        ),
    ],
)
def test_cross_midnight(app, zone, day, stamp, expected):
    path, client = app
    airtime = datetime.fromisoformat(stamp).astimezone(ZoneInfo(zone)).strftime("%H:%M")
    publish(
        path,
        series(
            episode(1, day=day, airstamp=stamp, airtime=airtime), zone=zone, total=1
        ),
    )
    item = first(client)
    info = item["latest_episode"] or item["next_episode"]
    assert info == {
        "season": 4,
        "number": 1,
        "precision": "time",
        "source_air_date": day,
        "source_timezone": zone,
        "airs_at": expected,
        "air_date": expected[:10],
    }
    assert item["completed_on"] == (expected[:10] if item["latest_episode"] else None)


@pytest.mark.parametrize(
    ("data", "fields", "status", "count", "last", "upcoming", "precision"),
    [
        (None, {}, "unknown", None, None, None, None),
        (None, {"released": False}, "upcoming", 0, None, None, None),
        (None, {"completed": True}, "season_ended", None, None, None, None),
        (None, {"progress": "更新至 第８集"}, "airing", None, 8, None, None),
        (series(episode(1, 17)), {}, "upcoming", 0, None, 1, "time"),
        (series(episode(1, 10), episode(2)), {}, "airing", 1, 1, 2, "date"),
        (
            series(episode(1, 10), episode(2, day=None)),
            {},
            "airing",
            1,
            1,
            2,
            "unknown",
        ),
        (series(episode(1, 10), episode(3, 11)), {}, "airing", None, 3, None, None),
        (series(episode(1, 10), status="On Hiatus"), {}, "hiatus", 1, 1, None, None),
        (series(episode(1, 10), total=1), {"count": 2}, "airing", 1, 1, None, None),
        (series(episode(1, 10), total=1), {}, "season_ended", 1, 1, None, None),
        (
            series(episode(1, 10), total=1, status="Ended"),
            {},
            "ended",
            1,
            1,
            None,
            None,
        ),
    ],
)
def test_airing_evidence(app, data, fields, status, count, last, upcoming, precision):
    path, client = app
    publish(path, data, **fields)
    show = first(client)
    assert show["airing_status"] == status
    assert show["aired_episode_count"] == count
    assert (show["latest_episode"] or {}).get("number") == last
    assert (show["next_episode"] or {}).get("number") == upcoming
    assert (show["next_episode"] or {}).get("precision") == precision
    assert show["completed_on"] == (
        "2026-12-21" if data and status in {"season_ended", "ended"} else None
    )
    assert show["series_ended"] == (status == "ended" if data else None)
    assert show["completed"] == fields.get("completed", False)


def test_no_fake_precision_or_beijing_day(app):
    path, client = app
    publish(
        path,
        series(
            episode(1, day="2026-12-22", airstamp="2026-12-22T12:00:00Z"),
            zone="Asia/Tokyo",
        ),
    )
    next_episode = first(client)["next_episode"]
    assert next_episode["precision"] == "date"
    assert next_episode["air_date"] is None and next_episode["airs_at"] is None
    assert next_episode["source_air_date"] == "2026-12-22"
    assert client.get(CALENDAR).json()["unscheduled_count"] == 1


def test_calendar_today_visibility_order_and_time_transitions(app, monkeypatch):
    path, client = app
    publish(path, series(episode(1, 8), episode(2, 16), episode(3), status="Ended"))
    publish(
        path,
        series(episode(1, day=None), episode(2, 9, day="2026-12-28")),
        show_id="102",
    )
    publish(
        path, series(episode(1, 9), episode(2, day=None)), show_id="103", visible=False
    )
    with closing(connect(path)) as db:
        db.execute("INSERT INTO home_tv_charts VALUES ('western','101',2,1)")
    original = client.get(CALENDAR)
    body = original.json()
    assert body["from"] == "2026-12-21" and body["to"] == "2026-12-28"
    assert body["timezone"] == "Asia/Shanghai" and body["unscheduled_count"] == 1
    assert len(body["days"]) == 7
    assert all(not day["items"] for day in body["days"][1:])
    items = body["days"][0]["items"]
    assert [(e["number"], e["has_aired"]) for e in items] == [
        (1, True),
        (2, False),
        (3, None),
    ]
    assert items[-1]["is_season_finale"] and items[-1]["is_series_finale"]
    assert items[-1]["precision"] == "date" and items[-1]["airs_at"] is None
    assert items[1]["source"] == "tvmaze" and items[1]["updated_at"] == NOW.isoformat()
    assert not items[0]["is_season_finale"] and not items[0]["is_series_finale"]
    assert client.get(
        CALENDAR, params={"from": "2026-12-22", "to": "2026-12-23"}
    ).json()["days"] == [{"date": "2026-12-22", "items": []}]
    old_feed = client.get(FEED)
    for response in (original, old_feed):
        assert response.headers["vary"] == "Cookie, Authorization, Accept-Encoding"
        assert response.headers["cache-control"] == "public, max-age=300"
        headers = {"If-None-Match": '"other", ' + response.headers["etag"]}
        cached = client.get(response.url, headers=headers)
        assert cached.status_code == 304 and not cached.content
        assert cached.headers["ETag"] == response.headers["ETag"]
    monkeypatch.setattr(home_feed, "_now", lambda: NOW + timedelta(hours=4))
    for response in (original, old_feed):
        updated = client.get(
            response.url, headers={"If-None-Match": response.headers["ETag"]}
        )
        assert (
            updated.status_code == 200
            and updated.headers["etag"] != response.headers["etag"]
        )
    assert client.get(CALENDAR).json()["days"][0]["items"][1]["has_aired"] is True
    assert first(client)["latest_episode"]["number"] == 2
    monkeypatch.setattr(home_feed, "_now", lambda: NOW + timedelta(days=1))
    assert first(client)["completed_on"] == "2026-12-21"


@pytest.mark.parametrize(
    "query",
    [
        "from=2026-12-21&to=2026-12-21",
        "from=2026-12-23&to=2026-12-22",
        "from=2026-12-20&to=2026-12-28",
        "from=2026-12-25&to=2026-12-29",
        "from=20261222",
        "to=2026-2-5",
        "from=2026-02-31",
        "to=",
    ],
)
def test_calendar_invalid_range(app, query):
    _, client = app
    assert client.get(f"{CALENDAR}?{query}").status_code == 422


def test_public_etag_tracks_ptgen_and_completion(app):
    path, client = app
    publish(path, None)
    tag = client.get(FEED).headers["ETag"]
    with closing(connect(path)) as db:
        for change in ("ptgen_json='{}'", "completed=1"):
            db.execute("UPDATE home_tv_shows SET " + change)
            response = client.get(FEED, headers={"If-None-Match": tag})
            assert response.status_code == 200
            assert response.headers["ETag"] != tag
            tag = response.headers["ETag"]
    assert first(client)["completed"] is True
    assert first(client)["ptgen"] == {}


def test_existing_snapshot_obeys_limit_before_next_refresh(app, monkeypatch):
    path, client = app
    data = series(episode(1, 8), episode(2, day=None))
    publish(path, data, "110")
    publish(path, data, "111")
    publish(path, data, "103", visible=False, completed=True)
    with closing(connect(path)) as db:
        db.execute("UPDATE home_tv_charts SET rank=10 WHERE douban_id='110'")
        db.execute("UPDATE home_tv_charts SET rank=11 WHERE douban_id='111'")
        db.execute(
            "UPDATE home_tv_shows SET newly_completed_week='2026-12-20' WHERE douban_id='103'"
        )

    monkeypatch.setenv("ACTIVITY_HOME_TV_PER_CATEGORY", "20")
    old_feed = client.get(FEED)
    old_calendar = client.get(CALENDAR)
    assert old_feed.json()["ptgen_missing_douban_ids"] == ["110", "111"]
    assert old_calendar.json()["unscheduled_count"] == 2

    monkeypatch.delenv("ACTIVITY_HOME_TV_PER_CATEGORY")
    feed = client.get(FEED, headers={"If-None-Match": old_feed.headers["ETag"]})
    calendar = client.get(
        CALENDAR, headers={"If-None-Match": old_calendar.headers["ETag"]}
    )
    assert feed.status_code == calendar.status_code == 200
    assert feed.json()["ptgen_missing_douban_ids"] == ["110"]
    assert [e["douban_id"] for e in calendar.json()["days"][0]["items"]] == ["110"]
    assert calendar.json()["unscheduled_count"] == 1

    # Changing the cap also invalidates a cache even if the body is identical.
    monkeypatch.setenv("ACTIVITY_HOME_TV_PER_CATEGORY", "12")
    changed = client.get(
        CALENDAR, headers={"If-None-Match": old_calendar.headers["ETag"]}
    )
    assert changed.status_code == 200 and changed.content == old_calendar.content
    assert changed.headers["ETag"] != old_calendar.headers["ETag"]


@pytest.mark.parametrize("limit", [10, 20])
def test_refresh_requests_only_visible_ranks(app, monkeypatch, limit):
    path, client = app
    if limit == 10:
        monkeypatch.delenv("ACTIVITY_HOME_TV_PER_CATEGORY", raising=False)
    else:
        monkeypatch.setenv("ACTIVITY_HOME_TV_PER_CATEGORY", str(limit))
    charts = {
        name: [str(100 * group + i) for i in range(20, 0, -1)]
        for group, (_, name) in enumerate(home_tv.CATEGORIES.values(), 1)
    }
    calls = {stage: [] for stage in ("chart", "detail", "search", "episodes", "ptgen")}

    def request(url, provider, *, data=None):
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        if provider == "Douban" and "type" in query:
            name = query["type"][0]
            calls["chart"].append(name)
            assert query["limit"] == ["20"]
            return {
                "type": name,
                "items": [{"id": i, "title": i} for i in charts[name]],
            }
        show_id = parts.path.rsplit("/", 1)[-1]
        if provider == "Douban":
            calls["detail"].append(show_id)
            return {
                "id": show_id,
                "title": show_id,
                "year": "2026",
                "episodes_count": 3,
            }
        if provider == "PTGen":
            calls["ptgen"].append(data["url"].split("/")[-2])
            return {"data": "metadata"}
        assert provider == "TVMaze"
        if "q" in query:
            term = query["q"][0]
            calls["search"].append(term)
            return [{"show": {"id": int(term), "name": term}}]
        calls["episodes"].append(show_id)
        return {**series(episode(1, 8)), "id": int(show_id), "name": show_id}

    monkeypatch.setattr(tv_sources, "request_json", request)
    assert home_tv.refresh(path, "token", NOW, Event())
    groups = client.get(FEED).json()["categories"]
    for group, ids in zip(groups, charts.values(), strict=True):
        assert [(s["rank"], s["douban_id"]) for s in group["items"]] == list(
            enumerate(ids[:limit], 1)
        )
    visible = sorted(i for ids in charts.values() for i in ids[:limit])
    assert calls["chart"] == list(charts)
    for stage in ("detail", "search", "episodes", "ptgen"):
        assert sorted(calls[stage]) == visible

    # All previously fetched shows remain pending. Reuse TVMaze matches and
    # PTGen, then lower the cap without rechecking the dropped shows.
    for day, cap in enumerate((limit, 1), start=1):
        for batch in calls.values():
            batch.clear()
        monkeypatch.setenv("ACTIVITY_HOME_TV_PER_CATEGORY", str(cap))
        assert home_tv.refresh(path, "token", NOW + timedelta(days=day), Event())
        top = sorted(i for ids in charts.values() for i in ids[:cap])
        assert calls["chart"] == list(charts)
        assert sorted(calls["detail"]) == sorted(calls["episodes"]) == top
        assert not calls["search"] and not calls["ptgen"]
    with closing(connect(path)) as db:
        assert (
            db.execute("SELECT count(*) FROM home_tv_shows").fetchone()[0] == 4 * limit
        )
        assert db.execute("SELECT sum(in_chart) FROM home_tv_charts").fetchone()[0] == 4


@pytest.mark.parametrize(
    ("name", "number"),
    [
        ("剧 第四季", 4),
        ("剧 第十季", 10),
        ("剧 第十二季", 12),
        ("剧 第二十一季", 21),
        ("剧 第２季", 2),
        ("S Season 6", 6),
        ("드라마 시즌3", 3),
        ("未知", None),
    ],
)
def test_season_parsing(name, number):
    assert tv_schedule.season_number(name) == number


def test_target_season_aliases_and_ambiguity(monkeypatch):
    data = series(
        episode(1, 10),
        episode(2, type="significant_special"),
        episode(3, type="special"),
        episode(4, season=1),
    )
    entries = [{"show": {"id": 17, "name": "Original"}}]
    monkeypatch.setattr(tv_sources, "search_tvmaze", lambda term: entries)
    monkeypatch.setattr(tv_sources, "tvmaze_show", lambda i: {**data, "id": int(i)})
    item = {
        "title": "中文名 第四季",
        "aka": ["本地译名"],
        "year": "2026",
        "countries": [{"name": "中国大陆"}],
    }
    result = tv_schedule.fetch_schedule(item, None)
    assert result.season_id == 99 and result.season == 4 and result.show_id == 17
    assert [e.number for e in result.episodes] == [1]
    assert (
        tv_schedule.fetch_schedule({"original_title": "Original", "year": "2026"}, None)
        == result
    )
    assert tv_schedule.fetch_schedule({"original_title": "Original"}, None) is None
    for conflict in (
        {"year": "2022"},
        {"countries": ["美国"]},
        {"aka": ["本地译名 第三季"]},
        {"aka": []},
    ):
        assert tv_schedule.fetch_schedule({**item, **conflict}, None) is None
    entries.append({"show": {"id": 18, "name": "Original"}})
    assert tv_schedule.fetch_schedule(item, None) is None


def test_refresh_deduplicates_matching_keeps_cached_season_and_reschedules(
    app, monkeypatch
):
    path, client = app
    calls = []
    item = {
        "id": "101",
        "title": "示例 第四季",
        "original_title": "Original",
        "episodes_count": 3,
    }
    data = series(episode(1, 8), episode(2, 16))
    monkeypatch.setattr(tv_sources, "fetch_chart", lambda name: [item])
    monkeypatch.setattr(tv_sources, "fetch_detail", lambda i: item)

    def request(url, provider):
        calls.append(url)
        assert provider == "TVMaze"
        if "/search/" in url:
            return [{"show": {"id": 17, "name": "Original"}}]
        assert "/shows/17?embed[]=episodes&embed[]=seasons" in url
        return data

    monkeypatch.setattr(tv_sources, "request_json", request)
    assert home_tv.refresh(path, "", NOW, Event())
    assert len(calls) == 2
    assert first(client)["next_episode"]["airs_at"] == "2026-12-21T16:00:00+08:00"
    calls.clear()
    data["_embedded"]["episodes"][1] = episode(2, 14, day="2026-12-22")
    assert home_tv.refresh(path, "", NOW, Event(), force=True)
    assert len(calls) == 1 and "/shows/17?" in calls[0]
    days = client.get(CALENDAR).json()["days"]
    assert [len(d["items"]) for d in days[:2]] == [1, 1]
    assert days[1]["items"][0]["airs_at"] == "2026-12-22T14:00:00+08:00"
    for invalid in ([], [{}], [episode(1), episode(1)]):
        data["_embedded"]["episodes"] = invalid
        assert home_tv.refresh(path, "", NOW, Event(), force=True)
        assert client.get(CALENDAR).json()["days"] == days

    def fail(*args):
        raise tv_sources.ProviderError("TVMaze", 503)

    monkeypatch.setattr(tv_sources, "request_json", fail)
    assert home_tv.refresh(path, "", NOW, Event(), force=True)
    assert client.get(CALENDAR).json()["days"] == days
    with closing(connect(path)) as db:
        assert db.execute("SELECT count(*) FROM home_tv_episodes").fetchone()[0] == 2
        assert tuple(
            db.execute("SELECT show_id,season_id FROM home_tv_seasons").fetchone()
        ) == (17, 99)


def test_same_day_in_new_york_is_not_confirmed_ended_in_beijing(app, monkeypatch):
    path, client = app
    # At noon in Beijing it is still the previous day in New York.
    data = series(
        episode(1, day="2026-12-20"), zone="America/New_York", status="Ended", total=1
    )
    data["ended"] = "2026-12-20"
    publish(path, data)
    show = first(client)
    assert show["series_ended"] is None
    assert show["latest_episode"] is None
    assert show["completed_on"] is None
    monkeypatch.setattr(home_feed, "_now", lambda: NOW + timedelta(hours=2))
    show = first(client)
    assert show["series_ended"] is True and show["airing_status"] == "ended"
    assert show["completed_on"] is None
    assert show["latest_episode"]["source_air_date"] == "2026-12-20"


def test_partial_listing_is_not_independent_finale_evidence(app):
    path, client = app
    data = series(episode(1, 9), episode(2, 10), total=None)
    data["_embedded"]["seasons"][-1]["endDate"] = "2026-12-21"
    publish(path, data, completed=True, count=2)
    with closing(connect(path)) as db:
        db.execute("UPDATE home_tv_shows SET completion_source='tvmaze'")
    show = first(client)
    assert show["completed"] is True
    assert show["airing_status"] == "airing" and show["completed_on"] is None
    assert (
        client.get(CALENDAR).json()["days"][0]["items"][-1]["is_season_finale"] is None
    )


def test_new_schedule_can_end_without_triggering_legacy_notification(app, monkeypatch):
    path, client = app
    item = {
        "id": "101",
        "title": "示例 第四季",
        "original_title": "Original",
        "episodes_count": 2,
        "episodes_info": "更新至1集",
    }
    data = series(episode(1, 8), episode(2, 9), status="Ended", total=2)
    monkeypatch.setattr(tv_sources, "fetch_chart", lambda name: [item])
    monkeypatch.setattr(tv_sources, "fetch_detail", lambda i: item)
    monkeypatch.setattr(
        tv_sources,
        "search_tvmaze",
        lambda term: [{"show": {"id": 17, "name": "Original"}}],
    )
    monkeypatch.setattr(tv_sources, "tvmaze_show", lambda i: data)
    assert home_tv.refresh(path, "", NOW, Event())
    show = first(client)
    assert show["airing_status"] == "ended" and show["completed_on"] == "2026-12-21"
    assert not show["completed"] and not show["newly_completed"]
    with closing(connect(path)) as db:
        assert tuple(
            db.execute(
                "SELECT completion_state, completion_source, external_show_id FROM home_tv_shows"
            ).fetchone()
        ) == ("pending", "douban", None)


@pytest.mark.parametrize(
    ("day", "state"),
    [("2026-12-18", "past"), ("2026-12-20", "uncertain"), ("2026-12-23", "future")],
)
def test_unknown_source_timezone_never_implies_beijing_date(app, day, state):
    path, client = app
    publish(path, series(episode(1, day=day), zone="Unknown/Zone"))
    show = first(client)
    episode_info = show["latest_episode"] or show["next_episode"]
    assert episode_info["air_date"] is None and episode_info["source_timezone"] is None
    assert (show["latest_episode"] is not None) == (state == "past")
    assert (show["airing_status"] == "upcoming") == (state == "future")
