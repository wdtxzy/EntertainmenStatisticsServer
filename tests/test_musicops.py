import asyncio
import hashlib
import json
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from email.utils import format_datetime
from io import BytesIO
from threading import Event
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from prometheus_client import generate_latest

from activity_service import (
    config,
    http_client,
    musicops,
    musicops_client,
    musicops_sync,
)
from activity_service.auth import Session, get_identity
from activity_service.db import connect, initialize
from activity_service.main import create_app
from activity_service.musicops_client import (
    BadRequest,
    MusicOpsClient,
    RateLimited,
    ReauthRequired,
    Unavailable,
)
from activity_service.observability import Observability, current_observer
from activity_service.periods import DAY, SHANGHAI

ORIGIN = "https://musicops.example.invalid"
TOKEN = "mops_" + "A" * 43
BIND = "/v1/musicops/binding"
SYNC = "/v1/musicops/sync"
HISTORY = "/v1/musicops/history"
NOW = datetime(2026, 5, 31, 23, 59, tzinfo=SHANGHAI)


def profile(first=None, user="u1"):
    return {
        "ok": True,
        "profile": {
            "user_id": user,
            "username": "",
            "display_name": "",
            "timezone": SHANGHAI.key,
            "first_date": first,
            "last_played_at": None,
            "sources": [],
        },
    }


def day_payload(params, now=NOW, duration=10):
    start, end = (date.fromisoformat(params[k]) for k in ("from", "to"))
    days = []
    for i in range((end - start).days + 1):
        day = start + timedelta(days=i)
        days.append(
            {
                "date": day.isoformat(),
                "duration_seconds": duration,
                "play_count": 1,
                "updated_at": now.isoformat(),
                "finalized": day < now.date(),
            }
        )
    return {
        "ok": True,
        "timezone": SHANGHAI.key,
        "from": str(start),
        "to": str(end),
        "days": days,
        "total_duration_seconds": len(days) * duration,
        "total_play_count": len(days),
    }


def history_payload(cursor=None):
    return {
        "ok": True,
        "timezone": SHANGHAI.key,
        "items": [
            {
                "play_id": "1" if cursor else "0",
                "played_at": NOW.isoformat(),
                "date": str(NOW.date()),
                "title": "Title",
                "artist": "Artist",
                "album": "",
                "played_seconds": 30,
                "track_duration_seconds": 60,
                "source": "radio",
                "artwork_url": "/v1/media/artwork/" + "a" * 64 + ".jpg",
            }
        ],
        "pagination": {
            "limit": 1,
            "next_cursor": cursor,
            "has_more": cursor is not None,
        },
    }


class Response(BytesIO):
    status = 200


class Upstream:
    def __init__(self):
        self.calls = []
        self.responses = {}

    def open(self, request, timeout):
        parts = urlsplit(request.full_url)
        assert parts.scheme + "://" + parts.netloc == ORIGIN
        assert TOKEN not in request.full_url
        assert request.get_method() == "GET" and timeout == 15
        assert request.get_header("Authorization") == "Bearer " + TOKEN
        params = {key: values[0] for key, values in parse_qs(parts.query).items()}
        name = parts.path.rsplit("/", 1)[-1]
        assert parts.path == "/v1/open/listening/me" + (
            "" if name == "me" else "/" + name
        )
        if name != "me":
            assert params["tz"] == SHANGHAI.key
        self.calls.append((name, params))
        value = self.responses[name]
        if callable(value):
            value = value(params)
        if isinstance(value, BaseException):
            raise value
        if isinstance(value, int):
            raise HTTPError(
                request.full_url,
                value,
                TOKEN,
                {"Retry-After": "120"},
                BytesIO(json.dumps({"field": "from/to", "error": TOKEN}).encode()),
            )
        return Response(
            value if isinstance(value, bytes) else json.dumps(value).encode()
        )


def empty_history(params):
    return {
        "ok": True,
        "timezone": SHANGHAI.key,
        "items": [],
        "pagination": {
            "limit": int(params["limit"]),
            "next_cursor": None,
            "has_more": False,
        },
    }


def track_item(
    play_id,
    played_at,
    title="Song",
    artist="Artist",
    album="",
    played_seconds=30,
    track_duration_seconds=60,
    artwork="auto",
    source="navidrome",
):
    if artwork == "auto":
        artwork = (
            "/v1/media/artwork/"
            + hashlib.sha256(play_id.encode()).hexdigest()
            + ".jpg"
        )
    return {
        "play_id": play_id,
        "played_at": played_at,
        "date": played_at[:10],
        "title": title,
        "artist": artist,
        "album": album,
        "played_seconds": played_seconds,
        "track_duration_seconds": track_duration_seconds,
        "artwork_url": artwork,
        "source": source,
    }


def paged_history(pages):
    state = {"i": 0}

    def fake(params):
        if params.get("cursor") is None:
            state["i"] = 0
        i = state["i"]
        state["i"] += 1
        items = pages[min(i, len(pages) - 1)]
        if len(items) < int(params["limit"]) or i + 1 == len(pages):
            cursor = None
        else:
            cursor = str(i + 1)
        return {
            "ok": True,
            "timezone": SHANGHAI.key,
            "items": items,
            "pagination": {
                "limit": int(params["limit"]),
                "next_cursor": cursor,
                "has_more": cursor is not None,
            },
        }

    return fake


