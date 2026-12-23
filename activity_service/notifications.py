import json
import logging
import re
from datetime import UTC, datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, HTTPException, Request as FastAPIRequest, Response
from pydantic import BaseModel, ConfigDict, Field

from .auth import CurrentSession, NoRedirect
from .db import Database

log = logging.getLogger("uvicorn.error.activity")
from .observability import ObservedRoute

router = APIRouter(route_class=ObservedRoute, prefix="/v1/notifications", tags=["notifications"])
BOT_TOKEN = re.compile(r"^(\d{5,15}):([A-Za-z0-9_-]{20,})$")
CHAT_ID = re.compile(r"^-?[1-9]\d{4,19}$")
TELEGRAM_ROOT = "https://api.telegram.org/bot"
TEST_MESSAGE = "✅ 宇宙统计完结推送已连接，剧集完结后将通过此机器人通知你。"


class TelegramConfigStatus(BaseModel):
    configured: bool
    bot_id: str | None = None
    masked_token: str | None = None
    chat_id: str | None = None
    status: str
    verified_at: str | None = None
    last_push_at: str | None = None
    last_error: str | None = None


class TelegramConfigPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bot_token: str | None = None
    chat_id: str
    send_test: bool = True


class TelegramFailure(RuntimeError):
    def __init__(self, status: int | None, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def masked_token(token: str) -> tuple[str, str]:
    match = BOT_TOKEN.fullmatch(token)
    if match is None:
        raise ValueError("invalid token")
    prefix = match[1]
    return prefix, f"{prefix}:••••••••"


def validate_bot_token(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    value = value.strip()
    if BOT_TOKEN.fullmatch(value) is None:
        raise HTTPException(
            422,
            {
                "code": "invalid_bot_token",
                "message": "请填写从 @BotFather 获取的完整机器人 Token，格式如 123456789:ABC...",
            },
        )
    return value


def validate_chat_id(value: str) -> str:
    value = value.strip()
    if CHAT_ID.fullmatch(value) is None:
        raise HTTPException(
            422,
            {
                "code": "invalid_chat_id",
                "message": "个人 ID（Chat ID）需填写纯数字（如 123456789），不能填 @用户名",
            },
        )
    return value


def _failure_from_status(status: int | None, description: str = "") -> TelegramFailure:
    lowered = description.casefold()
    if status == 401:
        return TelegramFailure(401, "invalid_bot_token", "机器人 Token 无效，请核对从 @BotFather 复制的完整 Token")
    if status == 429:
        return TelegramFailure(429, "telegram_rate_limited", "Telegram 请求过于频繁，请稍后再试")
    if status == 403 or (status == 400 and any(marker in lowered for marker in ("chat not found", "blocked", "initiate conversation"))):
        return TelegramFailure(
            status,
            "bot_not_started",
            "机器人无法向该个人 ID 发消息：请先在 Telegram 打开你的机器人点击「开始（Start）」，并核对纯数字 Chat ID",
        )
    if status == 400:
        return TelegramFailure(400, "invalid_chat_id", "Telegram 拒绝了该 Chat ID，请确认填写的是纯数字个人 ID")
    return TelegramFailure(status, "telegram_unavailable", "暂时无法连接 Telegram 服务，请稍后重试")


def send_telegram_message(token: str, chat_id: str, text: str) -> None:
    request = Request(
        f"{TELEGRAM_ROOT}{token}/sendMessage",
        data=json.dumps({"chat_id": chat_id, "text": text}, ensure_ascii=False).encode("utf-8"),
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            body = response.read(512_001)
            if len(body) > 512_000:
                raise TelegramFailure(None, "telegram_unavailable", "暂时无法连接 Telegram 服务，请稍后重试")
            status = response.status
    except HTTPError as exc:
        try:
            raw = exc.read(64_001)
            body = json.loads(raw) if raw else {}
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            body = {}
        finally:
            exc.close()
        description = body.get("description", "") if isinstance(body, dict) else ""
        raise _failure_from_status(exc.code, str(description)) from None
    except (TimeoutError, URLError, OSError):
        raise TelegramFailure(None, "telegram_unavailable", "暂时无法连接 Telegram 服务，请稍后重试") from None
    try:
        body = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise TelegramFailure(status, "telegram_unavailable", "暂时无法连接 Telegram 服务，请稍后重试") from None
    if status != 200 or not isinstance(body, dict) or body.get("ok") is not True:
        description = body.get("description", "") if isinstance(body, dict) else ""
        error_status = body.get("error_code") if isinstance(body, dict) else None
        if type(error_status) is not int:
            error_status = status
        raise _failure_from_status(error_status, str(description))


def failure_http_exception(error: TelegramFailure) -> HTTPException:
    status = 429 if error.code == "telegram_rate_limited" else 422 if error.code in {
        "invalid_bot_token", "bot_not_started", "invalid_chat_id"
    } else 502
    return HTTPException(status, {"code": error.code, "message": error.message})


def _status(row) -> TelegramConfigStatus:
    if row is None:
        return TelegramConfigStatus(configured=False, status="unconfigured")
    return TelegramConfigStatus(
        configured=True,
        bot_id=row["bot_id_prefix"],
        masked_token=row["masked_token"],
        chat_id=row["chat_id"],
        status="error" if row["last_error"] else "active",
        verified_at=row["verified_at"],
        last_push_at=row["last_push_at"],
        last_error=row["last_error"],
    )


def _cipher(request: FastAPIRequest):
    cipher = request.app.state.emby_sync_cipher
    if cipher is None:
        raise HTTPException(503, {"code": "telegram_unavailable", "message": "暂时无法连接 Telegram 服务，请稍后重试"})
    return cipher


@router.get("/telegram", response_model=TelegramConfigStatus)
def telegram_status(session: CurrentSession, database: Database) -> TelegramConfigStatus:
    row = database.execute(
        "SELECT bot_id_prefix, masked_token, chat_id, verified_at, last_push_at, last_error "
        "FROM telegram_notify_configs WHERE account_id = ?", (session.user_id,)
    ).fetchone()
    return _status(row)


@router.put("/telegram", response_model=TelegramConfigStatus)
def upsert_telegram(
    payload: TelegramConfigPayload,
    request: FastAPIRequest,
    session: CurrentSession,
    database: Database,
) -> TelegramConfigStatus:
    token = validate_bot_token(payload.bot_token)
    chat_id = validate_chat_id(payload.chat_id)
    existing = database.execute(
        "SELECT encrypted_bot_token FROM telegram_notify_configs WHERE account_id = ?", (session.user_id,)
    ).fetchone()
    cipher = _cipher(request)
    if token is None:
        if existing is None:
            raise HTTPException(
                422,
                {"code": "invalid_bot_token", "message": "请填写从 @BotFather 获取的完整机器人 Token，格式如 123456789:ABC..."},
            )
        try:
            token = cipher.decrypt(existing["encrypted_bot_token"]).decode("utf-8")
        except (InvalidToken, UnicodeDecodeError):
            raise HTTPException(503, {"code": "telegram_unavailable", "message": "暂时无法连接 Telegram 服务，请稍后重试"}) from None
    prefix, masked = masked_token(token)
    verified = None
    pushed = None
    if payload.send_test:
        try:
            send_telegram_message(token, chat_id, TEST_MESSAGE)
        except TelegramFailure as error:
            raise failure_http_exception(error) from None
        verified = pushed = utc_now()
    now = utc_now()
    database.execute("BEGIN IMMEDIATE")
    with database:
        database.execute(
            """
            INSERT INTO telegram_notify_configs
                (account_id, encrypted_bot_token, bot_id_prefix, masked_token, chat_id,
                 verified_at, last_push_at, last_error, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)
            ON CONFLICT (account_id) DO UPDATE SET
                encrypted_bot_token = excluded.encrypted_bot_token,
                bot_id_prefix = excluded.bot_id_prefix,
                masked_token = excluded.masked_token,
                chat_id = excluded.chat_id,
                verified_at = excluded.verified_at,
                last_push_at = excluded.last_push_at,
                last_error = NULL,
                updated_at = excluded.updated_at
            """,
            (session.user_id, cipher.encrypt(token.encode("utf-8")), prefix, masked, chat_id, verified, pushed, now),
        )
    row = database.execute(
        "SELECT bot_id_prefix, masked_token, chat_id, verified_at, last_push_at, last_error "
        "FROM telegram_notify_configs WHERE account_id = ?", (session.user_id,)
    ).fetchone()
    return _status(row)


@router.post("/telegram/test", response_model=TelegramConfigStatus)
def test_telegram(request: FastAPIRequest, session: CurrentSession, database: Database) -> TelegramConfigStatus:
    row = database.execute(
        "SELECT * FROM telegram_notify_configs WHERE account_id = ?", (session.user_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(409, {"code": "telegram_not_configured", "message": "请先配置 Telegram 机器人凭证与个人 ID"})
    cipher = _cipher(request)
    try:
        token = cipher.decrypt(row["encrypted_bot_token"]).decode("utf-8")
    except (InvalidToken, UnicodeDecodeError):
        error = TelegramFailure(None, "telegram_unavailable", "暂时无法连接 Telegram 服务，请稍后重试")
        raise failure_http_exception(error) from None
    try:
        send_telegram_message(token, row["chat_id"], TEST_MESSAGE)
    except TelegramFailure as error:
        database.execute("BEGIN IMMEDIATE")
        with database:
            database.execute(
                "UPDATE telegram_notify_configs SET last_error = ?, updated_at = ? WHERE account_id = ?",
                (error.message, utc_now(), session.user_id),
            )
        raise failure_http_exception(error) from None
    now = utc_now()
    database.execute("BEGIN IMMEDIATE")
    with database:
        database.execute(
            "UPDATE telegram_notify_configs SET verified_at = ?, last_push_at = ?, last_error = NULL, updated_at = ? WHERE account_id = ?",
            (now, now, now, session.user_id),
        )
    return telegram_status(session, database)


@router.delete("/telegram", status_code=204)
def delete_telegram(session: CurrentSession, database: Database) -> Response:
    database.execute("BEGIN IMMEDIATE")
    with database:
        database.execute("DELETE FROM telegram_notify_configs WHERE account_id = ?", (session.user_id,))
    return Response(status_code=204)


def decrypt_token(cipher, value: bytes) -> str:
    try:
        return cipher.decrypt(value).decode("utf-8")
    except (InvalidToken, UnicodeDecodeError):
        raise TelegramFailure(None, "telegram_unavailable", "暂时无法连接 Telegram 服务，请稍后重试") from None
