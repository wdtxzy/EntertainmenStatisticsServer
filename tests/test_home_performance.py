"""Home payload, representation negotiation and cache isolation regressions."""

import json
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from fastapi import Response
from fastapi.testclient import TestClient

from activity_service import home_feed
from activity_service.db import connect
from activity_service.main import create_app
from activity_service.periods import SHANGHAI

FEED = "/v1/home/tv-shows"
SUMMARY = f"{FEED}/summary"
DETAIL = f"{FEED}/123"
POSTER = "https://img3.doubanio.com/view/photo/m_ratio_poster/public/p123.jpg"
NOW = datetime(2026, 12, 21, 10, tzinfo=SHANGHAI)
METADATA = {
    "year": "2026",
    "cast": [{"name": f"演员{i}", "url": "unused"} for i in range(10)],
    "introduction": "详情" * 800,
    "format": "unused",
    "subscribed": False,
}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(home_feed, "_now", lambda: NOW)
    path = tmp_path / "home.sqlite3"
    with TestClient(create_app(path)) as client, closing(connect(path)) as db:
        db.execute(
            "INSERT INTO home_tv_shows(douban_id,title,episodes_info,completed,poster_url,ptgen_json) "
            "VALUES ('123','测试','更新至5集',0,?,?)",
            (POSTER, json.dumps(METADATA)),
        )
        db.execute("INSERT INTO home_tv_charts VALUES ('domestic','123',2,1)")
        db.execute("INSERT INTO home_tv_charts VALUES ('western','123',1,1)")
        yield client, db


def test_summary_and_visible_detail(home):
    client, db = home
    full = client.get(FEED).json()
    item = full["categories"][0]["items"][0]
    assert item["ptgen"] == METADATA
    assert "poster_small_url" not in item
    assert full["ptgen_missing_douban_ids"] == []
    summary = client.get(SUMMARY).json()
    assert summary.keys() == {"refreshed_at", "categories"}
    assert summary["refreshed_at"] == full["refreshed_at"]
    assert len(summary["categories"]) == 4
    assert summary["categories"][0]["items"] == [
        {
            **item,
            "poster_small_url": POSTER.replace("/m_ratio_poster/", "/s_ratio_poster/"),
            "ptgen": {"year": 2026, "cast": [f"演员{i}" for i in range(8)]},
        }
    ]
    assert summary["categories"][1]["items"][0]["rank"] == 1
    assert client.get(DETAIL).json() == item  # first category in public order
    assert client.get(f"{FEED}/999").status_code == 404
    db.execute("UPDATE home_tv_charts SET in_chart=0 WHERE category='domestic'")
    assert client.get(DETAIL).json()["rank"] == 1
    db.execute("UPDATE home_tv_charts SET rank=21")
    assert client.get(DETAIL).status_code == 404
    db.execute("UPDATE home_tv_charts SET in_chart=0")
    assert client.get(DETAIL).status_code == 404


@pytest.mark.parametrize(
    ("value", "preview"),
    [
        (None, None),
        ("plain text", None),
        ("{not json", None),
        ([], None),
        (
            [{"year": 2020, "actors": [" 名字 ", None, {}, ""]}],
            {"year": 2020, "cast": ["名字"]},
        ),
        ('{"casts":"主演","description":"long"}', {"cast": ["主演"]}),
        ({"year": "invalid", "cast": [], "actors": "a" * 1000}, {"cast": ["a" * 80]}),
        ({"introduction": "details"}, None),
    ],
)
def test_preview_allowlist(home, value, preview):
    client, db = home
    db.execute(
        "UPDATE home_tv_shows SET poster_url=?,ptgen_json=?",
        (POSTER.replace("doubanio.com", "doubanio.com.example"), json.dumps(value)),
    )
    item = client.get(SUMMARY).json()["categories"][0]["items"][0]
    assert item["ptgen"] == preview and item["poster_small_url"] is None
    assert client.get(DETAIL).json()["ptgen"] == value