@pytest.fixture
def upstream(tmp_path, monkeypatch):
    monkeypatch.setenv("ACTIVITY_CONFIG_PATH", str(tmp_path / "config.toml"))
    monkeypatch.setenv("MUSICOPS_BASE_URL", ORIGIN)
    monkeypatch.setenv("MUSICOPS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("MUSICOPS_SYNC_TIMES", raising=False)
    fake = Upstream()
    fake.responses.update(me=profile(), days=day_payload, history=empty_history)

    def opener(handler):
        assert isinstance(handler, http_client.NoRedirect)
        return fake

    monkeypatch.setattr(http_client, "build_opener", opener)
    monkeypatch.setattr(http_client, "sleep", lambda _: None)
    return fake


@pytest.mark.parametrize(
    "origin",
    [
        "http://musicops.example.invalid",
        ORIGIN + "/path",
        ORIGIN + "?x",
        ORIGIN + "#x",
        "https://user@musicops.example.invalid",
        "https://",
        ORIGIN + ":abc",
    ],
)
def test_config_rejects_non_origins(upstream, monkeypatch, origin):
    monkeypatch.setenv("MUSICOPS_BASE_URL", origin)
    with pytest.raises(config.ConfigurationError) as caught:
        config.load_musicops()
    assert origin not in str(caught.value)


def test_private_config_and_environment_override(upstream, monkeypatch, tmp_path):
    monkeypatch.delenv("MUSICOPS_BASE_URL")
    monkeypatch.delenv("MUSICOPS_ENCRYPTION_KEY")
    assert config.load_musicops() is None
    (tmp_path / "config.toml").write_text(
        f'[musicops]\nbase_url="{ORIGIN}/"\nencryption_key="{Fernet.generate_key().decode()}"\n'
    )
    cfg = config.load_musicops()
    assert cfg.origin == ORIGIN and ORIGIN not in repr(cfg)
    assert cfg.sync_times == (time(6), time(12), time(18))
    with (tmp_path / "config.toml").open("a") as f:
        f.write('sync_times="21:45,05:30"\n')
    assert config.load_musicops().sync_times == (time(5, 30), time(21, 45))
    monkeypatch.setenv("MUSICOPS_SYNC_TIMES", "00:00")
    assert config.load_musicops().sync_times == (time(0),)


@pytest.mark.parametrize(
    "value", ["", "6:00", "06:60", "24:00", "06:00,", "12:00,12:00"]
)
def test_invalid_schedule_warns_once_and_falls_back(
    upstream, monkeypatch, caplog, value
):
    monkeypatch.setenv("MUSICOPS_SYNC_TIMES", value)
    assert config.load_musicops().sync_times == config.DEFAULT_SYNC_TIMES
    assert len(caplog.records) == 1 and "MUSICOPS_SYNC_TIMES" in caplog.text


@pytest.mark.parametrize(
    "error,expected,calls",
    [
        (401, ReauthRequired, 1),
        (429, RateLimited, 1),
        (503, Unavailable, 2),
        (400, BadRequest, 1),
        (302, Unavailable, 1),
        (TimeoutError(TOKEN), Unavailable, 2),
        (b"{", Unavailable, 1),
        (b"X" * (1024 * 1024 + 1), Unavailable, 1),
        ({"ok": True, "profile": {}}, Unavailable, 1),
        ({"ok": False}, Unavailable, 1),
    ],
)
def test_client_errors_are_private_and_bounded(upstream, caplog, error, expected, calls):
    upstream.responses["me"] = error
    observer = Observability()
    ctx = current_observer.set(observer)
    try:
        with pytest.raises(expected) as caught:
            MusicOpsClient(config.load_musicops()).profile(TOKEN)
    finally:
        current_observer.reset(ctx)
    if expected is RateLimited:
        assert caught.value.retry_after == 120
    if expected is BadRequest:
        assert caught.value.field == "from/to"
    assert len(upstream.calls) == calls
    visible = (
        caplog.text
        + "".join(traceback.format_exception(caught.value))
        + generate_latest(observer.registry).decode()
    )
    assert TOKEN not in visible and urlsplit(ORIGIN).hostname not in visible


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p["days"].pop(),
        lambda p: p["days"].append(p["days"][0]),
        lambda p: p["days"].__setitem__(1, p["days"][0]),
        lambda p: p["days"][0].update(duration_seconds=86401),
        lambda p: p["days"][0].update(duration_seconds=-1),
        lambda p: p["days"][0].update(play_count=True),
        lambda p: p["days"][0].update(finalized=1),
        lambda p: p["days"][0].update(date="20260501"),
        lambda p: p["days"][0].update(updated_at="2026-05-01"),
        lambda p: p.update(total_play_count=40),
        lambda p: p.update(timezone="UTC"),
    ],
)
def test_reject_entire_invalid_days_response(upstream, change):
    start, end = NOW.date() - DAY, NOW.date()
    payload = day_payload({"from": str(start), "to": str(end)})
    change(payload)
    upstream.responses["days"] = payload
    with pytest.raises(Unavailable):
        MusicOpsClient(config.load_musicops()).days(TOKEN, start, end)


def test_days_inclusive_range(upstream):
    client = MusicOpsClient(config.load_musicops())
    end = NOW.date()
    assert len(client.days(TOKEN, end - 365 * DAY, end)) == 366
    with pytest.raises(BadRequest):
        client.days(TOKEN, end - 366 * DAY, end)
    assert len(upstream.calls) == 1


@pytest.mark.parametrize(
    "utc,previous,following",
    [
        ("2026-05-31T21:59Z", "2026-05-31T10:00Z", "2026-05-31T22:00Z"),
        ("2026-05-31T22:00Z", "2026-05-31T22:00Z", "2026-06-01T04:00Z"),
        ("2026-06-01T04:01Z", "2026-06-01T04:00Z", "2026-06-01T10:00Z"),
        ("2026-12-31T16:00Z", "2026-12-31T10:00Z", "2026-12-31T22:00Z"),
    ],
)
def test_shanghai_slots_from_utc_clock(utc, previous, following):
    now, before, after = (
        int(datetime.fromisoformat(s).timestamp()) for s in (utc, previous, following)
    )
    assert musicops_sync.schedule_window(now, config.DEFAULT_SYNC_TIMES) == (
        before,
        after,
    )


def test_slot_jitter_is_bounded_and_stable_across_restarts():
    offsets = [musicops_sync.scheduled_jitter(i, 1000) for i in range(5000)]
    assert min(offsets) == 0 and max(offsets) == 300
    assert offsets == [musicops_sync.scheduled_jitter(i, 1000) for i in range(5000)]


@pytest.fixture
def setup_api(tmp_path, monkeypatch, upstream):
    path = tmp_path / "activity.sqlite3"
    app = create_app(path)
    identity = [Session(1, "install", SHANGHAI.key, b"", True)]
    app.dependency_overrides[get_identity] = lambda: identity[0]
    clock = [int(NOW.timestamp())]
    monkeypatch.setattr(musicops, "time", lambda: clock[0])
    monkeypatch.setattr(musicops_sync, "time", lambda: clock[0])
    initialize(path)
    with closing(connect(path)) as db:
        for i in (1, 2):
            db.execute(
                "INSERT INTO users VALUES (?, ?, '', 'Asia/Shanghai')", (i, str(i))
            )
            db.execute(
                "INSERT INTO emby_profiles VALUES (?, ?, '', '', NULL)", (str(i), i)
            )
        yield app, db, identity, clock


