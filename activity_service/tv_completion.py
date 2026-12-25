import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, HTTPException, Response
from fastapi import Path as RoutePath
from pydantic import BaseModel, Field, field_validator

from . import tv_sources as source
from .auth import CurrentSession
from .db import Database, connect
from .home_tv import latest_sunday, shows_per_category
from .jobs import run_job
from .notifications import (
    TelegramFailure,
    decrypt_token,
    send_telegram_message,
    utc_now,
)
from .observability import ObservedRoute
from .periods import SHANGHAI

log = logging.getLogger("uvicorn.error.activity")

router = APIRouter(route_class=ObservedRoute, prefix="/v1/home", tags=["home"])
DOUBAN_ID = source.DOUBAN_ID
MAX_PENDING = 100


class SubscriptionPayload(BaseModel):
    title: str | None = Field(default=None, max_length=256)
    poster_url: str | None = Field(default=None, max_length=2048)

    @field_validator("poster_url")
    @classmethod
    def https_poster(cls, value: str | None) -> str | None:
        if value is not None:
            parts = urlsplit(value)
            if (
                parts.scheme != "https"
                or not parts.hostname
                or parts.username is not None
                or any(c.isspace() for c in value)
            ):
                raise ValueError("Expected an HTTPS poster URL")
        return value


class SubscriptionItem(BaseModel):
    douban_id: str
    douban_url: str
    title: str
    poster_url: str | None
    rating: float | None
    episodes_info: str
    episodes_count: int | None
    completed: bool
    status: str
    created_at: str
    updated_at: str
    notified_at: str | None
    last_error: str | None


class SubscriptionList(BaseModel):
    items: list[SubscriptionItem]


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {"code": code, "message": message})


def _show_id(value: str) -> str:
    if DOUBAN_ID.fullmatch(value) is None:
        raise _error(422, "invalid_douban_id", "豆瓣 ID 格式无效")
    return value


