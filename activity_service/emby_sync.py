import asyncio
import base64
import hmac
import logging
import os
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from urllib.parse import urlencode

from cryptography.fernet import Fernet, InvalidToken

from . import http_client
from .db import connect, is_global_database_error
from .jobs import run_job
from .periods import SHANGHAI

log = logging.getLogger("uvicorn.error.activity")
EMBY_API_ROOT = "https://lembybackend.mon3tr.cn/api/v1"
SYNC_TIME = time(1)
TRUSTED_SINCE = date(2026, 4, 1)
RETRY_SECONDS = 15 * 60
BATCH_DAYS = 366
MAX_BATCHES_PER_RUN = 8  # At most 16 aggregation requests per key each run.
MAX_BYTES = 512 * 1024
DAY = timedelta(days=1)


class EmbyUnavailable(RuntimeError):
    def __init__(self, reason: str = "upstream_error", upstream_status: int | None = None):
        super().__init__(reason)
        self.reason = reason
        self.upstream_status = upstream_status


class EmbyRateLimited(EmbyUnavailable):
    def __init__(self, retry_after: str) -> None:
        super().__init__("upstream_status", 429)
        self.retry_after = retry_after


class EmbyNeedsLogin(RuntimeError):
    pass


def load_emby_keys(database_path: Path) -> tuple[Fernet, bytes]:
    configured = os.environ.get("ACTIVITY_EMBY_SYNC_KEY_PATH")
    path = (
        Path(configured) if configured else database_path.with_suffix(".emby-sync.key")
    )
    if not configured and not path.exists():
        # Publish a complete key without overwriting a key made by another worker.
        with NamedTemporaryFile(dir=path.parent) as temporary:
            temporary.write(Fernet.generate_key())
            temporary.flush()
            os.fsync(temporary.fileno())
            try:
                os.link(temporary.name, path)
            except FileExistsError:
                pass
    material = path.read_bytes().strip()
    cipher = Fernet(material)
    # Derive a dedicated subkey. Never use the encryption key directly on
    # bearer input or persist the subkey alongside the fingerprints.
    subkey = hmac.digest(
        base64.urlsafe_b64decode(material), b"activity/emby-fingerprint/v1", "sha256"
    )
    return cipher, subkey


def load_cipher(database_path: Path) -> Fernet:
    return load_emby_keys(database_path)[0]


def enroll(
    database: sqlite3.Connection,
    cipher: Fernet,
    account_id: int,
    api_key: str,
) -> bool:
    existing = database.execute(
        "SELECT needs_login FROM emby_sync_accounts WHERE account_id = ?", (account_id,)
    ).fetchone()
    first_day = TRUSTED_SINCE.isoformat()
    database.execute(
        """
        INSERT INTO emby_sync_accounts (account_id, encrypted_key, first_day, next_day)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (account_id) DO UPDATE SET encrypted_key = excluded.encrypted_key,
                                              needs_login = 0, consecutive_failures = 0, next_retry_at = 0
        """,
        (account_id, cipher.encrypt(api_key.encode("ascii")), first_day, first_day),
    )
    return existing is None or bool(existing["needs_login"])


def read_personal_api(
    api_key: str,
    path: str,
    parameters: dict[str, str | int],
    *,
    max_bytes: int = MAX_BYTES,
) -> dict[str, object]:
    query = urlencode(parameters)
    try:
        result = http_client.request_json(
            "emby", "GET", f"{EMBY_API_ROOT}{path}?{query}",
            headers={"Accept": "application/json", "Authorization": f"Bearer {api_key}"},
            timeout=8, max_bytes=max_bytes,
            retry_statuses=frozenset({502, 503, 504}),
        )
    except http_client.ExternalError as error:
        if error.status in (401, 403):
            raise EmbyNeedsLogin from None
        if error.status == 429:
            retry_after = error.retry_after
            raise EmbyRateLimited(retry_after if re.fullmatch(r"\d{1,5}", retry_after) else "60") from None
        if error.kind == "http_status":
            raise EmbyUnavailable("upstream_status", error.status) from None
        raise EmbyUnavailable(error.detail or ("timeout" if error.kind == "timeout" else "network_error")) from None
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise EmbyUnavailable("validation_error")
    return result