@pytest.fixture
def api(setup_api, monkeypatch):
    # Drive the actual leased scheduler with a deterministic clock in these tests.
    async def idle(self):
        await asyncio.Event().wait()

    monkeypatch.setattr(musicops_sync.MusicOpsSync, "run", idle)
    monkeypatch.setattr(musicops_sync, "sleep", lambda _: None)
    app, db, identity, clock = setup_api
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        yield client, db, app.state.musicops, identity, clock


def bind(client):
    return client.put(BIND, json={"token": TOKEN})


def test_authentication_and_disabled_config(upstream, setup_api, monkeypatch):
    app, _, identity, _ = setup_api
    monkeypatch.delenv("MUSICOPS_ENCRYPTION_KEY")
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        assert app.state.musicops is None
        assert bind(client).json()["detail"]["code"] == "MUSICOPS_DISABLED"
        assert (
            client.get("/v1/musicops/top-tracks").json()["detail"]["code"]
            == "MUSICOPS_DISABLED"
        )
        identity[0] = Session(1, "", SHANGHAI.key, b"", False)
        assert bind(client).status_code == 403
        app.dependency_overrides.clear()
        assert client.get(BIND).status_code == 401
    assert not upstream.calls


def test_bind_conflict_invalid_replacement_unbind(api, upstream):
    client, db, sync, identity, _ = api
    state = client.get(BIND).json()
    assert state["bound"] is False and state["status"] is None
    assert client.get(HISTORY).json()["detail"]["code"] == "MUSICOPS_NOT_BOUND"
    assert client.put(BIND, json={"token": "bad"}).status_code == 422
    assert not upstream.calls
    upstream.responses["me"] = profile("2020-01-01")
    result = bind(client)
    assert result.status_code == 200 and result.json()["backfill_from"] == str(
        NOW.date() - 365 * DAY
    )
    assert "mops_" not in result.text
    old = dict(db.execute("SELECT * FROM musicops_bindings").fetchone())
    assert old["encrypted_token"] != TOKEN.encode()
    assert sync.config.cipher.decrypt(old["encrypted_token"]).decode() == TOKEN
    upstream.responses["me"] = 401
    response = bind(client)
    assert (
        response.status_code == 422
        and response.json()["detail"]["code"] == "MUSICOPS_TOKEN_INVALID"
    )
    assert dict(db.execute("SELECT * FROM musicops_bindings").fetchone()) == old
    first = identity[0]
    identity[0] = Session(2, first.installation_id, SHANGHAI.key, b"", True)
    upstream.responses["me"] = profile()
    response = bind(client)
    assert (
        response.status_code == 409
        and response.json()["detail"]["code"] == "MUSICOPS_ALREADY_BOUND"
    )
    assert client.get(HISTORY).status_code == 404
    identity[0] = first
    sync.poll()
    assert (
        db.execute("SELECT count(*) FROM musicops_listening_days").fetchone()[0] == 366
    )
    for _ in range(2):
        assert client.delete(BIND).status_code == 204
    row = db.execute("SELECT * FROM musicops_bindings").fetchone()
    assert (
        row["encrypted_token"] is None
        and row["binding_version"] == old["binding_version"] + 1
    )
    assert client.get(BIND).json() == state
    assert (
        db.execute("SELECT count(*) FROM musicops_listening_days").fetchone()[0] == 366
    )
    identity[0] = Session(2, first.installation_id, SHANGHAI.key, b"", True)
    assert bind(client).json()["backfill_from"] == str(NOW.date())


def test_rate_limit_is_not_retried_at_http_layer(upstream):
    upstream.responses["me"] = 429
    with pytest.raises(RateLimited) as caught:
        MusicOpsClient(config.load_musicops()).profile(TOKEN)
    assert caught.value.retry_after == 120
    assert len(upstream.calls) == 1


@pytest.mark.parametrize("header,expected", [("date", 120), ("invalid", 60), ("0", 0)])
def test_retry_after_formats(upstream, monkeypatch, header, expected):
    if header == "date":

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return NOW.astimezone(tz)

        monkeypatch.setattr(musicops_client, "datetime", Clock)
        header = format_datetime(
            NOW.astimezone(UTC) + timedelta(seconds=120), usegmt=True
        )
    upstream.responses["days"] = HTTPError(
        "", 429, "", {"Retry-After": header}, BytesIO()
    )
    with pytest.raises(RateLimited) as caught:
        MusicOpsClient(config.load_musicops()).days(TOKEN, NOW.date(), NOW.date())
    assert caught.value.retry_after == expected


def test_bind_retries_transient_upstream_timeout(api, upstream):
    client, _, _, _, _ = api
    attempts = []

    def flaky(params):
        attempts.append(params)
        if len(attempts) == 1:
            raise TimeoutError()
        return profile()

    upstream.responses["me"] = flaky
    result = client.put(BIND, json={"token": TOKEN})
    assert result.status_code == 200 and result.json()["bound"] is True
    assert len(attempts) == 2


