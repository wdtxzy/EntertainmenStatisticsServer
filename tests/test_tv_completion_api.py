import asyncio
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient

from activity_service import home_tv, notifications, tv_completion, tv_schedule
from activity_service.db import connect, initialize
from activity_service.emby_sync import load_cipher
from activity_service.main import create_app
from activity_service.repair_tv_completion import audit


def logged_client(tmp_path: Path, username: str = "completion-user"):
    path = tmp_path / f"{username}.sqlite3"
    initialize(path)
    client = TestClient(create_app(path), client=("127.0.0.1", 50000))
    user = {"username": username, "password": "completion-password-123"}
    assert client.post("/v1/auth/register", json=user).status_code == 201
    assert client.post(
        "/v1/auth/login", json={**user, "installation_id": "d9baf7b2-42f3-4d0f-9b38-2f0e4a1f7e6a"}
    ).status_code == 200
    return client, path


def configure(client, monkeypatch):
    monkeypatch.setattr(notifications, "send_telegram_message", lambda *args: None)
    response = client.put(
        "/v1/notifications/telegram",
        json={
            "bot_token": "123456789:abcdefghijklmnopqrst",
            "chat_id": "987654321",
            "send_test": False,
        },
    )
    assert response.status_code == 200


def insert_show(path, show_id="37344496", completed=0):
    database = connect(path)
    with database:
        database.execute(
            """
            INSERT INTO home_tv_shows
                (douban_id, title, poster_url, rating, episodes_info, completed,
                 episodes_count, completion_state)
            VALUES (?, '镀金时代 第四季', NULL, 8.4, '', ?, 8, ?)
            """,
            (show_id, completed, "completed" if completed else "unknown"),
        )
    database.close()


def test_subscription_requires_telegram_config(tmp_path):
    client, _path = logged_client(tmp_path)
    with client:
        response = client.put("/v1/home/tv-shows/37344496/subscription", json={})
        assert response.status_code == 409
        assert response.json()["detail"] == {
            "code": "telegram_not_configured",
            "message": "请先配置 Telegram 机器人凭证与个人 ID",
        }


def test_subscription_upsert_and_listing(tmp_path, monkeypatch):
    client, path = logged_client(tmp_path)
    with client:
        configure(client, monkeypatch)
        insert_show(path)
        response = client.put("/v1/home/tv-shows/37344496/subscription", json={})
        assert response.status_code == 200
        assert response.json() == {"douban_id": "37344496", "subscribed": True, "status": "pending"}
        assert client.put("/v1/home/tv-shows/37344496/subscription", json={}).status_code == 200
        body = client.get("/v1/home/tv-subscriptions").json()
        assert len(body["items"]) == 1
        assert body["items"][0]["status"] == "pending"
        assert body["items"][0]["episodes_count"] == 8


def test_subscription_completed_show_and_missing_title(tmp_path, monkeypatch):
    client, path = logged_client(tmp_path)
    with client:
        configure(client, monkeypatch)
        insert_show(path, show_id="1", completed=1)
        response = client.put("/v1/home/tv-shows/1/subscription", json={})
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "show_already_completed"
        response = client.put("/v1/home/tv-shows/2/subscription", json={})
        assert response.status_code == 404
        assert response.json()["detail"]["code"] == "show_not_found"
        response = client.put(
            "/v1/home/tv-shows/2/subscription", json={"title": "未知剧"}
        )
        assert response.status_code == 200


def test_unsubscribe_is_idempotent(tmp_path, monkeypatch):
    client, path = logged_client(tmp_path)
    with client:
        configure(client, monkeypatch)
        insert_show(path)
        assert client.put("/v1/home/tv-shows/37344496/subscription", json={}).status_code == 200
        assert client.delete("/v1/home/tv-shows/37344496/subscription").status_code == 204
        assert client.delete("/v1/home/tv-shows/37344496/subscription").status_code == 204
        assert client.get("/v1/home/tv-subscriptions").json()["items"] == []


