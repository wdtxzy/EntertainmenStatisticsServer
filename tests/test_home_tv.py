import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from activity_service import http_client, tv_sources
from activity_service.auth import SESSION_COOKIE_NAME
from activity_service.config import ConfigurationError, load_ptgen_key
from activity_service.db import connect, get_database
from activity_service.home_tv import latest_sunday, main, refresh, shows_per_category
from activity_service.main import create_app
from activity_service.periods import SHANGHAI

SUNDAY = datetime(2026, 12, 6, 9, tzinfo=SHANGHAI)
WEEK = timedelta(days=7)
TYPES = ("tv_domestic", "tv_american", "tv_japanese", "tv_korean")
FEED = "/v1/home/tv-shows"


def item(douban_id, label="", **extra):
    return {
        "id": douban_id,
        "title": f"剧集 {douban_id}",
        "episodes_info": label,
        "rating": {"value": 8.2},
        "pic": {"large": "https://img3.doubanio.com/poster.jpg"},
        **extra,
    }


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "activity.sqlite3"
    with TestClient(create_app(path)) as client:
        login_viewer(client)
        yield path, client


def login_viewer(client):
    login = {"username": "viewer", "password": "home-tv-test-password"}
    assert client.post("/v1/auth/register", json=login).status_code == 201
    assert client.post(
        "/v1/auth/login",
        json={**login, "installation_id": "e8a908eb-893a-4ac5-8e5f-6229138ea11b"},
    ).status_code == 200


@pytest.fixture
def providers(monkeypatch):
    class Providers:
        def __init__(self):
            self.charts = {name: [] for name in TYPES}
            self.details = {}
            self.chart_calls = []
            self.ptgen_calls = []
            self.chart_error = None
            self.ptgen_error = False

        def chart(self, name):
            self.chart_calls.append(name)
            if name == self.chart_error:
                raise tv_sources.ProviderError("Douban", 503)
            return self.charts[name]

        def detail(self, douban_id):
            entry = self.details.get(douban_id, {})
            if isinstance(entry, Exception):
                raise entry
            return entry

        def tvmaze(self, item, now, external_show_id=None):
            return tv_sources.CompletionResult(
                False,
                "unknown",
                item.get("episodes_info", ""),
                "tvmaze",
                item.get("episodes_count"),
            )

        def ptgen(self, douban_id, token):
            self.ptgen_calls.append((douban_id, token))
            if self.ptgen_error:
                raise tv_sources.ProviderError("PTGen", 503)
            return {"description": f"PTGen {douban_id}"}

    monkeypatch.setattr("activity_service.tv_schedule.fetch_schedule", lambda *_: None)
    provider = Providers()
    monkeypatch.setattr(tv_sources, "fetch_chart", provider.chart)
    monkeypatch.setattr(tv_sources, "fetch_detail", provider.detail)
    monkeypatch.setattr(tv_sources, "fetch_tvmaze_completion", provider.tvmaze)
    monkeypatch.setattr(tv_sources, "fetch_ptgen", provider.ptgen)
    return provider


def feed(client):
    response = client.get(FEED)
    assert response.status_code == 200
    return response.json()