def test_history_pagination_and_errors(api, upstream):
    client, _, sync, _, _ = api
    bind(client)
    cursor = "opaque+next=/&limit=200"
    upstream.responses["history"] = history_payload(cursor)
    params = {"limit": 1, "from": str(NOW.date()), "to": str(NOW.date())}
    response = client.get(HISTORY, params=params)
    assert response.status_code == 200
    body = response.json()
    assert body["items"] == [
        {**history_payload(cursor)["items"][0], "artwork_url": None}
    ]
    assert body["pagination"]["next_cursor"] == cursor
    upstream.responses["history"] = history_payload()
    last = client.get(HISTORY, params={**params, "cursor": cursor}).json()
    assert last["pagination"] == {"limit": 1, "has_more": False, "next_cursor": None}
    assert upstream.calls[-1][1] == {
        **params,
        "limit": "1",
        "cursor": cursor,
        "tz": SHANGHAI.key,
    }
    for bad in (
        {"from": "20260531"},
        {"to": "2026-02-30"},
        {"limit": 201},
        {"limit": 0},
        {"from": "2025-01-01", "to": "2026-05-31"},
    ):
        assert client.get(HISTORY, params=bad).status_code == 422
    upstream.responses["history"] = 429
    response = client.get(HISTORY)
    assert response.status_code == 429 and response.headers["Retry-After"] == "120"
    upstream.responses["history"] = 400
    assert client.get(HISTORY).json()["detail"]["field"] == "from/to"
    upstream.responses["history"] = 503
    assert client.get(HISTORY).status_code == 503
    upstream.responses["history"] = 401
    for _ in range(2):
        response = client.get(HISTORY)
        assert (
            response.status_code == 409
            and response.json()["detail"]["code"] == "MUSICOPS_REAUTH_REQUIRED"
        )
    assert client.get(BIND).json()["status"] == "reauth_required"
    assert sync.poll() == 60
    assert bind(client).json()["status"] == "active"


def test_rollover_refresh_replaces_lower_and_cooldown(api, upstream):
    client, db, sync, _, clock = api
    assert bind(client).json()["backfill_from"] == str(NOW.date())
    sync.poll()
    assert upstream.calls[-1][1]["from"] == str(NOW.date())
    row = db.execute("SELECT * FROM musicops_listening_days").fetchone()
    assert row["finalized"] == 0 and row["duration_seconds"] == 10

    def refresh(params):
        return day_payload(params, now=NOW + timedelta(minutes=2), duration=4)

    upstream.responses["days"] = refresh
    assert client.get(BIND).json()["next_manual_sync_at"] is None
    clock[0] += 120
    deadline = datetime.fromtimestamp(clock[0] + 30 * 60, UTC)
    for _ in range(2):
        response = client.post(SYNC)
        assert response.status_code == 202
        assert (
            datetime.fromisoformat(response.json()["next_manual_sync_at"]) == deadline
        )
        assert response.json() == client.get(BIND).json()
    sync.poll()
    assert upstream.calls[-2] == (
        "days",
        {"from": "2026-05-25", "to": "2026-06-01", "tz": SHANGHAI.key},
    )
    rows = dict(db.execute("SELECT day, finalized FROM musicops_listening_days"))
    assert len(rows) == 8 and rows["2026-05-31"] == 1 and rows["2026-06-01"] == 0
    assert (
        db.execute(
            "SELECT max(duration_seconds) FROM musicops_listening_days"
        ).fetchone()[0]
        == 4
    )
    assert len(upstream.calls) == 4
    clock[0] += 1799
    assert client.post(SYNC).json() == client.get(BIND).json()
    sync.poll()
    assert len(upstream.calls) == 4
    clock[0] += 1
    assert client.get(BIND).json()["next_manual_sync_at"] is None
    assert client.post(SYNC).json()["next_manual_sync_at"] is not None
    assert bind(client).json()["next_manual_sync_at"] is None


@pytest.mark.parametrize(
    "error,code,delay",
    [
        (429, "RATE_LIMITED", 120),
        (503, "UPSTREAM_UNAVAILABLE", 60),
        (400, "INVALID_REQUEST", 3600),
        (401, "AUTH_REQUIRED", None),
        (b"{", "UPSTREAM_UNAVAILABLE", 60),
    ],
)
def test_scheduler_error_backoff_and_readiness(
    api, upstream, monkeypatch, caplog, error, code, delay
):
    client, db, sync, _, clock = api
    monkeypatch.setattr(musicops_sync.random, "uniform", lambda a, b: a)
    bind(client)
    upstream.responses["days"] = error
    sync.poll()
    row = db.execute("SELECT * FROM musicops_bindings").fetchone()
    assert row["last_error_code"] == code
    assert row["backfill_done_through"] is None
    assert db.execute("SELECT count(*) FROM musicops_listening_days").fetchone()[0] == 0
    if delay is None:
        assert row["status"] == "reauth_required" and row["next_attempt_at"] is None
        assert client.post(SYNC).status_code == 409
    else:
        assert row["next_attempt_at"] == clock[0] + delay
        assert (
            datetime.fromisoformat(
                client.get(BIND).json()["next_attempt_at"]
            ).timestamp()
            == clock[0] + delay
        )
        if delay > 60:
            clock[0] += 61
            client.post(SYNC)
            assert (
                db.execute("SELECT next_attempt_at FROM musicops_bindings").fetchone()[
                    0
                ]
                == row["next_attempt_at"]
            )
        if error == 503:
            clock[0] += delay
            sync.poll()
            assert (
                db.execute("SELECT next_attempt_at FROM musicops_bindings").fetchone()[
                    0
                ]
                == clock[0] + 2 * delay
            )
    if error == 400:
        assert "field=from/to" in caplog.text
    assert TOKEN not in caplog.text and urlsplit(ORIGIN).hostname not in caplog.text
    assert client.get("/readyz").status_code == 200


def test_unbind_rebind_discards_inflight_results_and_lease_coalesces(api, upstream):
    client, db, sync, _, _ = api
    entered, release = Event(), Event()

    def delayed(params):
        entered.set()
        assert release.wait(5)
        return day_payload(params)

    upstream.responses["days"] = delayed
    bind(client)
    with ThreadPoolExecutor(1) as pool:
        run = pool.submit(sync.poll)
        try:
            assert entered.wait(5)
            assert sync.poll() == 5
            client.delete(BIND)
            bind(client)
        finally:
            release.set()
        run.result(timeout=5)
    assert client.get(BIND).json()["backfill_done_through"] is None
    assert db.execute("SELECT count(*) FROM musicops_listening_days").fetchone()[0] == 0
    assert [name for name, _ in upstream.calls].count("days") == 1


def next_morning():
    return int((NOW + DAY).replace(hour=6, minute=0).timestamp())