@pytest.mark.parametrize("path", [FEED, SUMMARY, DETAIL])
def test_public_cache_and_weak_validators_across_codings(home, path):
    client, db = home
    plain = client.get(path, headers={"Accept-Encoding": "identity"})
    assert plain.status_code == 200
    assert "content-encoding" not in plain.headers
    tag = plain.headers["etag"]
    assert tag.startswith('W/"')
    assert plain.headers["cache-control"] == "public, max-age=300"
    assert plain.headers["vary"] == "Cookie, Authorization, Accept-Encoding"
    encoded = client.get(path, headers={"Accept-Encoding": "br, gzip"})
    assert encoded.headers["content-encoding"] == "gzip"
    assert int(encoded.headers["content-length"]) < len(plain.content)
    assert encoded.content == plain.content
    assert encoded.headers["etag"] == tag
    assert "set-cookie" not in encoded.headers
    for validator in (tag, tag.removeprefix("W/"), "*"):
        cached = client.get(
            path, headers={"If-None-Match": validator, "Accept-Encoding": "gzip"}
        )
        assert cached.status_code == 304 and not cached.content
        assert "content-encoding" not in cached.headers
        for header in ("vary", "etag", "cache-control"):
            assert cached.headers[header] == plain.headers[header]
    assert (
        client.get(path, headers={"Cookie": "activity_session=bad!"}).status_code == 401
    )
    db.execute("UPDATE home_tv_shows SET ptgen_json=NULL")
    changed = client.get(path, headers={"If-None-Match": tag})
    assert changed.status_code == 200 and changed.headers["etag"] != tag


def test_no_repeat_serialization_or_stale_data(home, monkeypatch):
    client, db = home
    original = home_feed.SummaryFeed.model_dump_json
    calls = []

    def dump(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(home_feed.SummaryFeed, "model_dump_json", dump)
    first = client.get(SUMMARY)
    assert client.get(SUMMARY).content == first.content
    assert (
        client.get(
            SUMMARY, headers={"If-None-Match": first.headers["etag"]}
        ).status_code
        == 304
    )
    assert len(calls) == 1
    db.execute("UPDATE home_tv_shows SET title='改名'")
    assert client.get(SUMMARY).content != first.content
    assert len(calls) == 2


def test_intra_minute_cache_boundary(home, monkeypatch):
    client, db = home
    db.execute("UPDATE home_tv_shows SET episodes_info=''")
    db.execute(
        "INSERT INTO home_tv_seasons(douban_id,show_id,season_id,season,last_season) VALUES('123',1,1,1,1)"
    )
    stamp = NOW + timedelta(seconds=22)
    db.execute(
        "INSERT INTO home_tv_episodes(douban_id,episode_id,season,number,airs_at_utc,precision,source,updated_at) "
        "VALUES('123',1,1,1,?,'time','tvmaze',?)",
        (stamp.isoformat(), NOW.isoformat()),
    )
    before = client.get(DETAIL)
    assert before.json()["next_episode"]["number"] == 1
    monkeypatch.setattr(home_feed, "_now", lambda: stamp)
    after = client.get(DETAIL, headers={"If-None-Match": before.headers["etag"]})
    assert after.json()["latest_episode"]["number"] == 1


def test_gzip_threshold_negotiation_and_exclusions(tmp_path):
    app = create_app(tmp_path / "gzip.sqlite3")

    @app.get("/v1/test/{size}")
    def payload(size: int):
        return Response(b'"' + b"a" * (size - 2) + b'"', media_type="application/json")

    @app.get("/v1/test-image")
    def image():
        return Response(b"x" * 2048, media_type="image/jpeg")

    with TestClient(app, client=("127.0.0.1", 1234)) as client:
        for path in ("/v1/test/1023", "/v1/test-image", "/healthz", "/readyz"):
            response = client.get(path, headers={"Accept-Encoding": "gzip"})
            assert (
                response.status_code == 200
                and "content-encoding" not in response.headers
            )
        for coding in ("identity", "br, gzip;q=0.0", "gzip;q=0"):
            assert (
                "content-encoding"
                not in client.get(
                    "/v1/test/1024", headers={"Accept-Encoding": coding}
                ).headers
            )
        gz = client.get("/v1/test/1024", headers={"Accept-Encoding": "gzip"})
        assert gz.headers["content-encoding"] == "gzip" and len(gz.content) == 1024
