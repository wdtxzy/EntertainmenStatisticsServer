from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from activity_service import notifications, tv_completion
from activity_service.db import connect, initialize
from activity_service.emby_sync import load_cipher
from activity_service.main import create_app


def logged_client(tmp_path: Path, username: str = "completion-user"):
    path = tmp_path / f"{username}.sqlite3"
    initialize(path)
    client = TestClient(create_app(path))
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