@pytest.mark.parametrize("minutes,expected", [(59, 1), (60, 0), (61, 0)])
def test_restart_catchup_window_and_persisted_slot(api, upstream, minutes, expected):
    client, _, sync, _, clock = api
    bind(client)
    sync.poll()
    upstream.calls.clear()
    clock[0] = next_morning() + minutes * 60
    upstream.responses["days"] = lambda p: day_payload(p, NOW + DAY)
    for _ in range(2):
        restarted = client.portal.call(
            musicops_sync.MusicOpsSync, sync.path, sync.config, Event()
        )
        restarted.poll()
    assert [name for name, _ in upstream.calls].count("days") == expected


def test_overdue_retry_skips_missed_slot_after_downtime(api, upstream):
    client, _, sync, _, clock = api
    bind(client)
    sync.poll()
    clock[0] = next_morning() - 300
    upstream.responses["days"] = 429
    client.post(SYNC)
    sync.poll()
    upstream.calls.clear()
    clock[0] = next_morning() + 61 * 60
    assert client.get(BIND).json()["next_attempt_at"] == "2026-06-01T04:00:00Z"
    sync.poll()
    assert not upstream.calls


def test_new_backoff_during_slot_jitter_is_respected(api, upstream, monkeypatch):
    client, _, sync, _, clock = api
    bind(client)
    sync.poll()
    clock[0] = next_morning()
    monkeypatch.setattr(musicops_sync, "scheduled_jitter", lambda account, slot: 20)
    upstream.calls.clear()
    upstream.responses["days"] = 429
    client.post(SYNC)
    sync.poll()
    clock[0] += 20
    sync.poll()
    assert len(upstream.calls) == 1
    clock[0] += 100
    upstream.responses["days"] = lambda p: day_payload(p, NOW + DAY)
    sync.poll()
    sync.poll()
    assert [name for name, _ in upstream.calls].count("days") == 2


def test_slot_lease_serializes_workers_and_resumes_unclaimed_accounts(
    api, upstream, monkeypatch
):
    client, _, sync, identity, clock = api
    bind(client)
    identity[0] = Session(2, "install", SHANGHAI.key, b"", True)
    upstream.responses["me"] = profile(user="u2")
    bind(client)
    sync.poll()
    upstream.calls.clear()
    clock[0] = next_morning()
    monkeypatch.setattr(musicops_sync, "scheduled_jitter", lambda account, slot: 0)
    entered, release = Event(), Event()

    def interrupted(params):
        entered.set()
        assert release.wait(5)
        raise RuntimeError("simulated worker exit")

    upstream.responses["days"] = interrupted
    replica = client.portal.call(
        musicops_sync.MusicOpsSync, sync.path, sync.config, Event()
    )
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(sync.poll)
        try:
            assert entered.wait(5)
            assert replica.poll() == 5
        finally:
            release.set()
        with pytest.raises(RuntimeError, match="simulated worker exit"):
            first.result(timeout=5)
    upstream.responses["days"] = lambda p: day_payload(p, NOW + DAY)
    replica.poll()
    sync.poll()
    assert [name for name, _ in upstream.calls].count("days") == 2
    assert client.get(BIND).json()["next_manual_sync_at"] == "2026-05-31T22:30:00Z"
    assert client.post(SYNC).status_code == 202
    sync.poll()
    assert [name for name, _ in upstream.calls].count("days") == 2


@pytest.mark.parametrize("error", [429, 503, TimeoutError()])
def test_retry_merges_into_jittered_slot(api, upstream, monkeypatch, error):
    client, _, sync, _, clock = api
    bind(client)
    sync.poll()
    upstream.calls.clear()
    morning = next_morning()
    clock[0] = morning - 15
    monkeypatch.setattr(musicops_sync, "scheduled_jitter", lambda account, slot: 20)
    upstream.responses["days"] = error
    client.post(SYNC)
    sync.poll()
    assert client.get(BIND).json()["next_attempt_at"] == "2026-05-31T22:00:00Z"
    clock[0] = morning
    assert sync.poll() == 20
    assert len(upstream.calls) == 1
    clock[0] += 20
    upstream.responses["days"] = lambda p: day_payload(p, NOW + DAY)
    sync.poll()
    sync.poll()
    assert [name for name, _ in upstream.calls].count("days") == 2
    assert client.get(BIND).json()["next_attempt_at"] == "2026-06-01T04:00:00Z"


def test_noon_finalization_computes_yesterdays_top_tracks(api, upstream, monkeypatch):
    client, _, sync, _, clock = api
    bind(client)
    sync.poll()
    upstream.calls.clear()
    monkeypatch.setattr(musicops_sync, "scheduled_jitter", lambda account, slot: 0)
    morning = next_morning()

    def days(params):
        result = day_payload(params, NOW + DAY)
        result["days"][-2]["finalized"] = clock[0] >= morning + 6 * 3600
        return result

    upstream.responses["days"] = days
    upstream.responses["history"] = paged_history(
        [[track_item("yesterday", NOW.isoformat())]]
    )
    for offset, status in [(0, "pending"), (6, "ready"), (12, "ready")]:
        clock[0] = morning + offset * 3600
        sync.poll()
        assert client.get(TOP).json()["status"] == status
    assert client.get(TOP).json()["items"][0]["title"] == "Song"
    assert [name for name, _ in upstream.calls] == ["days", "days", "history", "days"]
    assert all(
        (p["from"], p["to"]) == ("2026-05-25", "2026-06-01")
        for name, p in upstream.calls
        if name == "days"
    )


def test_upgrade_removes_interval_and_preserves_queued_manual_work(api, upstream):
    client, db, sync, identity, clock = api
    bind(client)
    identity[0] = Session(2, "install", SHANGHAI.key, b"", True)
    upstream.responses["me"] = profile(user="u2")
    bind(client)
    sync.poll()
    db.execute("ALTER TABLE musicops_bindings DROP COLUMN last_scheduled_slot")
    db.execute(
        """UPDATE musicops_bindings SET last_requested_at=created_at,
                  next_attempt_at=last_success_at+1800 WHERE account_id=1"""
    )
    clock[0] += 60
    db.execute(
        "UPDATE musicops_bindings SET last_requested_at=?, next_attempt_at=? WHERE account_id=2",
        (clock[0], clock[0]),
    )
    initialize(sync.path)
    initialize(sync.path)
    assert [
        tuple(r)
        for r in db.execute(
            "SELECT last_requested_at, next_attempt_at FROM musicops_bindings ORDER BY account_id"
        )
    ] == [(None, None), (clock[0], clock[0])]