def read_days(
    api_key: str, path: str, start: date, end: date
) -> dict[date, int | None]:
    result = read_personal_api(
        api_key, path, {"from": start.isoformat(), "to": (end + DAY).isoformat()}
    )
    try:
        rows = result.get("data")
        if not isinstance(rows, list):
            raise TypeError("Unexpected data")
        days = {}
        for row in rows:
            if not isinstance(row, dict) or not re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}", str(row.get("date"))
            ):
                raise ValueError("Invalid date")
            day = date.fromisoformat(row["date"])
            seconds, finalized = row.get("watch_seconds"), row.get("finalized")
            if (
                not start <= day <= end
                or day in days
                or type(finalized) is not bool
                or type(seconds) is not int
                or not 0 <= seconds <= 86_400
            ):
                raise ValueError("Invalid daily summary")
            days[day] = seconds if finalized else None
        return days
    except (TypeError, ValueError):
        raise EmbyUnavailable from None


def latest_due(now: datetime) -> date:
    local = now.astimezone(SHANGHAI)
    return local.date() - (DAY if local.time() >= SYNC_TIME else 2 * DAY)


def sync_due(
    database_path: Path,
    cipher: Fernet,
    due: date,
    stop: Event,
    *,
    account_id: int | None = None,
) -> bool:
    success = True
    try:
        with closing(connect(database_path)) as database:
            accounts = database.execute(
                """
                SELECT account_id, encrypted_key, next_day
                FROM emby_sync_accounts AS sync
                WHERE needs_login = 0 AND next_retry_at <= unixepoch()
                    AND (:account_id IS NULL OR account_id = :account_id)
                    AND (next_day <= :due OR EXISTS (
                        SELECT 1 FROM emby_movie_pending_days AS pending
                        WHERE pending.account_id = sync.account_id AND pending.day <= :due
                    ))
                ORDER BY next_day, account_id
                """,
                {"due": due.isoformat(), "account_id": account_id},
            ).fetchall()
            for account in accounts:
                if stop.is_set():
                    return False
                try:
                    if sync_account(database, cipher, account, due, stop) is False:
                        return False
                except EmbyUnavailable as error:
                    delay = RETRY_SECONDS
                    if isinstance(error, EmbyRateLimited):
                        delay = max(delay, int(error.retry_after))
                    database.execute(
                        """UPDATE emby_sync_accounts
                           SET next_retry_at = unixepoch() + min(86400, ? << min(7, consecutive_failures)),
                               consecutive_failures = consecutive_failures + 1
                           WHERE account_id = ? AND encrypted_key = ?""",
                        (delay, account["account_id"], account["encrypted_key"]),
                    )
                    log.warning("Emby account deferred (%s)", type(error).__name__)
                except sqlite3.Error as error:
                    success = False
                    database.rollback()
                    if is_global_database_error(error):
                        log.error(
                            "Emby movie sync aborted because the database is unavailable: %s",
                            error,
                        )
                        raise
                    log.warning(
                        "Emby movie sync failed for account %s due to database error; retrying next run: %s",
                        account["account_id"],
                        error,
                    )
                    continue
    except sqlite3.Error as error:
        log.error("Emby movie sync will retry after a database error: %s", error)
        return False
    return success


