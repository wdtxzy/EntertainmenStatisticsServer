"""One leased queue shared by periodic refreshes and immediate sync requests."""

import asyncio
import logging
import random
import re
import secrets
import sqlite3
from bisect import bisect_right
from contextlib import closing
from datetime import date, datetime, timedelta
from datetime import time as wall_time
from pathlib import Path
from threading import Event
from time import sleep, time
from typing import TypedDict

from cryptography.fernet import InvalidToken

from . import jobs
from .config import MusicOpsConfig
from .db import connect
from .musicops_artwork import ArtworkPool
from .musicops_client import (
    BadRequest,
    MusicOpsClient,
    MusicOpsError,
    RateLimited,
    ReauthRequired,
    Track,
    Unavailable,
)
from .musicops_delta import Replay, Superseded, clear_workspace
from .observability import current_observer
from .periods import DAY, SHANGHAI

log = logging.getLogger("uvicorn.error.activity")

TOP_TRACKS_PAGE = 200
TOP_TRACKS_PAGES = 25
TOP_TRACKS_KEPT_DAYS = 8
TOP_TRACKS_RANKS = 10
_ARTWORK_KEY = re.compile(r"^/v1/media/artwork/([a-f0-9]{64})\.jpg$")


class _TopGroup(TypedDict):
    track_key: str
    artwork_digest: str | None
    title: str
    artist: str
    album: str
    play_count: int
    played_seconds: int
    last_played_at: str


def shanghai_today(now: int) -> date:
    return datetime.fromtimestamp(now, SHANGHAI).date()


def schedule_window(now: int, times: tuple[wall_time, ...]) -> tuple[int, int]:
    local = datetime.fromtimestamp(now, SHANGHAI)
    index = bisect_right(times, local.time())
    day = local.date()
    previous = datetime.combine(day if index else day - DAY, times[index - 1], SHANGHAI)
    following = datetime.combine(
        day if index < len(times) else day + DAY, times[index % len(times)], SHANGHAI
    )
    return int(previous.timestamp()), int(following.timestamp())


def queued_attempt_at(row: sqlite3.Row, previous_slot: int) -> int | None:
    # A retry from a previous round is absorbed by the next scheduled slot,
    # even when the service was offline through both deadlines.
    if row["last_error_code"] and row["updated_at"] < previous_slot:
        return None
    return row["next_attempt_at"]


def scheduled_jitter(account: int, slot: int) -> int:
    # Replicas and restarts see the same due time without sleeping under a lease.
    return random.Random(f"{slot}/{account}").randint(0, 300)


def mark_reauth(db: sqlite3.Connection, row: sqlite3.Row, now: int) -> bool:
    db.execute("BEGIN IMMEDIATE")
    with db:
        return _revoke(db, row, now)


def _revoke(db: sqlite3.Connection, row: sqlite3.Row, now: int) -> bool:
    changed = db.execute(
        """UPDATE musicops_bindings SET status='reauth_required', next_attempt_at=NULL, encrypted_token=NULL, quota_digest=NULL, binding_version=binding_version+1,
                  last_error_code='AUTH_REQUIRED', updated_at=?
           WHERE account_id=? AND binding_version=? AND status='active'""",
        (now, row["account_id"], row["binding_version"]),
    )
    if changed.rowcount:
        clear_workspace(db, row["account_id"])
        db.execute(
            "UPDATE musicops_top_tracks SET artwork_key=NULL,artwork_digest=NULL,track_key=NULL WHERE account_id=?",
            (row["account_id"],),
        )
    return changed.rowcount == 1