def test_scan_notifies_pending_and_is_idempotent(monkeypatch, tmp_path):
    client, path = logged_client(tmp_path)
    sent = []
    monkeypatch.setattr(notifications, "send_telegram_message", lambda *args: sent.append(args))
    with client:
        configure(client, monkeypatch)
        insert_show(path, show_id="1")
        assert client.put("/v1/home/tv-shows/1/subscription", json={}).status_code == 200
    monkeypatch.setattr(
        tv_completion.source,
        "fetch_detail",
        lambda show_id: {"id": show_id, "title": "已完结剧", "episodes_info": "8集全", "episodes_count": 8, "is_released": True},
    )
    monkeypatch.setattr(tv_completion, "send_telegram_message", lambda *args: sent.append(args))
    cipher = load_cipher(path)
    tv_completion.scan_once(path, cipher)
    tv_completion.scan_once(path, cipher)
    database = connect(path)
    row = database.execute(
        "SELECT status, notified_at, last_error FROM tv_completion_subscriptions WHERE account_id = 1 AND douban_id = '1'"
    ).fetchone()
    database.close()
    assert row["status"] == "notified"
    assert row["notified_at"] is not None
    assert row["last_error"] is None
    assert len(sent) == 1


def test_scan_keeps_subscription_when_telegram_fails(monkeypatch, tmp_path):
    client, path = logged_client(tmp_path)
    with client:
        configure(client, monkeypatch)
        insert_show(path, show_id="2")
        assert client.put("/v1/home/tv-shows/2/subscription", json={}).status_code == 200
    monkeypatch.setattr(
        tv_completion.source,
        "fetch_detail",
        lambda show_id: {"id": show_id, "title": "已完结剧", "episodes_info": "8集全", "episodes_count": 8, "is_released": True},
    )
    monkeypatch.setattr(
        tv_completion,
        "send_telegram_message",
        lambda *args: (_ for _ in ()).throw(
            notifications.TelegramFailure(503, "telegram_unavailable", "暂时无法连接 Telegram 服务，请稍后重试")
        ),
    )
    cipher = load_cipher(path)
    tv_completion.scan_once(path, cipher)
    database = connect(path)
    row = database.execute(
        "SELECT status, last_error, notification_claimed_at FROM tv_completion_subscriptions WHERE douban_id = '2'"
    ).fetchone()
    database.close()
    assert row["status"] == "pending"
    assert row["last_error"] == "暂时无法连接 Telegram 服务，请稍后重试"
    assert row["notification_claimed_at"] is None


def test_scan_notifies_lower_ranks_before_and_after_refresh(tmp_path, monkeypatch):
    client, path = logged_client(tmp_path)
    cipher = load_cipher(path)
    monkeypatch.delenv("ACTIVITY_HOME_TV_PER_CATEGORY", raising=False)
    requests = []
    sent = []

    def detail(show_id):
        requests.append(show_id)
        return {"id": show_id, "title": f"剧 {show_id}", "episodes_info": "8集全"}

    def chart(name):
        if name != "tv_domestic":
            return []
        return [
            {
                "id": str(i),
                "title": f"剧 {i}",
                "episodes_info": "全8集",
                "episodes_count": 8,
            }
            for i in range(101, 111)
        ] + [{"id": "1", "title": "跌至第十一名"}]

    monkeypatch.setattr(tv_completion.source, "fetch_detail", detail)
    monkeypatch.setattr(tv_completion.source, "fetch_chart", chart)
    monkeypatch.setattr(tv_schedule, "fetch_schedule", lambda *_: None)
    monkeypatch.setattr(
        tv_completion, "send_telegram_message", lambda *args: sent.append(args[-1])
    )
    with client, closing(connect(path)) as db:
        configure(client, monkeypatch)
        for rank in (1, 11, 20):
            insert_show(path, str(rank))
            db.execute(
                "INSERT INTO home_tv_charts VALUES ('domestic', ?, ?, 1)",
                (str(rank), rank),
            )
            assert (
                client.put(
                    f"/v1/home/tv-shows/{rank}/subscription", json={}
                ).status_code
                == 200
            )

        # A legacy snapshot still marks all three as in the chart.
        assert tv_completion.scan_once(path, cipher, current_only=True)
        assert not requests and not sent
        assert tv_completion.scan_once(path, cipher)
        assert requests == ["11", "20"] and len(sent) == 2
        visible = client.get("/v1/home/tv-shows").json()["categories"][0]["items"]
        assert [(show["douban_id"], show["subscribed"]) for show in visible] == [
            ("1", True)
        ]

        assert home_tv.refresh(path, "", datetime.now(UTC), Event())
        assert tv_completion.scan_once(path, cipher, current_only=True)
        assert requests == ["11", "20"] and len(sent) == 2
        assert tv_completion.scan_once(path, cipher)
        assert tv_completion.scan_once(path, cipher)
        assert requests == ["11", "20", "1"]
        assert [text.splitlines()[-1] for text in sent] == [
            tv_completion.source.douban_url(i) for i in requests
        ]
        subscriptions = client.get("/v1/home/tv-subscriptions").json()["items"]
        assert len(subscriptions) == 3 and all(
            s["status"] == "notified" for s in subscriptions
        )
        visible = client.get("/v1/home/tv-shows").json()["categories"][0]["items"]
        assert [show["douban_id"] for show in visible] == [
            str(i) for i in range(101, 111)
        ]


