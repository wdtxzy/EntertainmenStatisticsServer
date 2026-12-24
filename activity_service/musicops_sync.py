"""One leased queue shared by periodic refreshes and immediate sync requests."""

import asyncio
import logging
import random
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Event
from time import time

from cryptography.fernet import InvalidToken

from . import jobs
from .config import MusicOpsConfig
from .db import connect
from .musicops_client import (
    BadRequest,
    MusicOpsClient,
    MusicOpsError,
    RateLimited,
    ReauthRequired,
    Unavailable,
)
from .observability import current_observer
from .periods import DAY, SHANGHAI

log = logging.getLogger("uvicorn.error.activity")


def shanghai_today(now: int) -> date:
    return datetime.fromtimestamp(now, SHANGHAI).date()


def mark_reauth(db: sqlite3.Connection, row: sqlite3.Row, now: int) -> bool:
    changed = db.execute(
        """UPDATE musicops_bindings SET status='reauth_required', next_attempt_at=NULL,
                  last_error_code='AUTH_REQUIRED', updated_at=?
           WHERE account_id=? AND binding_version=? AND status='active'""",
        (now, row["account_id"], row["binding_version"]),
    )
    return changed.rowcount == 1


class MusicOpsSync:
    def __init__(self, path: Path, config: MusicOpsConfig, stop: Event):
        self.path = path
        self.config = config
        self.client = MusicOpsClient(config)
        self.stop = stop
        self._wake = asyncio.Event()
        self._loop = asyncio.get_running_loop()

    def wake(self) -> None:
        self._loop.call_soon_threadsafe(self._wake.set)

    def token(self, row: sqlite3.Row) -> str:
        try:
            return self.config.cipher.decrypt(row["encrypted_token"]).decode("ascii")
        except (InvalidToken, UnicodeError):
            raise Unavailable from None

    def sync_account(self, db: sqlite3.Connection, row: sqlite3.Row) -> str:
        today = shanghai_today(int(time()))
        done = row["backfill_done_through"]
        backfilling = done is None or done < row["backfill_to"]
        if backfilling:
            start = (
                date.fromisoformat(done) + DAY
                if done
                else date.fromisoformat(row["backfill_from"])
            )
            end = min(
                start + timedelta(days=365), date.fromisoformat(row["backfill_to"])
            )
        else:
            start, end = today - timedelta(days=7), today
        try:
            days = self.client.days(self.token(row), start, end)
            # An upstream snapshot taken across Shanghai midnight may legitimately
            # have either finalization value for the day that just ended.
            fetched_today = shanghai_today(int(time()))
            if any(
                (day.date < today and not day.finalized)
                or (day.date >= fetched_today and day.finalized)
                for day in days
            ):
                raise Unavailable
        except MusicOpsError as exc:
            return self._failure(db, row, exc)

        now = int(time())
        due = now + self.config.interval
        if backfilling and end < shanghai_today(now):
            due = now
        db.execute("BEGIN IMMEDIATE")
        with db:
            updated = db.execute(
                """UPDATE musicops_bindings SET backfill_done_through=?, last_success_at=?,
                          next_attempt_at=?, last_error_code=NULL, consecutive_failures=0, updated_at=?
                   WHERE account_id=? AND binding_version=? AND status='active'""",
                (
                    end.isoformat() if backfilling else done,
                    now,
                    due,
                    now,
                    row["account_id"],
                    row["binding_version"],
                ),
            )
            if not updated.rowcount:
                return "superseded"
            db.executemany(
                """INSERT INTO musicops_listening_days
                       (account_id, day, duration_seconds, play_count, finalized, upstream_updated_at, fetched_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(account_id, day) DO UPDATE SET duration_seconds=excluded.duration_seconds,
                       play_count=excluded.play_count, finalized=excluded.finalized,
                       upstream_updated_at=excluded.upstream_updated_at, fetched_at=excluded.fetched_at""",
                (
                    (
                        row["account_id"],
                        day.date.isoformat(),
                        day.duration_seconds,
                        day.play_count,
                        day.finalized,
                        day.updated_at,
                        now,
                    )
                    for day in days
                ),
            )
        return "success"

    def _failure(
        self,
        db: sqlite3.Connection,
        row: sqlite3.Row,
        exc: MusicOpsError | sqlite3.Error,
    ) -> str:
        now = int(time())
        if isinstance(exc, ReauthRequired):
            return "reauth_required" if mark_reauth(db, row, now) else "superseded"
        if isinstance(exc, RateLimited):
            delay, code = exc.retry_after, "RATE_LIMITED"
        elif isinstance(exc, BadRequest):
            delay, code = 3600, "INVALID_REQUEST"
            log.warning("MusicOps rejected sync field=%s", exc.field)
        else:
            base = min(3600, 60 * 2 ** min(row["consecutive_failures"], 6))
            delay = min(3600, base + int(random.uniform(0, base / 4)))
            code = (
                "DATABASE_ERROR"
                if isinstance(exc, sqlite3.Error)
                else "UPSTREAM_UNAVAILABLE"
            )
        changed = db.execute(
            """UPDATE musicops_bindings SET next_attempt_at=?, last_error_code=?,
                      consecutive_failures=consecutive_failures+1, updated_at=?
               WHERE account_id=? AND binding_version=? AND status='active'""",
            (now + delay, code, now, row["account_id"], row["binding_version"]),
        )
        return code.lower() if changed.rowcount else "superseded"

    def _drain(self) -> None:
        with closing(connect(self.path)) as db:
            accounts = db.execute(
                """SELECT account_id FROM musicops_bindings WHERE status='active' AND next_attempt_at<=?
                   ORDER BY next_attempt_at, account_id""",
                (int(time()),),
            ).fetchall()
            for i, account in enumerate(accounts):
                if self.stop.is_set() or (
                    i and self.stop.wait(random.uniform(0.05, 0.3))
                ):
                    break
                row = db.execute(
                    """SELECT * FROM musicops_bindings WHERE account_id=? AND status='active'
                       AND next_attempt_at<=?""",
                    (account[0], int(time())),
                ).fetchone()
                if row:
                    try:
                        outcome = self.sync_account(db, row)
                    except sqlite3.Error as exc:
                        log.warning("MusicOps account write failed")
                        outcome = self._failure(db, row, exc)
                    observer = current_observer.get()
                    if observer is not None:
                        observer.musicops_sync.labels(outcome).inc()

    def poll(self) -> int:
        with closing(connect(self.path)) as db:
            due = db.execute(
                "SELECT min(next_attempt_at) FROM musicops_bindings WHERE status='active'"
            ).fetchone()[0]
        if due is None:
            return 60
        remaining = due - int(time())
        if remaining > 0:
            return min(60, remaining)
        # All processes and triggers use the same lease. Accounts run serially,
        # including across the initial backfill and manual refreshes.
        return 1 if jobs.run_job(self.path, "musicops", self._drain) else 5

    async def run(self) -> None:
        while not self.stop.is_set():
            self._wake.clear()
            try:
                delay = await asyncio.to_thread(self.poll)
            except sqlite3.Error:
                log.warning("MusicOps sync queue unavailable")
                delay = 30
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except TimeoutError:
                pass
