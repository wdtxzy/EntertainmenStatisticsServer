"""Leased, restartable MusicOps replay. Only published snapshots feed statistics."""

import hashlib
import hmac
import json
import secrets
import sqlite3
from collections.abc import Iterable
from datetime import date
from typing import TYPE_CHECKING

from .musicops_client import (
    CursorExpired,
    ListeningDay,
    Track,
    Unavailable,
    count_event,
)
from .periods import DAY

if TYPE_CHECKING:
    from .musicops_sync import MusicOpsSync


class Superseded(Exception):
    pass


def clear_workspace(db: sqlite3.Connection, owner: int) -> None:
    for table in (
        "musicops_sync_state",
        "musicops_seen_pages",
        "musicops_dirty_days",
        "musicops_plays",
    ):
        db.execute(f"DELETE FROM {table} WHERE account_id=?", (owner,))


def mark_dates(db: sqlite3.Connection, owner: int, days: Iterable[date]) -> None:
    db.executemany(
        "INSERT OR IGNORE INTO musicops_dirty_days(account_id,day) VALUES (?,?)",
        ((owner, str(d)) for d in days),
    )


def span(first: date, last: date) -> Iterable[date]:
    return (first + i * DAY for i in range((last - first).days + 1))


def next_range(
    db: sqlite3.Connection, owner: int, today: date
) -> tuple[date, date] | None:
    rows = db.execute(
        """SELECT day FROM musicops_dirty_days WHERE account_id=? AND day<=?
                       AND snapshot IS NULL ORDER BY day LIMIT 366""",
        (owner, str(today)),
    ).fetchall()
    if not rows:
        return None
    first = last = date.fromisoformat(rows[0][0])
    for r in rows[1:]:
        if str(last + DAY) != r[0]:
            break
        last += DAY
    return first, last