def sync_account(
    database: sqlite3.Connection,
    cipher: Fernet,
    account: sqlite3.Row,
    due: date,
    stop: Event,
) -> bool | None:
    account_id, encrypted_key = account["account_id"], account["encrypted_key"]
    checkpoint = date.fromisoformat(account["next_day"])
    retry_end = min(due, checkpoint - DAY)
    retry_start = TRUSTED_SINCE
    try:
        api_key = cipher.decrypt(encrypted_key).decode("ascii")
        for _ in range(MAX_BATCHES_PER_RUN):
            if stop.is_set():
                return False
            retrying = checkpoint > due
            if retrying:
                pending = database.execute(
                    """
                    SELECT min(day) FROM emby_movie_pending_days
                    WHERE account_id = ? AND day BETWEEN ? AND ?
                    """,
                    (account_id, retry_start.isoformat(), retry_end.isoformat()),
                ).fetchone()[0]
                if pending is None:
                    return None
                start = date.fromisoformat(pending)
                end = min(retry_end, start + (BATCH_DAYS - 1) * DAY)
            else:
                start = checkpoint
                end = min(due, start + (BATCH_DAYS - 1) * DAY)
            days = read_days(api_key, "/me/stats/daily", start, end)
            if len(days) < (end - start).days + 1:
                # The rankings view includes an explicit row even when the user did not watch.
                try:
                    fallback = read_days(api_key, "/me/rankings/daily", start, end)
                except EmbyRateLimited:
                    raise
                except EmbyUnavailable:
                    fallback = {}
                days = fallback | days
            if stop.is_set():
                return False

            next_day = checkpoint if retrying else end + DAY
            with database:
                database.execute("BEGIN IMMEDIATE")
                checkpoint_update = database.execute(
                    """
                    UPDATE emby_sync_accounts
                    SET next_day = ?, consecutive_failures = 0, next_retry_at = 0
                    WHERE account_id = ? AND encrypted_key = ? AND next_day = ? AND needs_login = 0
                    """,
                    (
                        next_day.isoformat(),
                        account_id,
                        encrypted_key,
                        checkpoint.isoformat(),
                    ),
                )
                if checkpoint_update.rowcount == 0:
                    return None
                database.executemany(
                    """
                    INSERT INTO emby_movie_days (account_id, day, duration_seconds)
                    VALUES (?, ?, ?)
                    ON CONFLICT (account_id, day) DO UPDATE SET duration_seconds = excluded.duration_seconds
                    """,
                    (
                        (account_id, day.isoformat(), seconds)
                        for day, seconds in days.items()
                        if seconds is not None
                    ),
                )
                if retrying:
                    database.executemany(
                        "DELETE FROM emby_movie_pending_days WHERE account_id = ? AND day = ?",
                        (
                            (account_id, day.isoformat())
                            for day, seconds in days.items()
                            if seconds is not None
                        ),
                    )
                else:
                    window = (
                        start + offset * DAY for offset in range((end - start).days + 1)
                    )
                    database.executemany(
                        "INSERT INTO emby_movie_pending_days (account_id, day) VALUES (?, ?)",
                        (
                            (account_id, day.isoformat())
                            for day in window
                            if days.get(day) is None
                        ),
                    )
            checkpoint = next_day
            if retrying:
                retry_start = end + DAY
    except (EmbyNeedsLogin, InvalidToken, UnicodeError):
        database.execute(
            "UPDATE emby_sync_accounts SET needs_login = 1 WHERE account_id = ? AND encrypted_key = ?",
            (account_id, encrypted_key),
        )
    return None


async def run_daily(database_path: Path, cipher: Fernet, stop: Event) -> None:
    while not stop.is_set():
        now = datetime.now(SHANGHAI)
        due = latest_due(now)
        scheduled_at = datetime.combine(due + DAY, SYNC_TIME, SHANGHAI)
        try:
            await asyncio.to_thread(
                run_job, database_path, "daily_emby",
                partial(sync_due, database_path, cipher, due, stop),
                since=max(now.timestamp() - RETRY_SECONDS, scheduled_at.timestamp()),
            )
        except (sqlite3.Error, OSError) as exc:
            log.warning("Emby scheduler failed (%s)", type(exc).__name__)
        now = datetime.now(SHANGHAI)
        next_run = datetime.combine(now.date(), SYNC_TIME, SHANGHAI)
        if next_run <= now:
            next_run += DAY
        await asyncio.sleep(min(RETRY_SECONDS, (next_run - now).total_seconds()))