def test_scan_reuses_current_snapshot_and_preserves_historical_checks(tmp_path, monkeypatch):
    client, path = logged_client(tmp_path)
    with client:
        configure(client, monkeypatch)
        for show_id in ("1", "2"):
            insert_show(path, show_id)
            assert client.put(f"/v1/home/tv-shows/{show_id}/subscription", json={}).status_code == 200
    with closing(connect(path)) as db:
        db.execute("INSERT INTO home_tv_charts VALUES ('domestic','1',1,1)")
        db.execute("UPDATE home_tv_shows SET external_show_id='75' WHERE douban_id='2'")
    requests = []
    sent = []

    def detail(show_id):
        assert show_id == "2"
        requests.append(show_id)
        return {"id": show_id, "title": "历史剧", "episodes_count": 1}

    def maze(show_id):
        assert show_id == "75"
        requests.append(show_id)
        return {"id": 75, "_embedded": {"episodes": [
            {"season": 1, "number": 1, "airdate": "2026-12-21"}
        ]}}

    monkeypatch.setattr(tv_completion.source, "fetch_detail", detail)
    monkeypatch.setattr(tv_completion.source, "tvmaze_show", maze)
    monkeypatch.setattr(tv_completion.source, "search_tvmaze", lambda term: requests.append(term))
    monkeypatch.setattr(tv_completion, "send_telegram_message", lambda *args: sent.append(args))
    cipher = load_cipher(path)
    now = datetime(2026, 12, 20, 16, 1, tzinfo=UTC)
    assert tv_completion.scan_once(path, cipher, now, current_only=True)
    assert requests == [] and sent == []
    assert tv_completion.scan_once(path, cipher, now)
    assert requests == ["2", "75"] and len(sent) == 1
    with closing(connect(path)) as db:
        db.execute("UPDATE home_tv_shows SET completed=1, newly_completed_week='2026-12-13' WHERE douban_id='1'")
    assert tv_completion.scan_once(path, cipher, now, current_only=True)
    assert tv_completion.scan_once(path, cipher, now)
    assert requests == ["2", "75"] and len(sent) == 2
    with closing(connect(path)) as db:
        assert db.execute("SELECT newly_completed_week FROM home_tv_shows WHERE douban_id='1'").fetchone()[0] == "2026-12-13"