class Replay:
    """One bounded slice. Each page/range commits its own revision and checkpoint."""

    def __init__(
        self,
        service: "MusicOpsSync",
        db: sqlite3.Connection,
        row: sqlite3.Row,
        now: int,
        today: date,
    ):
        self.service = service
        self.db = db
        self.row = row
        self.owner = row["account_id"]
        self.version = row["binding_version"]
        self.today = today
        self.now = now
        self.floor = today - 7 * DAY
        self.token = service.token(row)

    def state(self) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM musicops_sync_state WHERE account_id=? AND binding_version=?",
            (self.owner, self.version),
        ).fetchone()

    def guard(self, prior: sqlite3.Row | None) -> None:
        current = self.state()
        if (prior is None) != (current is None) or (
            prior
            and current
            and (prior["generation"], prior["revision"])
            != (current["generation"], current["revision"])
        ):
            raise Superseded
        if not self.db.execute(
            """UPDATE musicops_bindings SET next_attempt_at=?,last_error_code=NULL
            WHERE account_id=? AND binding_version=? AND status='active'""",
            (self.now + 2, self.owner, self.version),
        ).rowcount:
            raise Superseded
        self.db.execute(
            "UPDATE musicops_sync_state SET revision=revision+1 WHERE account_id=?",
            (self.owner,),
        )

    def start(self, old: sqlite3.Row | None) -> None:
        profile = self.service.client.profile(self.token)
        if profile.user_id != self.row["upstream_user_id"]:
            raise Unavailable
        first = profile.first_date or self.today
        if first > self.today:
            raise Unavailable
        # Preserve the current source's old coverage even if all plays were deleted.
        if self.row["backfill_from"]:
            first = min(first, date.fromisoformat(self.row["backfill_from"]))
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            self.guard(old)
            self.db.execute(
                "DELETE FROM musicops_seen_pages WHERE account_id=?", (self.owner,)
            )
            if old and old["rebuilding"]:
                self.db.execute(
                    "DELETE FROM musicops_plays WHERE account_id=? AND generation=?",
                    (self.owner, old["generation"]),
                )
            self.db.execute(
                "DELETE FROM musicops_dirty_days WHERE account_id=?", (self.owner,)
            )
            self.db.execute(
                """INSERT OR REPLACE INTO musicops_sync_state
                (account_id,binding_version,generation,oldest_dirty_at) VALUES(?,?,?,?)""",
                (self.owner, self.version, secrets.token_bytes(32), self.now),
            )
            self.db.execute(
                """UPDATE musicops_bindings SET backfill_from=?,backfill_to=?,
                backfill_done_through=NULL WHERE account_id=?""",
                (str(first), str(self.today), self.owner),
            )
        count_event("rebuild" if old else "bootstrap")

    def page(self, s: sqlite3.Row) -> None:
        page = self.service.client.changes(self.token, s["page_cursor"])
        dirty = set(page.affected_dates)
        generation = s["generation"]
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            self.guard(s)
            if page.items:
                digest = hashlib.sha256(page.next_cursor.encode()).digest()
                if (
                    page.next_cursor == s["cursor"]
                    or not self.db.execute(
                        "INSERT OR IGNORE INTO musicops_seen_pages VALUES(?,?)",
                        (self.owner, digest),
                    ).rowcount
                ):
                    raise Unavailable
            for item in page.items:
                key = hmac.digest(generation, item.play_id.encode(), "sha256")
                args = (self.owner, generation, key)
                old = self.db.execute(
                    """DELETE FROM musicops_plays WHERE account_id=? AND generation=?
                    AND play_key=? RETURNING day""",
                    args,
                ).fetchone()
                if old:
                    dirty.add(date.fromisoformat(old[0]))
                if item.date:
                    dirty.add(item.date)
                elif not old:
                    self.db.execute(
                        "UPDATE musicops_sync_state SET audited=NULL WHERE account_id=?",
                        (self.owner,),
                    )
                if item.op == "delete" or item.date is None:
                    continue
                detail = None
                if self.floor <= item.date <= self.today:
                    detail = item.model_dump_json(
                        exclude={"play_id", "source", "op", "updated_at"}
                    )
                self.db.execute(
                    "INSERT INTO musicops_plays VALUES(?,?,?,?,?)",
                    (*args, str(item.date), detail),
                )
            # Old tombstones in an initial log must not mask pre-binding manual days.
            if not s["rebuilding"]:
                mark_dates(self.db, self.owner, dirty)
                if dirty:
                    self.db.execute(
                        "UPDATE musicops_bindings SET backfill_from=min(backfill_from,?) WHERE account_id=?",
                        (str(min(dirty)), self.owner),
                    )
            if not page.has_more:
                self.schedule_days()
            self.db.execute(
                """UPDATE musicops_sync_state SET page_cursor=?,phase=?,target=?,
                oldest_dirty_at=coalesce(oldest_dirty_at,?) WHERE account_id=?""",
                (
                    page.next_cursor,
                    "replay" if page.has_more else "days",
                    str(self.today),
                    self.now,
                    self.owner,
                ),
            )

    def schedule_days(self) -> None:
        s = self.db.execute(
            """SELECT s.*,b.backfill_from FROM musicops_sync_state s
            JOIN musicops_bindings b USING(account_id,binding_version)
            WHERE account_id=?""",
            (self.owner,),
        ).fetchone()
        first = date.fromisoformat(s["backfill_from"])
        if s["rebuilding"]:
            earliest = self.db.execute(
                "SELECT min(day) FROM musicops_plays WHERE account_id=? AND generation=?",
                (self.owner, s["generation"]),
            ).fetchone()[0]
            if earliest:
                first = min(first, date.fromisoformat(earliest))
            self.db.execute(
                "UPDATE musicops_bindings SET backfill_from=?,backfill_to=? WHERE account_id=?",
                (str(first), str(self.today), self.owner),
            )
        audit = (
            not s["audited"]
            or date.fromisoformat(s["audited"]) <= self.today - 30 * DAY
        )
        if audit:
            mark_dates(self.db, self.owner, span(first, self.today))
            self.db.execute(
                "UPDATE musicops_sync_state SET audited=? WHERE account_id=?",
                (str(self.today), self.owner),
            )
        elif s["calibrated"] != str(self.today):
            start = min(self.floor, date.fromisoformat(s["calibrated"]))
            mark_dates(self.db, self.owner, span(max(first, start), self.today))
        self.db.execute(
            """INSERT OR IGNORE INTO musicops_dirty_days(account_id,day)
            SELECT account_id,day FROM musicops_listening_days
            WHERE account_id=? AND day>=? AND day<? AND finalized=0""",
            (self.owner, str(first), str(self.today)),
        )

    def stage(self, s: sqlite3.Row, first: date, last: date) -> None:
        days = self.service.client.days(self.token, first, last)
        fetched_today = self.service.today()
        if any(
            (d.date < self.today - DAY and not d.finalized)
            or (d.date >= fetched_today and d.finalized)
            for d in days
        ):
            raise Unavailable
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            self.guard(s)
            self.db.executemany(
                "UPDATE musicops_dirty_days SET snapshot=? WHERE account_id=? AND day=?",
                ((d.model_dump_json(), self.owner, str(d.date)) for d in days),
            )
            if s["rebuilding"]:
                self.db.execute(
                    "UPDATE musicops_bindings SET backfill_done_through=? WHERE account_id=?",
                    (str(last), self.owner),
                )

    def publish(self, s: sqlite3.Row) -> None:
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            self.guard(s)
            if s["rebuilding"]:
                self.db.execute(
                    "DELETE FROM musicops_top_tracks WHERE account_id=?", (self.owner,)
                )
                self.db.execute(
                    "DELETE FROM musicops_plays WHERE account_id=? AND generation<>?",
                    (self.owner, s["generation"]),
                )
            records = self.db.execute(
                """SELECT snapshot FROM musicops_dirty_days
                WHERE account_id=? AND snapshot IS NOT NULL""",
                (self.owner,),
            )
            for row in records:
                day = ListeningDay.model_validate(json.loads(row[0]))
                iso = str(day.date)
                self.db.execute(
                    """INSERT OR REPLACE INTO musicops_listening_days
                    VALUES(?,?,?,?,?,?,?)""",
                    (
                        self.owner,
                        iso,
                        day.duration_seconds,
                        day.play_count,
                        day.finalized,
                        day.updated_at,
                        self.now,
                    ),
                )
                if not self.floor <= day.date < self.today:
                    continue
                self.db.execute(
                    "DELETE FROM musicops_top_tracks WHERE account_id=? AND day=?",
                    (self.owner, iso),
                )
                if not day.finalized:
                    continue
                details = self.db.execute(
                    """SELECT detail FROM musicops_plays
                    WHERE account_id=? AND generation=? AND day=?""",
                    (self.owner, s["generation"], iso),
                ).fetchall()
                if day.play_count and (
                    not details or any(r[0] is None for r in details)
                ):
                    continue  # Missing chart is a durable history repair request.
                tracks = (
                    [
                        Track.model_validate(
                            dict(json.loads(r[0]), play_id="", source="")
                        )
                        for r in details
                    ]
                    if day.play_count
                    else []
                )
                self.service.publish_chart(
                    self.db,
                    self.owner,
                    iso,
                    self.service._top_groups(tracks),
                    False,
                    self.now,
                )
            self.db.execute(
                "DELETE FROM musicops_seen_pages WHERE account_id=?", (self.owner,)
            )
            if s["rebuilding"] and self.db.execute(
                "SELECT backfill_from FROM musicops_bindings WHERE account_id=?",
                (self.owner,),
            ).fetchone()[0] == str(self.today):
                self.service.publish_chart(
                    self.db, self.owner, str(self.today - DAY), [], False, self.now
                )
            self.db.execute(
                "DELETE FROM musicops_dirty_days WHERE account_id=? AND snapshot IS NOT NULL",
                (self.owner,),
            )
            self.db.execute(
                """UPDATE musicops_sync_state SET cursor=page_cursor,phase='ready',
                rebuilding=0,calibrated=target,oldest_dirty_at=NULL WHERE account_id=?""",
                (self.owner,),
            )
            self.db.execute(
                """UPDATE musicops_bindings SET last_success_at=?,consecutive_failures=0,
                updated_at=?,next_attempt_at=? WHERE account_id=?""",
                (
                    self.now,
                    self.now,
                    None if s["target"] == str(self.service.today()) else self.now,
                    self.owner,
                ),
            )

    def repair(self) -> None:
        missing = self.db.execute(
            """SELECT day FROM musicops_listening_days d
            WHERE account_id=? AND day>=max(?,?) AND day<? AND finalized
            AND NOT EXISTS (SELECT 1 FROM musicops_top_tracks t WHERE t.account_id=d.account_id AND t.day=d.day)
            ORDER BY day DESC""",
            (self.owner, str(self.floor), self.row["backfill_from"], str(self.today)),
        ).fetchall()
        for r in missing:
            count_event("history_repair")
            self.service._store_top_tracks(
                self.db, self.row, self.token, date.fromisoformat(r[0])
            )

    def run(self) -> str:
        for _ in range(3):
            s = self.state()
            if s is None:
                self.start(None)
                return "bootstrap"
            if s["phase"] != "days":
                try:
                    self.page(s)
                except CursorExpired:
                    if not s["page_cursor"]:
                        raise Unavailable from None
                    self.start(s)
                    if s["rebuilding"]:
                        # The replacement stream itself expired. Retry from
                        # scratch with backoff, never from the stale cursor.
                        raise Unavailable from None
                    return "rebuild"
            else:
                period = next_range(
                    self.db, self.owner, date.fromisoformat(s["target"])
                )
                if period:
                    self.stage(s, *period)
                else:
                    self.publish(s)
                    self.repair()
                    return "success"
        return "checkpoint"