@router.get("/tv-subscriptions", response_model=SubscriptionList)
def list_subscriptions(session: CurrentSession, database: Database) -> SubscriptionList:
    rows = database.execute(
        """
        SELECT subscription.*, show.poster_url AS current_poster_url, show.rating,
               show.episodes_info, show.episodes_count, show.completed
        FROM tv_completion_subscriptions AS subscription
        LEFT JOIN home_tv_shows AS show USING (douban_id)
        WHERE subscription.account_id = ? AND subscription.status IN ('pending', 'notified')
        ORDER BY (subscription.status = 'pending') DESC,
                 COALESCE(subscription.notified_at, subscription.updated_at) DESC,
                 subscription.douban_id ASC
        """,
        (session.user_id,),
    ).fetchall()
    return SubscriptionList(
        items=[
            SubscriptionItem(
                douban_id=row["douban_id"],
                douban_url=source.douban_url(row["douban_id"]),
                title=row["title"],
                poster_url=row["current_poster_url"] or row["poster_url"],
                rating=row["rating"],
                episodes_info=row["episodes_info"] or "",
                episodes_count=row["episodes_count"],
                completed=bool(row["completed"]),
                status=row["status"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                notified_at=row["notified_at"],
                last_error=row["last_error"],
            )
            for row in rows
        ]
    )


@router.put("/tv-shows/{douban_id}/subscription")
def subscribe(
    session: CurrentSession,
    database: Database,
    douban_id: str = RoutePath(...),
    payload: SubscriptionPayload | None = Body(default=None),
) -> dict[str, object]:
    douban_id = _show_id(douban_id)
    if database.execute(
        "SELECT 1 FROM telegram_notify_configs WHERE account_id = ?", (session.user_id,)
    ).fetchone() is None:
        raise _error(409, "telegram_not_configured", "请先配置 Telegram 机器人凭证与个人 ID")
    show = database.execute(
        "SELECT title, poster_url, completed FROM home_tv_shows WHERE douban_id = ?", (douban_id,)
    ).fetchone()
    if show is not None and show["completed"]:
        raise _error(409, "show_already_completed", "该剧集已完结，无需订阅完结推送")
    payload = payload or SubscriptionPayload()
    title = (show["title"] if show is not None else None) or (payload.title or "").strip()
    if not title:
        raise _error(404, "show_not_found", "未找到该剧集，请提供 title")
    poster = (show["poster_url"] if show is not None else None) or payload.poster_url
    now = utc_now()
    database.execute("BEGIN IMMEDIATE")
    with database:
        # Serialize the limit and upsert. Repeating a pending PUT does not
        # consume another slot or reset a delivery claim/backoff.
        pending = database.execute(
            """SELECT count(*) FROM tv_completion_subscriptions
               WHERE account_id=? AND status='pending' AND douban_id<>?""",
            (session.user_id, douban_id),
        ).fetchone()[0]
        if pending >= MAX_PENDING:
            raise _error(409, "subscription_limit_reached", "最多订阅 100 部待完结剧集")
        database.execute(
            """
            INSERT INTO tv_completion_subscriptions
                (account_id, douban_id, title, poster_url, status, created_at, updated_at,
                 notified_at, last_error, notification_claimed_at)
            VALUES (?, ?, ?, ?, 'pending', ?, ?, NULL, NULL, NULL)
            ON CONFLICT (account_id, douban_id) DO UPDATE SET
                title = excluded.title,
                poster_url = COALESCE(excluded.poster_url, tv_completion_subscriptions.poster_url),
                status = 'pending',
                updated_at = excluded.updated_at,
                last_error = CASE WHEN status='pending' THEN last_error END,
                consecutive_failures = CASE WHEN status='pending' THEN consecutive_failures ELSE 0 END,
                next_retry_at = CASE WHEN status='pending' THEN next_retry_at ELSE 0 END,
                notification_claimed_at = CASE WHEN status='pending' THEN notification_claimed_at END,
                notified_at = NULL
            """,
            (session.user_id, douban_id, title, poster, now, now),
        )
    return {"douban_id": douban_id, "subscribed": True, "status": "pending"}


@router.delete("/tv-shows/{douban_id}/subscription", status_code=204)
def unsubscribe(
    session: CurrentSession,
    database: Database,
    douban_id: str = RoutePath(...),
) -> Response:
    douban_id = _show_id(douban_id)
    database.execute("BEGIN IMMEDIATE")
    with database:
        database.execute(
            "UPDATE tv_completion_subscriptions SET status = 'canceled', updated_at = ?, notification_claimed_at = NULL "
            "WHERE account_id = ? AND douban_id = ?",
            (utc_now(), session.user_id, douban_id),
        )
    return Response(status_code=204)


def _notification_text(row, show: dict) -> str:
    title = show.get("title") or row["title"]
    count = show.get("episodes_count") or "未知"
    rating = show.get("rating")
    if isinstance(rating, dict):
        rating = source.rating_value(show)
    score = str(rating) if rating is not None else "未评分"
    return f"✅ 《{title}》已完结\n共 {count} 集 · 豆瓣评分 {score}\n{source.douban_url(row['douban_id'])}"


def _claim(database: sqlite3.Connection, account_id: int, douban_id: str, now: str) -> bool:
    stale = (datetime.now(UTC) - timedelta(minutes=15)).isoformat()
    database.execute("BEGIN IMMEDIATE")
    with database:
        cursor = database.execute(
            """
            UPDATE tv_completion_subscriptions
            SET notification_claimed_at = ?, updated_at = ?
            WHERE account_id = ? AND douban_id = ? AND status = 'pending'
              AND NOT EXISTS (SELECT 1 FROM telegram_notify_configs c
                              WHERE c.account_id = tv_completion_subscriptions.account_id
                                AND c.push_paused = 1)
              AND (notification_claimed_at IS NULL OR notification_claimed_at < ?)
            """,
            (now, now, account_id, douban_id, stale),
        )
    return cursor.rowcount == 1


def _complete_show(database_path: Path, douban_id: str, result: source.CompletionResult, detail: dict, now: datetime) -> None:
    week = latest_sunday(now).date().isoformat()
    database = connect(database_path)
    try:
        database.execute("BEGIN IMMEDIATE")
        with database:
            database.execute(
                """
                INSERT INTO home_tv_shows
                    (douban_id, title, poster_url, rating, episodes_info, completed,
                     newly_completed_week, episodes_count, completion_state, completion_source,
                     completion_checked_at, external_show_id, last_episode_airdate, ptgen_json)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?, 'completed', ?, ?, ?, ?, NULL)
                ON CONFLICT (douban_id) DO UPDATE SET
                    title = COALESCE(excluded.title, home_tv_shows.title),
                    poster_url = COALESCE(excluded.poster_url, home_tv_shows.poster_url),
                    rating = COALESCE(excluded.rating, home_tv_shows.rating),
                    episodes_info = CASE WHEN excluded.episodes_info <> '' THEN excluded.episodes_info ELSE home_tv_shows.episodes_info END,
                    completed = 1,
                    newly_completed_week = CASE WHEN home_tv_shows.completed = 1
                                                THEN home_tv_shows.newly_completed_week
                                                ELSE excluded.newly_completed_week END,
                    episodes_count = COALESCE(excluded.episodes_count, home_tv_shows.episodes_count),
                    completion_state = 'completed',
                    completion_source = excluded.completion_source,
                    completion_checked_at = excluded.completion_checked_at,
                    external_show_id = COALESCE(excluded.external_show_id, home_tv_shows.external_show_id),
                    last_episode_airdate = COALESCE(excluded.last_episode_airdate, home_tv_shows.last_episode_airdate)
                """,
                (
                    douban_id,
                    detail.get("title") or douban_id,
                    source.poster_url(detail),
                    source.rating_value(detail),
                    result.label,
                    week,
                    result.episodes_count,
                    result.source,
                    now.isoformat(),
                    result.external_show_id,
                    result.last_episode_airdate,
                ),
            )
    finally:
        database.close()


def _detect(
    detail: dict, now: datetime, external_show_id: str | None = None
) -> source.CompletionResult:
    result = source.explicit_completion(detail)
    if result.state == "unknown":
        try:
            return source.fetch_tvmaze_completion(detail, now.astimezone(SHANGHAI), external_show_id)
        except source.ProviderError as exc:
            log.warning("TV completion provider failed (%s)", type(exc).__name__)
    return result


@source.tvmaze_batch()
def scan_once(
    database_path: Path, cipher, now: datetime | None = None, *, current_only: bool = False
) -> bool:
    now = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    with closing(connect(database_path)) as database:
        rows = database.execute(
            """
            SELECT subscription.account_id, subscription.douban_id, subscription.title,
                   subscription.poster_url, show.completed, show.external_show_id,
                   show.completion_source, show.completion_checked_at, show.episodes_count, show.rating,
                   EXISTS(SELECT 1 FROM home_tv_charts c
                          WHERE c.douban_id = subscription.douban_id
                            AND c.in_chart = 1 AND c.rank BETWEEN 1 AND ?) AS in_chart
            FROM tv_completion_subscriptions AS subscription
            LEFT JOIN home_tv_shows AS show USING (douban_id)
            LEFT JOIN telegram_notify_configs cfg ON cfg.account_id = subscription.account_id
            WHERE subscription.status = 'pending' AND COALESCE(cfg.push_paused, 0) = 0
              AND subscription.next_retry_at <= ?
            ORDER BY subscription.douban_id, subscription.account_id
            """,
            (shows_per_category(), int(now.timestamp())),
        ).fetchall()
    by_show: dict[str, list] = {}
    for row in rows:
        by_show.setdefault(row["douban_id"], []).append(row)
    for douban_id, subscriptions in by_show.items():
        # Older snapshots may still mark lower ranks as in_chart. Only visible
        # shows are checked by the daily collector.
        current = subscriptions[0]["in_chart"]
        if current_only and not current:
            continue
        # Never send from a sticky TVMaze flag alone, even for an off-chart
        # legacy row or when today's refresh could not reach the provider.
        first = subscriptions[0]
        if first["completed"] and first["completion_source"] != "tvmaze":
            detail = {
                "id": douban_id,
                "title": first["title"],
                "episodes_count": first["episodes_count"],
                "rating": first["rating"],
            }
        elif current and not first["completed"]:
            continue
        else:
            try:
                detail = source.fetch_detail(douban_id)
            except source.ProviderError as exc:
                log.warning("Douban completion check deferred (%s)", type(exc).__name__)
                continue
            result = _detect(detail, now, subscriptions[0]["external_show_id"])
            if not result.completed:
                if first["completed"] and result.state == "pending":
                    with closing(connect(database_path)) as db:
                        db.execute(
                            """UPDATE home_tv_shows SET completed=0, completion_state='pending',
                                   newly_completed_week=NULL, completion_checked_at=?
                               WHERE douban_id=? AND completion_source='tvmaze'
                                 AND completion_checked_at IS ?""",
                            (
                                now.isoformat(),
                                douban_id,
                                first["completion_checked_at"],
                            ),
                        )
                continue
            _complete_show(database_path, douban_id, result, detail, now)
            detail = {**detail, "episodes_count": result.episodes_count or first["episodes_count"],
                      "rating": source.rating_value(detail) or first["rating"]}
        for subscription in subscriptions:
            with closing(connect(database_path)) as database:
                if not _claim(database, subscription["account_id"], douban_id, utc_now()):
                    continue
                config = database.execute(
                    "SELECT encrypted_bot_token, chat_id FROM telegram_notify_configs WHERE account_id = ?",
                    (subscription["account_id"],),
                ).fetchone()
            if config is None:
                with closing(connect(database_path)) as database:
                    database.execute("BEGIN IMMEDIATE")
                    with database:
                        database.execute(
                            "UPDATE tv_completion_subscriptions SET last_error = ?, notification_claimed_at = NULL, updated_at = ? "
                            "WHERE account_id = ? AND douban_id = ? AND status = 'pending'",
                            ("telegram_not_configured", utc_now(), subscription["account_id"], douban_id),
                        )
                continue
            try:
                token = decrypt_token(cipher, config["encrypted_bot_token"])
                send_telegram_message(token, config["chat_id"], _notification_text(subscription, detail))
            except TelegramFailure as error:
                permanent = error.code in {"invalid_bot_token", "bot_not_started", "invalid_chat_id"}
                with closing(connect(database_path)) as database:
                    database.execute("BEGIN IMMEDIATE")
                    with database:
                        database.execute(
                            """UPDATE tv_completion_subscriptions
                               SET last_error = ?, notification_claimed_at = NULL, updated_at = ?,
                                   next_retry_at = CASE WHEN ? THEN 0 ELSE ? +
                                       min(259200, 43200 << min(3, consecutive_failures)) END,
                                   consecutive_failures = consecutive_failures + 1
                               WHERE account_id = ? AND douban_id = ? AND status = 'pending'""",
                            (
                                error.message,
                                utc_now(),
                                permanent,
                                int(now.timestamp()),
                                subscription["account_id"],
                                douban_id,
                            ),
                        )
                        if permanent:
                            database.execute(
                                """UPDATE telegram_notify_configs SET last_error = ?, updated_at = ?, push_paused = 1
                                   WHERE account_id = ? AND encrypted_bot_token = ? AND chat_id = ?""",
                                (
                                    error.message,
                                    utc_now(),
                                    subscription["account_id"],
                                    config["encrypted_bot_token"],
                                    config["chat_id"],
                                ),
                            )
                continue
            sent = utc_now()
            with closing(connect(database_path)) as database:
                database.execute("BEGIN IMMEDIATE")
                with database:
                    database.execute(
                        "UPDATE tv_completion_subscriptions SET status = 'notified', notified_at = ?, updated_at = ?, last_error = NULL, notification_claimed_at = NULL "
                        "WHERE account_id = ? AND douban_id = ? AND status = 'pending'",
                        (sent, sent, subscription["account_id"], douban_id),
                    )
                    database.execute(
                        "UPDATE telegram_notify_configs SET last_push_at = ?, updated_at = ? WHERE account_id = ?",
                        (sent, sent, subscription["account_id"]),
                    )
    return True


async def run_completion_scheduler(database_path: Path, cipher, stop: Event) -> None:
    while not stop.is_set():
        try:
            done = await asyncio.to_thread(
                run_job, database_path, "completion", lambda: scan_once(database_path, cipher),
                since=datetime.now(UTC).timestamp() - 12 * 3600,
            )
            delay = 12 * 3600 if done else 15 * 60
        except (sqlite3.Error, OSError, source.ProviderError) as exc:
            log.warning("TV completion scan failed (%s); retrying in 15 minutes", type(exc).__name__)
            delay = 15 * 60
        await asyncio.sleep(delay)