def test_top_history_unauthorized_stops_future_scheduled_requests(api, upstream):
    client, _, sync, _, clock = api
    upstream.responses["me"] = profile(str(NOW.date() - DAY))
    upstream.responses["history"] = 401
    bind(client)
    sync.poll()
    state = client.get(BIND).json()
    assert state["status"] == "reauth_required" and state["next_attempt_at"] is None
    upstream.calls.clear()
    clock[0] = next_morning() + 300
    sync.poll()
    assert not upstream.calls


def test_live_scheduler_bind_wakes_job(setup_api, upstream, monkeypatch):
    app, _, _, _ = setup_api
    finished = Event()
    drain = musicops_sync.MusicOpsSync._drain

    def signal(self):
        drain(self)
        finished.set()

    monkeypatch.setattr(musicops_sync.MusicOpsSync, "_drain", signal)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        assert bind(client).status_code == 200 and finished.wait(5)
        assert client.get(BIND).json()["backfill_done_through"] == str(NOW.date())
        metrics = client.get("/metrics").text
        assert 'activity_musicops_sync_total{result="success"} 1.0' in metrics
        assert TOKEN not in metrics and urlsplit(ORIGIN).hostname not in metrics


def test_atomic_batch_and_other_accounts_continue(api, upstream):
    client, db, sync, identity, clock = api
    yesterday = str(NOW.date() - DAY)
    upstream.responses["me"] = profile(yesterday)
    assert bind(client).status_code == 200
    identity[0] = Session(2, "install", SHANGHAI.key, b"", True)
    upstream.responses["me"] = profile(user="u2")
    assert bind(client).status_code == 200
    db.execute(
        """CREATE TRIGGER fail_second_day BEFORE INSERT ON musicops_listening_days
           WHEN NEW.account_id=1 AND NEW.day='2026-05-31'
           BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END"""
    )
    sync.poll()
    assert dict(
        db.execute("SELECT account_id, backfill_done_through FROM musicops_bindings")
    ) == {
        1: None,
        2: str(NOW.date()),
    }
    assert dict(
        db.execute(
            "SELECT account_id, count(*) FROM musicops_listening_days GROUP BY account_id"
        )
    ) == {2: 1}
    retry = db.execute(
        "SELECT next_attempt_at FROM musicops_bindings WHERE account_id=1"
    ).fetchone()[0]
    assert retry > clock[0]
    db.execute("DROP TRIGGER fail_second_day")
    clock[0] = retry
    upstream.responses["days"] = lambda params: day_payload(
        params, now=datetime.fromtimestamp(clock[0], SHANGHAI)
    )
    sync.poll()
    assert (
        db.execute(
            "SELECT count(*) FROM musicops_listening_days WHERE account_id=1"
        ).fetchone()[0]
        == 2
    )
    assert upstream.calls[-2][1]["from"] == yesterday


def test_resume_persisted_partial_backfill(api, upstream):
    client, db, sync, _, _ = api
    upstream.responses["me"] = profile("2026-05-01")
    bind(client)
    db.execute("UPDATE musicops_bindings SET backfill_done_through='2026-05-20'")
    sync.poll()
    assert upstream.calls[-2][1] == {
        "tz": SHANGHAI.key,
        "from": "2026-05-21",
        "to": "2026-05-31",
    }
    assert client.get(BIND).json()["backfill_done_through"] == "2026-05-31"


def test_stale_or_invalid_upstream_data_preserves_existing_days(api, upstream):
    client, db, sync, _, clock = api
    bind(client)
    sync.poll()
    snapshot = dict(db.execute("SELECT * FROM musicops_listening_days").fetchone())
    clock[0] += 2 * 86400
    # A day older than yesterday must already be settled.
    client.post(SYNC)
    sync.poll()
    assert (
        dict(db.execute("SELECT * FROM musicops_listening_days").fetchone()) == snapshot
    )
    assert (
        db.execute("SELECT last_error_code FROM musicops_bindings").fetchone()[0]
        == "UPSTREAM_UNAVAILABLE"
    )

    def invalid(params):
        payload = day_payload(params, datetime.fromtimestamp(clock[0], SHANGHAI))
        payload["days"].pop()
        return payload

    upstream.responses["days"] = invalid
    clock[0] = db.execute("SELECT next_attempt_at FROM musicops_bindings").fetchone()[0]
    sync.poll()
    assert [dict(r) for r in db.execute("SELECT * FROM musicops_listening_days")] == [
        snapshot
    ]


def test_history_rejects_malformed_track_or_page(api, upstream):
    client, _, _, _, _ = api
    bind(client)
    for bad in ("seconds", "pagination", "date"):
        page = history_payload()
        if bad == "seconds":
            page["items"][0]["track_duration_seconds"] = 86401
        elif bad == "pagination":
            page["pagination"]["has_more"] = True
        else:
            page["items"][0]["date"] = "2026-05-01"
        upstream.responses["history"] = page
        assert (
            client.get(HISTORY, params={"from": "2026-05-30", "limit": 1}).status_code
            == 503
        )


TOP = "/v1/musicops/top-tracks"
YESTERDAY = "2026-05-30"
AT_10 = "2026-05-30T10:00:00+08:00"
AT_20 = "2026-05-30T20:00:00+08:00"
AT_22 = "2026-05-30T22:00:00+08:00"


def zero_day_payload(params, now=NOW):
    start, end = (date.fromisoformat(params[k]) for k in ("from", "to"))
    days = [
        {
            "date": (start + timedelta(days=i)).isoformat(),
            "duration_seconds": 0,
            "play_count": 0,
            "updated_at": now.isoformat(),
            "finalized": start + timedelta(days=i) < now.date(),
        }
        for i in range((end - start).days + 1)
    ]
    return {
        "ok": True,
        "timezone": SHANGHAI.key,
        "from": str(start),
        "to": str(end),
        "days": days,
        "total_duration_seconds": 0,
        "total_play_count": 0,
    }


def artwork(key):
    return "/v1/media/artwork/" + key * 64 + ".jpg"