class MusicOpsSync:
    def __init__(self, path: Path, config: MusicOpsConfig, stop: Event):
        self.path = path
        self.config = config
        self.client = MusicOpsClient(config, path)
        self.artwork = ArtworkPool(self.client)
        self._last_prune: date | None = None
        self.stop = stop
        self._wake = asyncio.Event()
        self._loop = asyncio.get_running_loop()

    @staticmethod
    def today() -> date:
        return shanghai_today(int(time()))

    def wake(self) -> None:
        self._loop.call_soon_threadsafe(self._wake.set)

    def token(self, row: sqlite3.Row) -> str:
        try:
            token = self.config.cipher.decrypt(row["encrypted_token"]).decode("ascii")
            if self.client.path and row["quota_digest"] is None:
                with closing(connect(self.path)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    with db:
                        if db.execute(
                            "SELECT 1 FROM musicops_bindings WHERE account_id=? AND binding_version=? AND status='active'",
                            (row["account_id"], row["binding_version"]),
                        ).fetchone():
                            self.client.identify(
                                db, token, row["upstream_user_id"], row["account_id"]
                            )
            return token
        except (InvalidToken, UnicodeError):
            raise Unavailable from None

    def sync_account(
        self, db: sqlite3.Connection, row: sqlite3.Row, *, scheduled: bool
    ) -> str:
        today = shanghai_today(int(time()))
        if self.config.incremental:
            try:
                return Replay(self, db, row, int(time()), today).run()
            except Superseded:
                return "superseded"
            except MusicOpsError as exc:
                return self._failure(db, row, exc)
        done = row["backfill_done_through"]
        backfill_pending = done is None or done < row["backfill_to"]
        if backfill_pending and not scheduled:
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
            token = self.token(row)
            days = self.client.days(token, start, end)
            # An upstream snapshot taken across Shanghai midnight may legitimately
            # have either finalization value for the day that just ended.
            fetched_today = shanghai_today(int(time()))
            if any(
                (day.date < today - DAY and not day.finalized)
                or (day.date >= fetched_today and day.finalized)
                for day in days
            ):
                raise Unavailable
        except MusicOpsError as exc:
            return self._failure(db, row, exc)

        now = int(time())
        if backfill_pending and not scheduled:
            done = end.isoformat()
        due = now if done is None or done < row["backfill_to"] else None
        if backfill_pending and not scheduled and end < shanghai_today(now):
            due = now  # Refresh the rolling window after a delayed backfill.
        db.execute("BEGIN IMMEDIATE")
        with db:
            updated = db.execute(
                """UPDATE musicops_bindings SET backfill_done_through=?, last_success_at=?,
                          next_attempt_at=?, last_error_code=NULL, consecutive_failures=0, updated_at=?
                   WHERE account_id=? AND binding_version=? AND status='active'""",
                (
                    done,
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
                       upstream_updated_at=excluded.upstream_updated_at, fetched_at=excluded.fetched_at
                   WHERE (duration_seconds, play_count, finalized, upstream_updated_at)
                      <> (excluded.duration_seconds, excluded.play_count, excluded.finalized,
                          excluded.upstream_updated_at)""",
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
        if start <= today - DAY <= end:
            try:
                self._store_top_tracks(db, row, token, today - DAY)
            except MusicOpsError as exc:
                return self._failure(db, row, exc)
        return "success"

    def _history_page(
        self, token: str, day: date, cursor: str | None
    ) -> tuple[list[Track], str | None]:
        result = self.client.history(
            token, day, day, TOP_TRACKS_PAGE, cursor, keep_artwork=True
        )
        return result.items, result.pagination.next_cursor

    def _day_history(self, token: str, day: date) -> tuple[list[Track], bool]:
        items: list[Track] = []
        cursor = None
        for page in range(TOP_TRACKS_PAGES):
            if page:
                sleep(1)
            page_items, cursor = self._history_page(token, day, cursor)
            items.extend(page_items)
            if cursor is None:
                return items, False
        return items, True

    @staticmethod
    def _track_key(track: Track) -> str:
        match = _ARTWORK_KEY.match(track.artwork_url or "")
        if match:
            return match.group(1)
        return track.title.strip().lower() + "\x1f" + track.artist.strip().lower()

    @staticmethod
    def _top_groups(items: list[Track]) -> list[_TopGroup]:
        groups: dict[str, _TopGroup] = {}
        for item in items:
            key = MusicOpsSync._track_key(item)
            group = groups.get(key)
            if group is None:
                group = groups[key] = _TopGroup(
                    track_key=key,
                    artwork_digest=key
                    if _ARTWORK_KEY.fullmatch(item.artwork_url or "")
                    else None,
                    title=item.title,
                    artist=item.artist,
                    album=item.album,
                    play_count=0,
                    played_seconds=0,
                    last_played_at=item.played_at,
                )
            played = min(item.played_seconds, item.track_duration_seconds)
            group["play_count"] += 1
            group["played_seconds"] = min(86400, group["played_seconds"] + played)
            if item.played_at > group["last_played_at"]:
                group["title"] = item.title
                group["artist"] = item.artist
                group["album"] = item.album
                group["last_played_at"] = item.played_at
        ordered = sorted(groups.values(), key=lambda g: (g["title"], g["track_key"]))
        ordered.sort(key=lambda g: g["last_played_at"], reverse=True)
        ordered.sort(key=lambda g: g["played_seconds"], reverse=True)
        ordered.sort(key=lambda g: g["play_count"], reverse=True)
        return ordered[:TOP_TRACKS_RANKS]

    def _store_top_tracks(
        self, db: sqlite3.Connection, row: sqlite3.Row, token: str, day: date
    ) -> None:
        account = row["account_id"]
        day_iso = day.isoformat()
        day_row = db.execute(
            """SELECT finalized, fetched_at, play_count FROM musicops_listening_days
               WHERE account_id=? AND day=?""",
            (account, day_iso),
        ).fetchone()
        if day_row is None or not day_row["finalized"]:
            return
        computed = db.execute(
            """SELECT max(computed_at) AS computed_at FROM musicops_top_tracks
               WHERE account_id=? AND day=?""",
            (account, day_iso),
        ).fetchone()["computed_at"]
        if computed is not None and computed >= day_row["fetched_at"]:
            return
        try:
            items, truncated = (
                self._day_history(token, day) if day_row["play_count"] else ([], False)
            )
            groups = self._top_groups(items)
        except MusicOpsError:
            raise
        except Exception as exc:  # noqa: BLE001
            # Keep the committed days when a local aggregation fails.
            log.warning("MusicOps top tracks failed: %s", type(exc).__name__)
            return
        now = int(time())
        keep_from = (
            shanghai_today(now) - timedelta(days=TOP_TRACKS_KEPT_DAYS)
        ).isoformat()
        db.execute("BEGIN IMMEDIATE")
        with db:
            version = db.execute(
                "SELECT binding_version FROM musicops_bindings WHERE account_id=? AND status='active'",
                (account,),
            ).fetchone()
            if version is None or version["binding_version"] != row["binding_version"]:
                return
            self.publish_chart(db, account, day_iso, groups, truncated, now)
            db.execute(
                "DELETE FROM musicops_top_tracks WHERE account_id=? AND day<?",
                (account, keep_from),
            )

    def publish_chart(
        self,
        db: sqlite3.Connection,
        account: int,
        day_iso: str,
        groups: list[_TopGroup],
        truncated: bool,
        now: int,
    ) -> None:
        db.execute(
            "DELETE FROM musicops_top_tracks WHERE account_id=? AND day=?",
            (account, day_iso),
        )
        if not groups:
            db.execute(
                """INSERT INTO musicops_top_tracks (account_id, day, rank, computed_at)
                   VALUES (?, ?, 0, ?)""",
                (account, day_iso, now),
            )
        else:
            db.executemany(
                """INSERT INTO musicops_top_tracks
                       (account_id, day, rank, track_key, title, artist, album,
                        play_count, played_seconds, last_played_at, computed_at, truncated, artwork_digest, artwork_key)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    (
                        account,
                        day_iso,
                        rank,
                        group["track_key"],
                        group["title"],
                        group["artist"],
                        group["album"],
                        group["play_count"],
                        group["played_seconds"],
                        group["last_played_at"],
                        now,
                        int(truncated),
                        group["artwork_digest"] if self.config.artwork else None,
                        secrets.token_hex(16)
                        if self.config.artwork and group["artwork_digest"]
                        else None,
                    )
                    for rank, group in enumerate(groups, 1)
                ),
            )

    def _failure(
        self,
        db: sqlite3.Connection,
        row: sqlite3.Row,
        exc: MusicOpsError | sqlite3.Error,
    ) -> str:
        now = int(time())
        if isinstance(exc, ReauthRequired):
            self.artwork.clear(row["account_id"])
            return "reauth_required" if mark_reauth(db, row, now) else "superseded"
        if isinstance(exc, RateLimited):
            delay, code = max(60, exc.retry_after), "RATE_LIMITED"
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
        _, following = schedule_window(now, self.config.sync_times)
        retry_at = now + delay
        changed = db.execute(
            """UPDATE musicops_bindings SET next_attempt_at=?, last_error_code=?,
                      consecutive_failures=?, updated_at=?
               WHERE account_id=? AND binding_version=? AND status='active'""",
            (
                retry_at
                if isinstance(exc, RateLimited) and self.client.path
                else min(retry_at, following),
                code,
                row["consecutive_failures"] + 1,
                now,
                row["account_id"],
                row["binding_version"],
            ),
        )
        return code.lower() if changed.rowcount else "superseded"

    def _attempts(
        self, db: sqlite3.Connection, now: int, previous: int, following: int
    ) -> list[tuple[int, int, int, int | None]]:
        catch_up = now - previous < 3600
        attempts: list[tuple[int, int, int, int | None]] = []
        for row in db.execute(
            """SELECT account_id, binding_version, last_scheduled_slot, next_attempt_at,
                      last_error_code, updated_at FROM musicops_bindings
               WHERE status='active' AND (next_attempt_at IS NOT NULL OR
                   (? AND (last_scheduled_slot IS NULL OR last_scheduled_slot < ?)))""",
            (catch_up, previous),
        ):
            account = row["account_id"]
            due = queued_attempt_at(row, previous)
            if self.client.path and row["last_error_code"] == "RATE_LIMITED":
                due = row["next_attempt_at"]
            if (
                self.client.path
                and row["last_error_code"] == "RATE_LIMITED"
                and row["next_attempt_at"]
                and row["next_attempt_at"] > now
            ):
                attempts.append(
                    (row["next_attempt_at"], account, row["binding_version"], None)
                )
                continue
            slot = None
            if catch_up and (row["last_scheduled_slot"] or 0) < previous:
                scheduled_at = min(
                    previous + scheduled_jitter(account, previous), following - 1
                )
                if row["last_error_code"] and due is not None:
                    # A manual/backfill attempt can fail after this slot starts,
                    # while its jitter is still pending. Honor that retry deadline.
                    scheduled_at = max(scheduled_at, due)
                if due is None or scheduled_at <= max(now, due):
                    slot, due = previous, scheduled_at
            if due is not None:
                attempts.append((due, account, row["binding_version"], slot))
        return sorted(attempts)

    def _drain(self) -> None:
        with closing(connect(self.path)) as db:
            now = int(time())
            previous, following = schedule_window(now, self.config.sync_times)
            for due, account, version, slot in self._attempts(
                db, now, previous, following
            ):
                if not due <= int(time()) < following or self.stop.is_set():
                    break
                db.execute("BEGIN IMMEDIATE")
                with db:
                    row = db.execute(
                        """SELECT * FROM musicops_bindings WHERE account_id=? AND binding_version=?
                           AND status='active'""",
                        (account, version),
                    ).fetchone()
                    if row is None:
                        continue
                    if slot is not None:
                        # Claim before I/O. A crash can interrupt this request, but
                        # no other process will send it again for this account/slot.
                        claimed = db.execute(
                            """UPDATE musicops_bindings SET last_scheduled_slot=?, last_requested_at=?,
                                      next_attempt_at=NULL WHERE account_id=?
                               AND (last_scheduled_slot IS NULL OR last_scheduled_slot < ?)""",
                            (slot, int(time()), account, slot),
                        )
                        if not claimed.rowcount:
                            continue
                        if self.config.incremental:
                            db.execute(
                                "UPDATE musicops_bindings SET next_attempt_at=? WHERE account_id=?",
                                (int(time()) + 60, account),
                            )
                try:
                    outcome = self.sync_account(db, row, scheduled=slot is not None)
                except sqlite3.Error as exc:
                    log.warning("MusicOps account write failed")
                    outcome = self._failure(db, row, exc)
                observer = current_observer.get()
                if observer is not None:
                    observer.musicops_sync.labels(outcome).inc()

    def poll(self) -> int:
        now = int(time())
        previous, following = schedule_window(now, self.config.sync_times)
        with closing(connect(self.path)) as db:
            today = shanghai_today(now)
            if self._last_prune != today:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        "UPDATE musicops_plays SET detail=NULL WHERE detail IS NOT NULL AND day<?",
                        (str(today - 7 * DAY),),
                    )
                    db.execute(
                        "DELETE FROM musicops_top_tracks WHERE day<?",
                        (str(today - 8 * DAY),),
                    )
                    db.execute("DELETE FROM musicops_quota WHERE expires<=?", (now,))
                    if self._last_prune is None:
                        if self.config.incremental:
                            db.execute(
                                """UPDATE musicops_bindings SET next_attempt_at=coalesce(next_attempt_at,?)
                                WHERE status='active' AND NOT EXISTS(SELECT 1 FROM musicops_sync_state s
                                WHERE s.account_id=musicops_bindings.account_id AND s.binding_version=musicops_bindings.binding_version)""",
                                (now,),
                            )
                        else:
                            db.execute(
                                """UPDATE musicops_bindings SET backfill_from=max(backfill_from,?),
                                backfill_to=?,backfill_done_through=NULL,next_attempt_at=?
                                WHERE status='active' AND account_id IN (SELECT account_id FROM musicops_sync_state)""",
                                (str(today - 365 * DAY), str(today), now),
                            )
                            for table in (
                                "musicops_sync_state",
                                "musicops_seen_pages",
                                "musicops_plays",
                                "musicops_dirty_days",
                            ):
                                db.execute(f"DELETE FROM {table}")
                self._last_prune = today
            attempts = self._attempts(db, now, previous, following)
        due = min(following, attempts[0][0]) if attempts else following
        if due > now:
            return min(60, due - now)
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