def test_stale_tvmaze_is_rechecked_before_push_and_during_refresh(
    tmp_path, monkeypatch
):
    client, path = logged_client(tmp_path)
    item = {"id": "1", "title": "周播", "episodes_info": "更新至5集"}
    monkeypatch.setattr(tv_completion.source, "fetch_detail", lambda *_: item)
    monkeypatch.setattr(tv_completion.source, "fetch_chart", lambda *_: [item])
    monkeypatch.setattr(tv_schedule, "fetch_schedule", lambda *_: None)
    monkeypatch.setattr(
        tv_completion.source,
        "tvmaze_show",
        lambda *_: {
            "_embedded": {"episodes": [{"season": 1, "number": 1, "airdate": ""}]}
        },
    )
    monkeypatch.setattr(
        tv_completion, "send_telegram_message", lambda *_: pytest.fail()
    )
    with client, closing(connect(path)) as db:
        configure(client, monkeypatch)
        insert_show(path, "1")
        assert client.put("/v1/home/tv-shows/1/subscription").is_success
        for action in ("scan", "refresh", "audit"):
            db.execute("""UPDATE home_tv_shows SET completed=1,completion_source='tvmaze',
                          external_show_id='1',newly_completed_week='old'""")
            if action == "scan":
                assert tv_completion.scan_once(path, load_cipher(path))
            elif action == "refresh":
                assert home_tv.refresh(path, "", datetime.now(UTC), Event())
            else:
                assert audit(path) == 1
                assert db.execute("SELECT completed FROM home_tv_shows").fetchone()[0]
                with pytest.raises(ValueError):
                    audit(path, apply=True)
                audit(
                    path,
                    title=db.execute("SELECT title FROM home_tv_shows").fetchone()[0],
                    apply=True,
                )
            assert tuple(
                db.execute(
                    "SELECT completed,newly_completed_week FROM home_tv_shows"
                ).fetchone()
            ) == (0, None)
            assert (
                db.execute("SELECT status FROM tv_completion_subscriptions").fetchone()[
                    0
                ]
                == "pending"
            )


def test_permanent_failure_isolated_and_scheduler_stays_ready(tmp_path, monkeypatch):
    client, path = logged_client(tmp_path)
    sent = []
    stop = Event()
    delays = []

    async def sleep(seconds):
        delays.append(seconds)
        stop.set()

    def blocked(*args):
        sent.append(True)
        raise notifications.TelegramFailure(403, "bot_not_started", "blocked")

    monkeypatch.setattr(tv_completion, "send_telegram_message", blocked)
    from types import SimpleNamespace

    monkeypatch.setattr(
        tv_completion,
        "asyncio",
        SimpleNamespace(sleep=sleep, to_thread=asyncio.to_thread),
    )
    with client, closing(connect(path)) as db:
        client.app.state.enabled_jobs = ["completion"]
        configure(client, monkeypatch)
        for key in ("1", "2"):
            insert_show(path, key)
            assert client.put(f"/v1/home/tv-shows/{key}/subscription").is_success
        db.execute("UPDATE home_tv_shows SET completed=1")
        cipher = load_cipher(path)
        asyncio.run(tv_completion.run_completion_scheduler(path, cipher, stop))
        assert delays == [43200]
        assert client.get("/readyz").status_code == 200
        assert tv_completion.scan_once(path, cipher)
        assert len(sent) == 1
        configure(client, monkeypatch)
        assert tv_completion.scan_once(path, cipher)
        assert len(sent) == 2


def test_local_subscription_limits_and_cached_notification(tmp_path, monkeypatch):
    client, path = logged_client(tmp_path)
    sent = []
    monkeypatch.setattr(
        tv_completion, "send_telegram_message", lambda *args: sent.append(args[-1])
    )
    with client, closing(connect(path)) as db:
        configure(client, monkeypatch)
        url = "/v1/home/tv-shows/1/subscription"
        for payload in (
            {"title": "x" * 257},
            {"poster_url": "https://example.org/" + "a" * 2048},
            {"poster_url": "http://example.org"},
            {"poster_url": "https:///empty"},
        ):
            assert client.put(url, json=payload).status_code == 422
        prefix = "https://example.org/"
        payload = {
            "title": "x" * 256,
            "poster_url": prefix + "a" * (2048 - len(prefix)),
        }
        assert client.put(url, json=payload).is_success
        db.executemany(
            """INSERT INTO tv_completion_subscriptions
                         (account_id,douban_id,title,status,created_at,updated_at)
                         VALUES(1,?,'test','pending','','')""",
            [(str(n),) for n in range(2, 101)],
        )
        assert client.put(url, json=payload).is_success
        extra = "/v1/home/tv-shows/101/subscription"
        assert (
            client.put(extra, json=payload).json()["detail"]["code"]
            == "subscription_limit_reached"
        )
        assert client.delete(url).is_success
        insert_show(path, "101")
        assert client.put(extra).is_success
        db.execute("INSERT INTO home_tv_charts VALUES ('domestic','101',1,1)")
        db.execute("UPDATE home_tv_shows SET completed=1")
        assert tv_completion.scan_once(path, load_cipher(path), current_only=True)
        assert len(sent) == 1 and "共 8 集 · 豆瓣评分 8.4" in sent[0]