def sync_with_history(client, sync, upstream, pages, first="2020-01-01"):
    upstream.responses["me"] = profile(first)
    if pages is not None:
        upstream.responses["history"] = pages
    assert bind(client).status_code == 200
    sync.poll()


def test_top_tracks_pending_empty_and_no_upstream(api, upstream):
    client, _, sync, _, _ = api
    assert client.get(TOP).json()["detail"]["code"] == "MUSICOPS_NOT_BOUND"
    upstream.responses["me"] = profile("2020-01-01")
    assert bind(client).status_code == 200
    calls = len(upstream.calls)
    body = client.get(TOP).json()
    assert body["status"] == "pending" and body["items"] == []
    assert body["computed_at"] is None and body["date"] == YESTERDAY
    assert len(upstream.calls) == calls
    upstream.responses["days"] = zero_day_payload
    sync.poll()
    body = client.get(TOP).json()
    assert body["status"] == "ready" and body["items"] == []
    assert body["computed_at"] is not None and body["truncated"] is False
    assert "history" not in [name for name, _ in upstream.calls]


def test_top_tracks_groups_sorts_and_dedupes(api, upstream):
    client, db, sync, _, _ = api
    items = [
        track_item("a1", AT_10, title="Alpha", artist="Ann", artwork=artwork("a"),
                   played_seconds=100, track_duration_seconds=400),
        track_item("a2", AT_20, title="Alpha", artist="Ann", artwork=artwork("a"),
                   played_seconds=200, track_duration_seconds=400),
        track_item("a3", AT_22, title="Alpha", artist="Ann", artwork=artwork("a"),
                   played_seconds=300, track_duration_seconds=400),
        track_item("b1", AT_10, title="Beta", artist="Bob", artwork=artwork("b")),
        track_item("b2", AT_20, title="Beta", artist="Bob", artwork=artwork("b")),
        track_item("c1", AT_10, title="Gamma", artist="Cid", artwork=artwork("c")),
        track_item("d1", AT_10, title="Same", artist="One", artwork=None),
        track_item("d2", AT_20, title="Same", artist=" oNe ", artwork=None),
        track_item("e1", AT_10, title="Same", artist="Two", artwork=None),
    ]
    upstream.responses["history"] = paged_history([items])
    sync_with_history(client, sync, upstream, None)
    body = client.get(TOP).json()
    assert body["status"] == "ready" and body["truncated"] is False
    got = [(i["rank"], i["title"], i["artist"], i["play_count"], i["played_seconds"])
           for i in body["items"]]
    assert got == [
        (1, "Alpha", "Ann", 3, 600),
        (2, "Beta", "Bob", 2, 60),
        (3, "Same", " oNe ", 2, 60),
        (4, "Gamma", "Cid", 1, 30),
        (5, "Same", "Two", 1, 30),
    ]
    assert all(i["artwork_url"] is None for i in body["items"])
    rows = db.execute(
        "SELECT rank, track_key FROM musicops_top_tracks WHERE day=? ORDER BY rank",
        (YESTERDAY,),
    ).fetchall()
    assert len(rows) == 5 and rows[0]["track_key"] == "a" * 64


def test_top_tracks_sort_tie_breakers(api, upstream):
    client, _, sync, _, _ = api
    items = [
        track_item("t1", AT_10, title="Zulu", artwork=artwork("1"),
                   played_seconds=100, track_duration_seconds=200),
        track_item("t2", AT_10, title="Alpha", artwork=artwork("2"),
                   played_seconds=100, track_duration_seconds=200),
        track_item("t3", AT_10, title="Mid", artwork=artwork("3"),
                   played_seconds=50, track_duration_seconds=200),
        track_item("t4", "2026-05-30T09:00:00+08:00", title="Early", artwork=artwork("4"),
                   played_seconds=100, track_duration_seconds=200),
        track_item("t5", "2026-05-30T09:00:00+08:00", title="Early", artwork=artwork("4"),
                   played_seconds=100, track_duration_seconds=200),
    ]
    upstream.responses["history"] = paged_history([items])
    sync_with_history(client, sync, upstream, None)
    titles = [i["title"] for i in client.get(TOP).json()["items"]]
    # t1/t2 tie on count+seconds; t4/t5 group has count 2 -> rank 1.
    assert titles == ["Early", "Alpha", "Zulu", "Mid"]


def test_top_tracks_per_track_and_total_seconds_caps(api, upstream):
    client, _, sync, _, _ = api
    items = [
        track_item(f"cap{i}", AT_10, title="Cap", artwork=artwork("9"),
                   played_seconds=500, track_duration_seconds=60)
        for i in range(2)
    ]
    big = [
        track_item(f"big{i}", AT_10, title="Big", artwork=artwork("8"),
                   played_seconds=500, track_duration_seconds=600)
        for i in range(200)
    ]
    upstream.responses["history"] = paged_history([big, items])
    sync_with_history(client, sync, upstream, None)
    body = client.get(TOP).json()
    assert [(i["title"], i["play_count"], i["played_seconds"]) for i in body["items"]] == [
        ("Big", 200, 86400),
        ("Cap", 2, 120),
    ]


def test_top_tracks_pagination_and_truncation(api, upstream):
    client, db, sync, _, _ = api
    page1 = [track_item(f"p1-{i}", AT_10, artwork=artwork("1")) for i in range(200)]
    page2 = [track_item(f"p2-{i}", AT_10, artwork=artwork("2")) for i in range(50)]
    upstream.responses["history"] = paged_history([page1, page2])
    sync_with_history(client, sync, upstream, None)
    calls = [p for n, p in upstream.calls if n == "history"]
    assert [c.get("cursor") for c in calls] == [None, "1"]
    body = client.get(TOP).json()
    assert body["status"] == "ready" and body["truncated"] is False
    assert body["items"][0]["play_count"] == 200

    def endless(params):
        return {
            "ok": True,
            "timezone": SHANGHAI.key,
            "items": [
                track_item(
                    f"e{params.get('cursor', 'x')}-{i}",
                    AT_10,
                    artwork=artwork("7"),
                )
                for i in range(200)
            ],
            "pagination": {
                "limit": 200,
                "next_cursor": "c" + str(len(str(params.get("cursor", "")))),
                "has_more": True,
            },
        }

    db.execute("UPDATE musicops_top_tracks SET computed_at=0")
    upstream.responses["history"] = endless
    sync._store_top_tracks(
        db,
        db.execute("SELECT * FROM musicops_bindings").fetchone(),
        TOKEN,
        date.fromisoformat(YESTERDAY),
    )
    calls = [p for n, p in upstream.calls if n == "history"]
    assert len(calls) == 2 + 25
    body = client.get(TOP).json()
    assert body["truncated"] is True
    assert body["items"][0]["play_count"] == 5000


