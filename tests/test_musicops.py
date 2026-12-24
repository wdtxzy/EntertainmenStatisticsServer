import asyncio
import json
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta
from io import BytesIO
from threading import Event
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from prometheus_client import generate_latest

from activity_service import config, http_client, musicops, musicops_sync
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


@pytest.fixture
def upstream(tmp_path, monkeypatch):
    monkeypatch.setenv("ACTIVITY_CONFIG_PATH", str(tmp_path / "config.toml"))
    monkeypatch.setenv("MUSICOPS_BASE_URL", ORIGIN)
    monkeypatch.setenv("MUSICOPS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("MUSICOPS_SYNC_INTERVAL_SECONDS", raising=False)
    fake = Upstream()
    fake.responses.update(me=profile(), days=day_payload)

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
    assert cfg.origin == ORIGIN and cfg.interval == 1800 and ORIGIN not in repr(cfg)
    monkeypatch.setenv("MUSICOPS_SYNC_INTERVAL_SECONDS", "123")
    assert config.load_musicops().interval == 123
    monkeypatch.setenv("MUSICOPS_SYNC_INTERVAL_SECONDS", "0")
    with pytest.raises(config.ConfigurationError):
        config.load_musicops()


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
    app, db, identity, clock = setup_api
    with TestClient(app) as client:
        yield client, db, app.state.musicops, identity, clock


def bind(client):
    return client.put(BIND, json={"token": TOKEN})


def test_authentication_and_disabled_config(upstream, setup_api, monkeypatch):
    app, _, identity, _ = setup_api
    monkeypatch.delenv("MUSICOPS_ENCRYPTION_KEY")
    with TestClient(app) as client:
        assert app.state.musicops is None
        assert bind(client).json()["detail"]["code"] == "MUSICOPS_DISABLED"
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
    assert client.post(SYNC).status_code == 202
    assert sync.poll() == 60
    clock[0] += 120
    for _ in range(2):
        assert client.post(SYNC).status_code == 202
    sync.poll()
    assert upstream.calls[-1] == (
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
    assert len(upstream.calls) == 3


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


def test_live_scheduler_bind_wakes_job(setup_api, upstream, monkeypatch):
    app, _, _, _ = setup_api
    finished = Event()
    drain = musicops_sync.MusicOpsSync._drain

    def signal(self):
        drain(self)
        finished.set()

    monkeypatch.setattr(musicops_sync.MusicOpsSync, "_drain", signal)
    with TestClient(app) as client:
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
    assert upstream.calls[-1][1]["from"] == yesterday


def test_resume_persisted_partial_backfill(api, upstream):
    client, db, sync, _, _ = api
    upstream.responses["me"] = profile("2026-05-01")
    bind(client)
    db.execute("UPDATE musicops_bindings SET backfill_done_through='2026-05-20'")
    sync.poll()
    assert upstream.calls[-1][1] == {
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
    clock[0] += 1800
    # Last night's "today" record is no longer a valid settled snapshot.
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
    clock[0] += 1800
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