def test_home_feed_only_personalizes_pending_subscriptions(database, providers):
    path, client = database
    providers.charts["tv_domestic"] = [item("111", "更新至5集")]
    providers.details["111"] = item("111", "更新至5集", episodes_count=12)
    assert refresh(path, "token", SUNDAY, Event())
    assert client.put(
        "/v1/notifications/telegram",
        json={
            "bot_token": "123456789:abcdefghijklmnopqrst",
            "chat_id": "987654321",
            "send_test": False,
        },
    ).status_code == 200
    assert client.put(f"{FEED}/111/subscription", json={}).status_code == 200

    signed_in = client.get(FEED)
    assert signed_in.status_code == 200
    assert signed_in.headers["Cache-Control"] == "no-store"
    assert signed_in.cookies[SESSION_COOKIE_NAME] == client.cookies[SESSION_COOKIE_NAME]
    expected = signed_in.json()
    show = expected["categories"][0]["items"][0]
    assert show == {
        "douban_id": "111",
        "douban_url": "https://movie.douban.com/subject/111/",
        "title": "剧集 111",
        "poster_url": "https://img3.doubanio.com/poster.jpg",
        "rating": 8.2,
        "episodes_info": "更新至5集",
        "rank": 1,
        "newly_completed": False,
        "ptgen": {"description": "PTGen 111"},
        "completed": False,
        "episodes_count": 12,
        "subscribed": True,
        "series_ended": None,
        "completed_on": None,
        "airing_status": "airing",
        "aired_episode_count": None,
        "latest_episode": {
            "season": None, "number": 5, "airs_at": None, "air_date": None,
            "source_air_date": None, "source_timezone": None, "precision": "unknown",
        },
        "next_episode": None,
    }
    show["subscribed"] = False
    anonymous = client.get(FEED, headers={"Cookie": "theme=dark"})
    assert anonymous.status_code == 200
    assert anonymous.json() == expected
    assert anonymous.headers["Cache-Control"] == "public, max-age=300"
    assert anonymous.headers["Vary"] == "Cookie, Authorization"
    assert "Set-Cookie" not in anonymous.headers
    assert feed(client) == signed_in.json()
    assert "etag" not in signed_in.headers
    for endpoint in (f"{FEED}/summary", f"{FEED}/111"):
        private = client.get(endpoint)
        public = client.get(endpoint, headers={"Cookie": ""})
        assert private.headers["Cache-Control"] == "no-store" and "etag" not in private.headers
        for response, subscribed in ((private, True), (public, False)):
            body = response.json()
            item_data = body["categories"][0]["items"][0] if "categories" in body else body
            assert item_data["subscribed"] is subscribed
    for endpoint in (FEED, f"{FEED}/summary", f"{FEED}/111", "/v1/home/tv-calendar"):
        public = client.get(endpoint, headers={"Cookie": ""})
        headers = {"If-None-Match": public.headers["ETag"]}
        assert client.get(endpoint, headers={**headers, "Cookie": ""}).status_code == 304
        private = client.get(endpoint, headers=headers)
        assert private.status_code == 200
        assert private.headers["Cache-Control"] == "no-store"
        assert "etag" not in private.headers
        bad = client.get(endpoint, headers={**headers, "Cookie": "activity_session=invalid!"})
        assert bad.status_code == 401


def test_anonymous_feed_only_reads_public_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "activity.sqlite3"
    app = create_app(path)

    def fail_upstream(*args, **kwargs):
        pytest.fail("Anonymous feed requested upstream data")

    reads = set()

    def record_reads(action, table, *_):
        if action == sqlite3.SQLITE_READ:
            reads.add(table)
        return sqlite3.SQLITE_OK

    monkeypatch.setattr(http_client, "request_json", fail_upstream)
    with TestClient(app) as client, closing(connect(path)) as db:
        db.execute("PRAGMA query_only = ON")
        db.set_authorizer(record_reads)
        app.dependency_overrides[get_database] = lambda: db
        empty = feed(client)
        assert empty["refreshed_at"] is None
        assert len(empty["categories"]) == 4
        assert all(not group["items"] for group in empty["categories"])
        with closing(connect(path)) as writer:
            writer.execute(
                "INSERT INTO home_tv_shows (douban_id, title, episodes_info, completed) "
                "VALUES ('111', 'Test', '', 0)"
            )
            writer.execute("INSERT INTO home_tv_charts VALUES ('domestic', '111', 1, 1)")
        assert feed(client)["ptgen_missing_douban_ids"] == ["111"]
        assert reads == {
            "home_tv_refresh", "home_tv_charts", "home_tv_shows",
            "home_tv_episodes", "home_tv_seasons",
        }


def test_home_feed_rejects_invalid_session_cookies(database):
    _, client = database
    for cookie in (
        "activity_session",
        "activity_session=",
        "activity_session=bad!",
        "activity_session=" + "x" * 43,
    ):
        response = client.get(FEED, headers={"Cookie": cookie})
        assert response.status_code == 401
        assert response.json() == {"detail": "Missing, invalid, or expired session cookie"}
        assert "Set-Cookie" not in response.headers
        assert "public" not in response.headers.get("Cache-Control", "")


