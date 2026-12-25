from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from activity_service import notifications
from activity_service.db import connect, initialize
from activity_service.main import create_app


def logged_client(tmp_path: Path):
    path = tmp_path / "activity.sqlite3"
    initialize(path)
    client = TestClient(create_app(path))
    user = {"username": "notify-user", "password": "notify-password-123"}
    assert client.post("/v1/auth/register", json=user).status_code == 201
    assert client.post(
        "/v1/auth/login",
        json={**user, "installation_id": "e8a908eb-893a-4ac5-8e5f-6229138ea11b"},
    ).status_code == 200
    return client


def test_get_unconfigured_status(tmp_path):
    with logged_client(tmp_path) as client:
        assert client.get("/v1/notifications/telegram").json() == {
            "configured": False,
            "bot_id": None,
            "masked_token": None,
            "chat_id": None,
            "status": "unconfigured",
            "verified_at": None,
            "last_push_at": None,
            "last_error": None,
        }


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"bot_token": "123456789", "chat_id": "987654321"}, "invalid_bot_token"),
        ({"bot_token": "123456789:abcdefghijklmnopqrst", "chat_id": "@user"}, "invalid_chat_id"),
        ({"bot_token": "123456789:abcdefghijklmnopqrst", "chat_id": "000000000"}, "invalid_chat_id"),
    ],
)
def test_token_and_chat_id_validation(tmp_path, payload, code):
    with logged_client(tmp_path) as client:
        response = client.put("/v1/notifications/telegram", json=payload)
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == code


def test_put_sends_before_encrypted_save_and_masks(monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(notifications, "send_telegram_message", lambda *args: sent.append(args))
    path = tmp_path / "activity.sqlite3"
    initialize(path)
    with logged_client(tmp_path) as client:
        response = client.put(
            "/v1/notifications/telegram",
            json={"bot_token": "123456789:abcdefghijklmnopqrst", "chat_id": "987654321"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["masked_token"] == "123456789:••••••••"
        assert body["status"] == "active"
        assert sent == [
            (
                "123456789:abcdefghijklmnopqrst",
                "987654321",
                notifications.TEST_MESSAGE,
            )
        ]
    row = connect(path).execute("SELECT encrypted_bot_token, masked_token FROM telegram_notify_configs").fetchone()
    assert row["encrypted_bot_token"] != b"123456789:abcdefghijklmnopqrst"
    assert row["masked_token"] == "123456789:••••••••"


def test_chat_id_only_update_reuses_saved_token(monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(notifications, "send_telegram_message", lambda *args: sent.append(args))
    with logged_client(tmp_path) as client:
        assert client.put(
            "/v1/notifications/telegram",
            json={"bot_token": "123456789:abcdefghijklmnopqrst", "chat_id": "987654321"},
        ).status_code == 200
        response = client.put(
            "/v1/notifications/telegram",
            json={"bot_token": "", "chat_id": "987654322"},
        )
        assert response.status_code == 200
        assert response.json()["chat_id"] == "987654322"
    assert sent[-1][:2] == ("123456789:abcdefghijklmnopqrst", "987654322")


def test_put_failure_does_not_replace_existing_config(monkeypatch, tmp_path):
    monkeypatch.setattr(notifications, "send_telegram_message", lambda *args: None)
    with logged_client(tmp_path) as client:
        assert client.put(
            "/v1/notifications/telegram",
            json={"bot_token": "123456789:abcdefghijklmnopqrst", "chat_id": "987654321"},
        ).status_code == 200

        def fail(*_args):
            raise notifications.TelegramFailure(403, "bot_not_started", "请先 Start")

        monkeypatch.setattr(notifications, "send_telegram_message", fail)
        response = client.put(
            "/v1/notifications/telegram",
            json={"bot_token": "222222222:abcdefghijklmnopqrst", "chat_id": "987654322"},
        )
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "bot_not_started"
        assert client.get("/v1/notifications/telegram").json()["bot_id"] == "123456789"


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (notifications.TelegramFailure(401, "invalid_bot_token", "x"), 422, "invalid_bot_token"),
        (notifications.TelegramFailure(403, "bot_not_started", "x"), 422, "bot_not_started"),
        (notifications.TelegramFailure(400, "invalid_chat_id", "x"), 422, "invalid_chat_id"),
        (notifications.TelegramFailure(429, "telegram_rate_limited", "x"), 429, "telegram_rate_limited"),
        (notifications.TelegramFailure(503, "telegram_unavailable", "x"), 502, "telegram_unavailable"),
    ],
)
def test_failure_mapping(error, status, code):
    exception = notifications.failure_http_exception(error)
    assert exception.status_code == status
    assert exception.detail["code"] == code


def test_test_endpoint_requires_configuration_and_updates_last_push(monkeypatch, tmp_path):
    monkeypatch.setattr(notifications, "send_telegram_message", lambda *args: None)
    with logged_client(tmp_path) as client:
        response = client.post("/v1/notifications/telegram/test")
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "telegram_not_configured"
        assert client.put(
            "/v1/notifications/telegram",
            json={"bot_token": "123456789:abcdefghijklmnopqrst", "chat_id": "987654321", "send_test": False},
        ).status_code == 200
        response = client.post("/v1/notifications/telegram/test")
        assert response.status_code == 200
        assert response.json()["last_push_at"] is not None


def test_test_endpoint_records_safe_error(monkeypatch, tmp_path):
    monkeypatch.setattr(notifications, "send_telegram_message", lambda *args: None)
    with logged_client(tmp_path) as client:
        assert client.put(
            "/v1/notifications/telegram",
            json={"bot_token": "123456789:abcdefghijklmnopqrst", "chat_id": "987654321", "send_test": False},
        ).status_code == 200
        monkeypatch.setattr(
            notifications,
            "send_telegram_message",
            lambda *args: (_ for _ in ()).throw(
                notifications.TelegramFailure(401, "invalid_bot_token", "机器人 Token 无效")
            ),
        )
        response = client.post("/v1/notifications/telegram/test")
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "invalid_bot_token"
        assert "abcdefghijklmnopqrst" not in client.get("/v1/notifications/telegram").text


def test_delete_keeps_subscription_table(monkeypatch, tmp_path):
    monkeypatch.setattr(notifications, "send_telegram_message", lambda *args: None)
    with logged_client(tmp_path) as client:
        assert client.put(
            "/v1/notifications/telegram",
            json={"bot_token": "123456789:abcdefghijklmnopqrst", "chat_id": "987654321", "send_test": False},
        ).status_code == 200
        assert client.delete("/v1/notifications/telegram").status_code == 204
        assert client.get("/v1/notifications/telegram").json()["status"] == "unconfigured"


@pytest.mark.parametrize(
    "status,description,code",
    [
        (401, "", "invalid_bot_token"),
        (403, "", "bot_not_started"),
        (400, "chat not found", "bot_not_started"),
        (400, "", "invalid_chat_id"),
        (429, "", "telegram_rate_limited"),
        (503, "", "telegram_unavailable"),
    ],
)
def test_telegram_failure_classification(monkeypatch, status, description, code):
    def fail(*args, **kwargs):
        raise notifications.http_client.ExternalError(
            "http_status", status=status, description=description
        )

    monkeypatch.setattr(notifications.http_client, "request_json", fail)
    with pytest.raises(notifications.TelegramFailure) as caught:
        notifications.send_telegram_message("", "", "")
    assert caught.value.code == code