def test_top_tracks_page_failure_discards_and_retries(api, upstream):
    client, db, sync, _, _ = api
    page1 = [track_item(f"p1-{i}", AT_10, artwork=artwork("1")) for i in range(200)]
    last = [track_item("last", AT_10)]
    state = {"fail": True}
    pages = paged_history([page1, last])

    def flaky(params):
        if state["fail"] and params.get("cursor") is not None:
            return 503
        return pages(params)

    upstream.responses["history"] = flaky
    sync_with_history(client, sync, upstream, None)
    assert (
        db.execute(
            "SELECT count(*) FROM musicops_top_tracks WHERE day=?", (YESTERDAY,)
        ).fetchone()[0]
        == 0
    )
    state["fail"] = False
    sync._store_top_tracks(
        db,
        db.execute("SELECT * FROM musicops_bindings").fetchone(),
        TOKEN,
        date.fromisoformat(YESTERDAY),
    )
    assert (
        db.execute(
            "SELECT count(*) FROM musicops_top_tracks WHERE day=? AND rank>=1",
            (YESTERDAY,),
        ).fetchone()[0]
        == 2
    )


def test_top_tracks_binding_version_discard(api, upstream):
    client, db, sync, _, _ = api
    sync_with_history(client, sync, upstream, empty_history)
    stale = db.execute("SELECT * FROM musicops_bindings").fetchone()
    db.execute("UPDATE musicops_bindings SET binding_version=binding_version+1")
    db.execute(
        "UPDATE musicops_listening_days SET fetched_at=fetched_at+100 WHERE day=?",
        (YESTERDAY,),
    )
    upstream.responses["history"] = paged_history(
        [[track_item("v1", AT_10, artwork=artwork("6"))]]
    )
    sync._store_top_tracks(db, stale, TOKEN, date.fromisoformat(YESTERDAY))
    assert (
        db.execute(
            "SELECT count(*) FROM musicops_top_tracks WHERE day=? AND rank>=1",
            (YESTERDAY,),
        ).fetchone()[0]
        == 0
    )


def test_changed_binding_backfills_without_reusing_old_chart(api, upstream):
    client, _, sync, _, _ = api
    sync_with_history(client, sync, upstream, empty_history)
    assert client.get(TOP).json()["status"] == "ready"
    upstream.responses["me"] = profile(user="replacement")
    assert bind(client).json()["next_manual_sync_at"] is None
    sync.poll()
    assert upstream.calls[-1][0] == "days"
    assert client.get(TOP).json()["status"] == "pending"


def test_top_tracks_retention_unbind_and_reauth(api, upstream):
    client, db, sync, _, _ = api
    sync_with_history(client, sync, upstream, empty_history)
    db.execute(
        "INSERT INTO musicops_top_tracks (account_id, day, rank, computed_at)"
        " VALUES (1, '2026-05-22', 0, 0), (1, '2026-05-23', 0, 0)"
    )
    db.execute(
        "UPDATE musicops_listening_days SET fetched_at=fetched_at+1 WHERE day=?",
        (YESTERDAY,),
    )
    sync._store_top_tracks(
        db,
        db.execute("SELECT * FROM musicops_bindings").fetchone(),
        TOKEN,
        date.fromisoformat(YESTERDAY),
    )
    days = {r[0] for r in db.execute("SELECT DISTINCT day FROM musicops_top_tracks")}
    assert "2026-05-22" not in days and "2026-05-23" in days
    db.execute("UPDATE musicops_bindings SET status='reauth_required'")
    body = client.get(TOP).json()
    assert body["binding_status"] == "reauth_required" and body["status"] == "ready"
    assert client.delete(BIND).status_code == 204
    assert db.execute("SELECT count(*) FROM musicops_top_tracks").fetchone()[0] == 0


def test_top_tracks_date_validation(api, upstream):
    client, _, _, _, _ = api
    upstream.responses["me"] = profile()
    bind(client)
    for bad in ("2026-05-31", "2026-05-23", "2026-05-01", "20260530"):
        assert client.get(TOP, params={"date": bad}).status_code == 422, bad
    assert client.get(TOP, params={"date": "2026-05-24"}).status_code == 200
    assert client.get(TOP, params={"date": YESTERDAY}).json()["date"] == YESTERDAY


@pytest.mark.parametrize("clear", [False, True])
@pytest.mark.parametrize("change", [False, True])
def test_imported_history_policy(api, upstream, monkeypatch, clear, change):
    client, db, _, _, _ = api
    if clear:
        monkeypatch.setenv("ACTIVITY_MUSICOPS_CLEAR_ON_CHANGE", "1")
    else:
        monkeypatch.delenv("ACTIVITY_MUSICOPS_CLEAR_ON_CHANGE", raising=False)
    assert bind(client).is_success
    db.executemany(
        "INSERT INTO musicops_listening_days VALUES(1,?,60,1,?,'',1)",
        [("2026-01-01", 1), ("2026-01-02", 0)],
    )
    if change:
        upstream.responses["me"] = profile(user="replacement")
        assert bind(client).is_success
    else:
        assert client.delete(BIND).is_success
    rows = db.execute("SELECT finalized FROM musicops_listening_days ORDER BY day")
    assert [r[0] for r in rows] == ([1, 0] if not clear else [] if change else [1])


def test_zero_retry_after_does_not_spin(api, upstream):
    client, db, sync, _, clock = api
    assert bind(client).is_success
    upstream.responses["days"] = RateLimited(0)
    sync.poll()
    assert (
        db.execute("SELECT next_attempt_at FROM musicops_bindings").fetchone()[0]
        == clock[0] + 60
    )
    calls = len(upstream.calls)
    clock[0] += 59
    sync.poll()
    assert len(upstream.calls) == calls