def test_anonymous_rate_limit_uses_client_ip_and_excludes_sessions(database, monkeypatch):
    _, client = database
    monkeypatch.setattr("activity_service.auth.monotonic", lambda: 125.0)
    for _ in range(30):
        assert client.get(FEED, headers={"Cookie": ""}).status_code == 200
    limited = client.get(FEED, headers={"Cookie": "", "X-Forwarded-For": "203.0.113.1"})
    assert limited.status_code == 429
    assert limited.headers["Retry-After"] == "55"
    assert client.get("/v1/home/tv-calendar", headers={"Cookie": ""}).status_code == 429
    for path in (f"{FEED}/summary", f"{FEED}/111"):
        assert client.get(path, headers={"Cookie": ""}).status_code == 429
    assert "public" not in limited.headers.get("Cache-Control", "")
    assert client.get(FEED).status_code == 200
    assert client.get(FEED, headers={"Cookie": "activity_session=bad"}).status_code == 401
    other = TestClient(client.app, client=("203.0.113.2", 1234))
    assert other.get(FEED).status_code == 200
    monkeypatch.setattr("activity_service.auth.monotonic", lambda: 180.0)
    assert client.get(FEED, headers={"Cookie": ""}).status_code == 200


def test_anonymous_feed_does_not_open_private_routes(tmp_path):
    with TestClient(create_app(tmp_path / "activity.sqlite3")) as client:
        subscription = f"{FEED}/111/subscription"
        telegram = "/v1/notifications/telegram"
        assert client.get("/v1/home/tv-subscriptions").status_code == 401
        assert client.put(subscription, json={}).status_code == 401
        assert client.delete(subscription).status_code == 401
        assert client.get(telegram).status_code == 401
        assert client.put(telegram, json={"chat_id": "987654321"}).status_code == 401
        assert client.post(f"{telegram}/test").status_code == 401
        assert client.delete(telegram).status_code == 401
        assert client.get("/v1/emby/history").status_code == 401


def test_week_boundary_is_beijing_sunday_morning():
    assert latest_sunday(SUNDAY - timedelta(seconds=1)) == SUNDAY - WEEK
    assert latest_sunday(SUNDAY) == SUNDAY
    assert latest_sunday(SUNDAY + timedelta(days=6)) == SUNDAY


@pytest.mark.parametrize(
    ("value", "expected"),
    [("-1", 1), ("0", 1), ("1", 1), ("7", 7), ("20", 20), ("21", 20), ("bad", 10)],
)
def test_shows_per_category_bounds(monkeypatch, value, expected):
    monkeypatch.setenv("ACTIVITY_HOME_TV_PER_CATEGORY", value)
    assert shows_per_category() == expected


def test_newly_completed_only_marks_visible_shows(database, providers, monkeypatch):
    path, client = database
    monkeypatch.setattr("activity_service.home_feed._now", lambda: SUNDAY)
    providers.charts["tv_domestic"] = [item("111", "更新至5集"), item("222", "12集全")]
    providers.charts["tv_japanese"] = [item("333")]
    providers.details["333"] = {"episodes_count": 8, "is_released": True}
    providers.charts["tv_korean"] = [item("444", "已完结")]
    providers.charts["tv_american"] = [item("222", "12集全")]

    empty = feed(client)
    assert empty["refreshed_at"] is None
    assert empty["ptgen_missing_douban_ids"] == []
    assert [group["category"] for group in empty["categories"]] == [
        "domestic",
        "western",
        "japanese",
        "korean",
    ]
    assert all(not group["items"] for group in empty["categories"])
    assert refresh(path, "token", SUNDAY, Event())
    assert refresh(path, "token", SUNDAY + timedelta(days=1), Event())
    first = feed(client)["categories"]
    assert [entry["douban_id"] for entry in first[0]["items"]] == ["111", "222"]
    assert first[0]["items"][0]["completed"] is False
    assert first[0]["items"][0]["rank"] == 1
    assert first[0]["items"][1]["rank"] == 2
    assert first[0]["items"][1]["ptgen"] == {"description": "PTGen 222"}
    assert [entry["douban_id"] for entry in first[2]["items"]] == ["333"]
    assert first[2]["items"][0]["completed"] is False
    assert [entry["douban_id"] for entry in first[3]["items"]] == ["444"]
    assert sorted(providers.ptgen_calls) == [
        ("111", "token"),
        ("222", "token"),
        ("333", "token"),
        ("444", "token"),
    ]
    assert providers.chart_calls == list(TYPES) * 2

    monkeypatch.setattr("activity_service.home_feed._now", lambda: SUNDAY + WEEK)
    providers.charts["tv_domestic"] = [item("222", ""), item("111")]
    providers.details["111"] = {"episodes_info": "更新至8集", "episodes_count": 8}
    assert refresh(path, "token", SUNDAY + WEEK, Event())
    second = feed(client)["categories"][0]["items"]
    assert [entry["douban_id"] for entry in second] == ["222", "111"]
    assert second[0]["episodes_info"] == "12集全"
    assert second[1]["rank"] == 2
    assert second[1]["newly_completed"] is True
    assert second[1]["douban_url"] == "https://movie.douban.com/subject/111/"
    assert len(providers.ptgen_calls) == 4

    providers.charts["tv_domestic"] = [item("222")]
    assert refresh(path, "token", SUNDAY + WEEK + timedelta(days=1), Event())
    assert [entry["douban_id"] for entry in feed(client)["categories"][0]["items"]] == [
        "222"
    ]
    monkeypatch.setattr("activity_service.home_feed._now", lambda: SUNDAY + 2 * WEEK)
    providers.charts["tv_domestic"] = [item("111")]
    assert refresh(path, "token", SUNDAY + 2 * WEEK, Event())
    returning = feed(client)["categories"][0]["items"][0]
    assert returning["completed"] and not returning["newly_completed"]
    assert len(providers.ptgen_calls) == 4