def test_audit_reports_incomplete_evidence_and_requires_exact_title(
    tmp_path, monkeypatch, capsys
):
    import sys

    from activity_service.repair_tv_completion import main

    path = tmp_path / "repair.sqlite3"
    initialize(path)
    monkeypatch.setenv("ACTIVITY_DB_PATH", str(path))
    monkeypatch.setattr(sys, "argv", ["repair", "--dry-run"])
    with closing(connect(path)) as db:
        insert_show(path, "1", completed=1)
        db.execute("""UPDATE home_tv_shows SET title='待核对',completion_source='tvmaze',
                      ptgen_json=json_object('episodes',9)""")
        db.execute("INSERT INTO home_tv_seasons VALUES('1',1,1,1,NULL,NULL,1,7,NULL)")
        db.execute("""INSERT INTO home_tv_episodes
                      VALUES ('1',1,1,1,NULL,NULL,NULL,NULL,'unknown','tvmaze','')""")
        main()
        output = capsys.readouterr().out
        assert all(
            reason in output
            for reason in (
                "待核对",
                "日期待定",
                "订购集数冲突",
                "元数据 9",
                "只读核对 1",
            )
        )
        db.execute("UPDATE home_tv_episodes SET source_air_date='2020-01-01'")
        main()
        assert "集号或数量不符" in capsys.readouterr().out
        monkeypatch.setattr(sys, "argv", ["repair", "--apply", "--title", "不匹配"])
        with pytest.raises(SystemExit):
            main()
        assert db.execute("SELECT completed FROM home_tv_shows").fetchone()[0] == 1
        monkeypatch.setattr(sys, "argv", ["repair", "--apply", "--title", "待核对"])
        main()
        assert db.execute("SELECT completed FROM home_tv_shows").fetchone()[0] == 0


def test_show_provider_and_transient_delivery_failures_do_not_rerun_batch(
    tmp_path, monkeypatch
):
    from datetime import timedelta

    client, path = logged_client(tmp_path)
    now = datetime.now(UTC)
    deliveries = []

    def unavailable(*args):
        raise tv_completion.source.ProviderError("Douban", 503)

    def transient(*args):
        deliveries.append(1)
        raise notifications.TelegramFailure(429, "telegram_rate_limited", "busy")

    monkeypatch.setattr(tv_completion.source, "fetch_detail", unavailable)
    monkeypatch.setattr(tv_completion, "send_telegram_message", transient)
    with client, closing(connect(path)) as db:
        configure(client, monkeypatch)
        for key in ("1", "2"):
            insert_show(path, key)
            assert client.put(f"/v1/home/tv-shows/{key}/subscription").is_success
        db.execute("UPDATE home_tv_shows SET completed=1 WHERE douban_id='2'")
        cipher = load_cipher(path)
        for hours, count in [(0, 1), (1, 1), (12, 2), (24, 2), (36, 3)]:
            assert tv_completion.scan_once(path, cipher, now + timedelta(hours=hours))
            assert len(deliveries) == count
        assert client.delete("/v1/notifications/telegram").is_success
        assert tv_completion.scan_once(path, cipher, now + timedelta(days=7))
        assert (
            db.execute(
                "SELECT last_error FROM tv_completion_subscriptions WHERE douban_id='2'"
            ).fetchone()[0]
            == "telegram_not_configured"
        )


def test_scheduler_retries_global_errors_in_fifteen_minutes(tmp_path, monkeypatch):
    stop = Event()
    delays = []

    def failed(*a, **kw):
        raise OSError()

    async def sleep(seconds):
        delays.append(seconds)
        stop.set()

    monkeypatch.setattr(tv_completion, "run_job", failed)
    from types import SimpleNamespace

    monkeypatch.setattr(
        tv_completion,
        "asyncio",
        SimpleNamespace(sleep=sleep, to_thread=asyncio.to_thread),
    )
    asyncio.run(
        tv_completion.run_completion_scheduler(tmp_path / "test.db", None, stop)
    )
    assert delays == [900]