def test_chart_failure_preserves_snapshot_and_same_week_can_be_retried(
    database, providers
):
    path, client = database
    providers.charts["tv_domestic"] = [item("111", "全8集")]
    assert refresh(path, "", SUNDAY, Event())
    snapshot = feed(client)
    assert snapshot["categories"][0]["items"][0]["ptgen"] is None

    providers.chart_error = "tv_japanese"
    providers.charts["tv_domestic"] = [item("222", "全8集")]
    with pytest.raises(tv_sources.ProviderError):
        refresh(path, "", SUNDAY + WEEK, Event())
    assert feed(client) == snapshot
    providers.chart_error = None
    assert refresh(path, "", SUNDAY + WEEK, Event())
    assert feed(client)["categories"][0]["items"][0]["douban_id"] == "222"


def test_ptgen_failure_keeps_chart_and_forced_refresh_can_fill_in_metadata(
    database, providers
):
    path, client = database
    providers.charts["tv_domestic"] = [item("111", "已完结"), item("222", "已完结")]
    providers.charts["tv_american"] = [item("111", "已完结")]
    providers.charts["tv_japanese"] = [item("333", "更新至2集")]
    providers.ptgen_error = True
    assert refresh(path, "token", SUNDAY, Event())
    response = feed(client)
    assert [entry["ptgen"] for entry in response["categories"][0]["items"]] == [None, None]
    assert response["ptgen_missing_douban_ids"] == ["111", "222", "333"]
    providers.ptgen_error = False
    providers.charts["tv_domestic"] = [item("222", "已完结")]
    assert refresh(path, "token", SUNDAY, Event(), force=True)
    response = feed(client)
    assert [
        (entry["douban_id"], entry["ptgen"])
        for entry in response["categories"][0]["items"]
    ] == [("222", {"description": "PTGen 222"})]
    assert response["ptgen_missing_douban_ids"] == []


def test_two_workers_do_not_refresh_the_same_database_at_once(database, monkeypatch):
    path, client = database
    running = Event()
    release = Event()

    def chart(_name):
        running.set()
        assert release.wait(4)
        return []

    monkeypatch.setattr(tv_sources, "fetch_chart", chart)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(refresh, path, "", SUNDAY, Event())
        try:
            assert running.wait(2)
            assert not refresh(path, "", SUNDAY, Event())
            assert feed(client)["refreshed_at"] is None
        finally:
            release.set()
        assert first.result()
    assert feed(client)["refreshed_at"] is not None


def test_enabled_scheduler_catches_up_when_the_app_starts(
    tmp_path, providers, monkeypatch
):
    monkeypatch.setenv("ACTIVITY_TV_REFRESH_ENABLED", "1")
    config_path = tmp_path / "service.toml"
    config_path.write_text('[ptgen]\nkey = "configured-key"\n')
    monkeypatch.setenv("ACTIVITY_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("PTGEN_TOKEN", "legacy-key")
    providers.charts["tv_domestic"] = [item("111", "8集全")]
    with TestClient(create_app(tmp_path / "scheduled.sqlite3")) as client:
        login_viewer(client)
        deadline = monotonic() + 3
        result = feed(client)
        while (result["refreshed_at"] is None or result["ptgen_missing_douban_ids"]) and monotonic() < deadline:
            sleep(0.01)
            result = feed(client)
        assert result["categories"][0]["items"][0]["ptgen"] == {
            "description": "PTGen 111"
        }
    assert providers.chart_calls == list(TYPES)
    assert providers.ptgen_calls == [("111", "configured-key")]


def test_manual_refresh_reads_the_same_configuration(
    database, tmp_path, providers, monkeypatch
):
    path, client = database
    config_path = tmp_path / "service.toml"
    config_path.write_text('[ptgen]\nkey = "manual-key"\n')
    monkeypatch.setenv("ACTIVITY_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("ACTIVITY_DB_PATH", str(path))
    providers.charts["tv_domestic"] = [item("111", "8集全")]

    main()

    assert providers.ptgen_calls == [("111", "manual-key")]
    assert feed(client)["categories"][0]["items"][0]["ptgen"] == {
        "description": "PTGen 111"
    }


def test_default_configuration_and_legacy_environment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ACTIVITY_CONFIG_PATH", raising=False)
    monkeypatch.delenv("PTGEN_TOKEN", raising=False)
    assert load_ptgen_key() == ""
    monkeypatch.setenv("PTGEN_TOKEN", "  legacy-key  ")
    assert load_ptgen_key() == "legacy-key"

    path = Path("config/local.toml")
    path.parent.mkdir()
    path.write_text('[ptgen]\nkey = ""\n')
    assert load_ptgen_key() == "legacy-key"
    path.write_text("[ptgen]\nkey = 'configured/$key'\n")
    assert load_ptgen_key() == "configured/$key"


@pytest.mark.parametrize(
    "content",
    ['[ptgen]\nkey = "sensitive-test-value', "[ptgen]\nkey = 123\n"],
)
def test_malformed_configuration_errors_do_not_expose_content(
    tmp_path, monkeypatch, content
):
    path = tmp_path / "service.toml"
    path.write_text(content)
    monkeypatch.setenv("ACTIVITY_CONFIG_PATH", str(path))
    with pytest.raises(ConfigurationError) as error:
        load_ptgen_key()
    assert "sensitive-test-value" not in str(error.value)


@pytest.mark.parametrize(
    ("source", "complete"),
    [
        ({"episodes_info": "２４集全"}, True),
        ({"episodes_info": "已播完"}, True),
        ({"episodes_info": "更新至7集", "episodes_count": 8}, False),
        ({"episodes_count": 8, "is_released": True}, False),
        ({"episodes_info": "已完结", "is_released": False}, False),
    ],
)
def test_completion_requires_evidence(source, complete):
    assert tv_sources.episode_status(source)[0] is complete


def test_ptgen_request_uses_the_douban_subject_url_and_escaped_token(monkeypatch):
    requests = []

    def request(url, provider, *, data):
        requests.append((url, provider, data))
        return {"code": 0, "data": "PTGen description"}

    monkeypatch.setattr(tv_sources, "request_json", request)
    assert tv_sources.fetch_ptgen("2254648", "token/+?") == "PTGen description"
    assert requests == [
        (
            "https://cspt.top/api/ptgen/query/token%2F%2B%3F",
            "PTGen",
            {"url": "https://movie.douban.com/subject/2254648/"},
        )
    ]


def test_ptgen_response_cannot_echo_the_private_token(monkeypatch):
    monkeypatch.setattr(
        tv_sources, "request_json", lambda *_args, **_kwargs: {"data": "secret-123"}
    )
    with pytest.raises(tv_sources.ProviderError):
        tv_sources.fetch_ptgen("2254648", "secret-123")

def test_parallel_feed_matches_single_worker(tmp_path, providers, monkeypatch):
    from threading import Barrier

    providers.charts[TYPES[0]] = [item(str(i)) for i in range(8)]
    results = []
    for workers in (1, 4):
        monkeypatch.setenv("ACTIVITY_TV_FETCH_WORKERS", str(workers))
        if workers == 4:
            barrier = Barrier(4, timeout=5)

            def concurrent_detail(show_id, barrier=barrier):
                barrier.wait()
                return providers.detail(show_id)

            monkeypatch.setattr(tv_sources, "fetch_detail", concurrent_detail)
        path = tmp_path / f"{workers}.db"
        with TestClient(create_app(path)) as client:
            login_viewer(client)
            assert refresh(path, "test", SUNDAY, Event())
            results.append(feed(client)["categories"])
    assert results[0] == results[1]
