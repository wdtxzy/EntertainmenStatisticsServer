import asyncio
import json
import logging
import os
import re
import sqlite3
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import copy_context
from datetime import datetime, time, timedelta
from enum import StrEnum
from functools import partial
from pathlib import Path
from threading import Event

from . import tv_schedule
from . import tv_sources as source
from .config import ConfigurationError, load_ptgen_key
from .db import connect, initialize
from .jobs import run_job
from .periods import SHANGHAI

log = logging.getLogger("uvicorn.error.activity")


class Category(StrEnum):
    DOMESTIC = "domestic"
    WESTERN = "western"
    JAPANESE = "japanese"
    KOREAN = "korean"


CATEGORIES = {
    Category.DOMESTIC: ("国产剧", "tv_domestic"),
    Category.WESTERN: ("欧美剧", "tv_american"),
    Category.JAPANESE: ("日剧", "tv_japanese"),
    Category.KOREAN: ("韩剧", "tv_korean"),
}


def shows_per_category() -> int:
    try:
        value = int(os.environ.get("ACTIVITY_HOME_TV_PER_CATEGORY", "10"))
    except ValueError:
        return 10
    return max(1, min(source.CHART_LIMIT, value))


def latest_sunday(now: datetime) -> datetime:
    now = now.astimezone(SHANGHAI)
    sunday = now.replace(hour=9, minute=0, second=0, microsecond=0) - timedelta(
        days=(now.weekday() + 1) % 7
    )
    return sunday - timedelta(days=7) if now < sunday else sunday


def latest_daily(now: datetime) -> datetime:
    value = os.environ.get("ACTIVITY_TV_REFRESH_TIME", "05:00")
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        log.warning("Invalid ACTIVITY_TV_REFRESH_TIME, using 05:00 Shanghai")
        value = "05:00"
    local = now.astimezone(SHANGHAI)
    slot = datetime.combine(local.date(), time.fromisoformat(value), SHANGHAI)
    return slot if slot <= local else slot - timedelta(days=1)


def next_attempt(db: sqlite3.Connection, slot: datetime) -> datetime:
    day = slot.date().isoformat()
    tomorrow = slot + timedelta(days=1)
    state = db.execute("SELECT refresh_day FROM home_tv_refresh WHERE id=1").fetchone()
    if state and state["refresh_day"] and state["refresh_day"] >= day:
        return tomorrow
    attempt = db.execute(
        "SELECT attempts, retry_at FROM home_tv_attempts WHERE refresh_day=?", (day,)
    ).fetchone()
    if not attempt:
        return slot
    if attempt["attempts"] >= 3:
        return tomorrow
    return datetime.fromtimestamp(
        min(tomorrow.timestamp(), attempt["retry_at"]), SHANGHAI
    )


def _reserve(db: sqlite3.Connection, day: str, now: datetime) -> int:
    # Persist before I/O so restarting or changing worker cannot reset the budget.
    return db.execute(
        """
        INSERT INTO home_tv_attempts(id, refresh_day, attempts, retry_at)
        VALUES (1, ?, 1, ?)
        ON CONFLICT(id) DO UPDATE SET refresh_day=excluded.refresh_day,
            attempts=CASE WHEN refresh_day=excluded.refresh_day THEN attempts+1 ELSE 1 END,
            charts_json=CASE WHEN refresh_day=excluded.refresh_day THEN charts_json ELSE '{}' END,
            retry_at=CASE WHEN refresh_day=excluded.refresh_day THEN ? ELSE excluded.retry_at END
        RETURNING attempts
        """,
        (day, now.timestamp() + 15 * 60, now.timestamp() + 45 * 60),
    ).fetchone()[0]


def refresh(
    database_path: Path,
    token: str,
    now: datetime,
    stop: Event,
    *,
    force: bool = False,
    scheduled: bool = False,
) -> bool:
    import fcntl

    slot = latest_daily(now)
    day = slot.date().isoformat()
    week = latest_sunday(now).date().isoformat()
    lock_path = database_path.with_name(f".{database_path.name}.tv-refresh.lock")
    with lock_path.open("a") as lock, closing(connect(database_path)) as database:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        if not force and next_attempt(database, slot) > now:
            return not scheduled
        attempt = _reserve(database, day, now) if scheduled else 0
        try:
            with source.tvmaze_batch():
                return collect(
                    database,
                    token,
                    week,
                    day,
                    stop,
                    deadline=slot + timedelta(days=1) if scheduled else None,
                )
        except (source.ProviderError, sqlite3.Error, OSError) as exc:
            if scheduled and isinstance(exc, source.ProviderError) and exc.retry_after:
                database.execute(
                    "UPDATE home_tv_attempts SET retry_at=max(retry_at, ?) WHERE id=1",
                    (datetime.now(SHANGHAI).timestamp() + exc.retry_after,),
                )
            if attempt == 3:
                log.warning("TV refresh exhausted 3 attempts for %s", day)
            raise


def ordered_fetch[T](work: Callable[[str], T], ids: Iterable[str]) -> list[T]:
    workers = max(1, min(4, int(os.environ.get("ACTIVITY_TV_FETCH_WORKERS", "4"))))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tv-fetch") as pool:
        futures = [pool.submit(copy_context().run, work, show_id) for show_id in ids]
        return [future.result() for future in futures]


def collect(
    database: sqlite3.Connection,
    token: str,
    week: str,
    day: str,
    stop: Event,
    *,
    deadline: datetime | None = None,
) -> bool:
    def expired() -> bool:
        return stop.is_set() or (
            deadline is not None and datetime.now(SHANGHAI) >= deadline
        )

    # A partial set of charts is private staging data. Only a full collection
    # can replace the public snapshot, even across process restarts.
    staging = (
        database.execute(
            "SELECT charts_json FROM home_tv_attempts WHERE refresh_day=?", (day,)
        ).fetchone()
        if deadline
        else None
    )
    saved = json.loads(staging[0]) if staging else {}
    per_category = shows_per_category()
    chart_entries: dict[tuple[Category, str], int] = {}
    samples: dict[str, dict] = {}
    with source.stage("charts", len(CATEGORIES)) as charts:
        for category, (_, source_type) in CATEGORIES.items():
            if expired():
                return False
            if source_type not in saved:
                saved[source_type] = source.fetch_chart(source_type)
                if staging:
                    database.execute(
                        "UPDATE home_tv_attempts SET charts_json=? WHERE refresh_day=?",
                        (json.dumps(saved, ensure_ascii=False), day),
                    )
            # Keep the original chart for retries, but only enrich and publish
            # the configured ranks, including on retries with older staging data.
            for rank, item in enumerate(saved[source_type][:per_category], start=1):
                douban_id = item["id"]
                samples.setdefault(douban_id, item)
                chart_entries.setdefault((category, douban_id), rank)
            charts.received += 1

    ids = json.dumps(list(samples))
    previous = {
        row["douban_id"]: dict(row)
        for row in database.execute(
            "SELECT * FROM home_tv_shows WHERE douban_id IN (SELECT value FROM json_each(?))",
            (ids,),
        )
    }
    douban_limited = Event()

    def fetch_show(show_id: str) -> tuple[tuple, dict, bool] | None:
        if expired():
            return None
        old = previous.get(show_id, {})
        item = samples[show_id]
        result = source.explicit_completion(item)
        detail = item
        count = item.get("episodes_count")
        recheck = old.get("completion_source") == "tvmaze"
        need_detail = (recheck or not old.get("completed")) and (
            result.state != "completed" or type(count) is not int or count <= 0
        )
        available = not need_detail
        if need_detail and not douban_limited.is_set():
            try:
                detail = source.fetch_detail(show_id)
            except source.ProviderError as exc:
                if exc.status == 429:
                    douban_limited.set()
                log.warning("Douban details unavailable for show %s", show_id)
            else:
                available = True
                detail_result = source.explicit_completion(detail)
                if result.state != "completed" or detail_result.completed:
                    result = detail_result
                if result.state == "unknown":
                    try:
                        if old.get("external_show_id"):
                            result = source.fetch_tvmaze_completion(
                                detail, datetime.now(SHANGHAI), old["external_show_id"]
                            )
                        else:
                            result = source.fetch_tvmaze_completion(
                                detail, datetime.now(SHANGHAI)
                            )
                    except source.ProviderError as exc:
                        log.warning(
                            "TVMaze completion unavailable for show %s (%s)",
                            show_id,
                            type(exc).__name__,
                        )

        was_completed = old.get("completed", False)
        # A failed fetch is not evidence of an earlier false positive.
        revoke = recheck and available and result.state == "pending"
        completed = bool(result.completed or (was_completed and not revoke))
        state = "completed" if completed else result.state
        label = result.label or old.get("episodes_info", "")
        if completed and was_completed and not result.completed:
            label = old["episodes_info"]
        episodes_count = result.episodes_count
        if episodes_count is None:
            value = detail.get("episodes_count") if isinstance(detail, dict) else None
            episodes_count = (
                value if type(value) is int and value > 0 else old.get("episodes_count")
            )
        completed_week = old.get("newly_completed_week") if completed else None
        if old and completed and not was_completed:
            completed_week = week
        row = (
            show_id,
            detail.get("title") or item.get("title") or old.get("title", show_id),
            source.poster_url(detail)
            or source.poster_url(item)
            or old.get("poster_url"),
            source.rating_value(detail)
            or source.rating_value(item)
            or old.get("rating"),
            label,
            int(completed),
            completed_week,
            episodes_count,
            state,
            old.get("completion_source")
            if completed and was_completed and not result.completed
            else result.source,
            datetime.now(SHANGHAI).isoformat(),
            result.external_show_id,
            result.last_episode_airdate,
            old.get("ptgen_json"),
            detail["is_released"]
            if isinstance(detail.get("is_released"), bool)
            else old.get("is_released"),
        )
        metadata = {**item, **detail, "title": row[1]}
        if old.get("ptgen_json"):
            ptgen = json.loads(old["ptgen_json"])
            if isinstance(ptgen, dict):
                for key, field in (
                    ("original_title", "foreign_title"),
                    ("year", "year"),
                    ("aka", "aka"),
                    ("countries", "region"),
                ):
                    if not metadata.get(key):
                        metadata[key] = ptgen.get(field)
        return row, metadata, available

    with source.stage("details", len(samples)) as details:
        fetched = [
            entry for entry in ordered_fetch(fetch_show, samples) if entry is not None
        ]
        details.received = sum(available for _, _, available in fetched)
    revised = [row for row, _, _ in fetched]
    visible = {row[0]: item for row, item, _ in fetched}
    mappings = {
        row["douban_id"]: row
        for row in database.execute(
            "SELECT * FROM home_tv_seasons WHERE douban_id IN (SELECT value FROM json_each(?))",
            (ids,),
        )
    }

    def fetch_airing(show_id: str) -> tuple[str, tv_schedule.Schedule] | None:
        if expired():
            return None
        try:
            schedule = tv_schedule.fetch_schedule(
                visible[show_id], mappings.get(show_id)
            )
        except source.ProviderError as exc:
            log.warning(
                "TVMaze schedule unavailable for show %s (%s)", show_id, exc.status
            )
            return None
        return (show_id, schedule) if schedule else None

    with source.stage("schedules", len(visible)) as schedules:
        airing = [
            pair for pair in ordered_fetch(fetch_airing, visible) if pair is not None
        ]
        schedules.received = len(airing)
    published = datetime.now(SHANGHAI)
    if stop.is_set() or (deadline and published >= deadline):
        return False
    with source.stage("publish", 1) as publication:
        _publish(database, week, day, published, revised, airing, chart_entries)
        publication.received = 1
    backfill_ptgen(database, token, visible, stop)
    return True


def _publish(
    database: sqlite3.Connection,
    week: str,
    day: str,
    published: datetime,
    revised: list[tuple],
    airing: list[tuple[str, tv_schedule.Schedule]],
    chart_entries: dict[tuple[Category, str], int],
) -> None:
    database.execute("BEGIN IMMEDIATE")
    with database:
        database.executemany(
            """
            INSERT INTO home_tv_shows
                (douban_id, title, poster_url, rating, episodes_info, completed,
                 newly_completed_week, episodes_count, completion_state,
                 completion_source, completion_checked_at, external_show_id,
                 last_episode_airdate, ptgen_json, is_released)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (douban_id) DO UPDATE SET
                title = excluded.title,
                poster_url = excluded.poster_url,
                rating = excluded.rating,
                episodes_info = excluded.episodes_info,
                completed = excluded.completed,
                newly_completed_week = excluded.newly_completed_week,
                episodes_count = excluded.episodes_count,
                completion_state = excluded.completion_state,
                completion_source = excluded.completion_source,
                completion_checked_at = excluded.completion_checked_at,
                external_show_id = COALESCE(excluded.external_show_id, home_tv_shows.external_show_id),
                last_episode_airdate = excluded.last_episode_airdate,
                ptgen_json = excluded.ptgen_json,
                is_released = excluded.is_released
            -- An independent historical scan may have confirmed completion
            -- while the daily collector was outside the write transaction.
            WHERE home_tv_shows.completed = 0 OR excluded.completed = 1
               OR (home_tv_shows.completion_source = 'tvmaze'
                   AND excluded.completion_state = 'pending'
                   AND COALESCE(home_tv_shows.completion_checked_at, '') <= excluded.completion_checked_at)
            """,
            revised,
        )
        for show_id, schedule in airing:
            tv_schedule.save_schedule(database, show_id, schedule, published)
        database.execute("UPDATE home_tv_charts SET in_chart = 0 WHERE in_chart = 1")
        database.executemany(
            """
            INSERT INTO home_tv_charts (category, douban_id, rank, in_chart)
            VALUES (?, ?, ?, 1)
            ON CONFLICT (category, douban_id) DO UPDATE SET rank = excluded.rank, in_chart = 1
            """,
            (
                (category, show_id, rank)
                for (category, show_id), rank in chart_entries.items()
            ),
        )
        database.execute(
            """
            INSERT INTO home_tv_refresh (id, week, refresh_day, refreshed_at) VALUES (1, ?, ?, ?)
            ON CONFLICT (id) DO UPDATE SET week = excluded.week, refresh_day = excluded.refresh_day,
                refreshed_at = excluded.refreshed_at
            """,
            (week, day, published.isoformat()),
        )
        database.execute("DELETE FROM home_tv_attempts WHERE refresh_day=?", (day,))


def backfill_ptgen(
    database: sqlite3.Connection,
    token: str,
    displayed: Iterable[str],
    stop: Event,
) -> None:
    if not token:
        return
    unavailable = Event()
    missing = {
        row["douban_id"]
        for row in database.execute(
            "SELECT douban_id FROM home_tv_shows WHERE ptgen_json IS NULL"
        )
    }

    def fetch_missing(show_id: str) -> tuple[str, str] | None:
        if stop.is_set() or unavailable.is_set():
            return None
        try:
            return json.dumps(
                source.fetch_ptgen(show_id, token), ensure_ascii=False
            ), show_id
        except source.ProviderError as exc:
            if exc.status in (401, 403, 429):
                unavailable.set()
            log.warning("PTGen metadata unavailable for show %s", show_id)
            return None

    targets = [show_id for show_id in displayed if show_id in missing]
    with source.stage("ptgen", len(targets)) as ptgen:
        rows = ordered_fetch(fetch_missing, targets)
        ptgen.received = sum(row is not None for row in rows)
    with database:
        database.execute("BEGIN IMMEDIATE")
        database.executemany(
            "UPDATE home_tv_shows SET ptgen_json = ? WHERE douban_id = ?",
            (row for row in rows if row is not None),
        )


def refresh_delay(path: Path, now: datetime) -> float:
    with closing(connect(path)) as db:
        row = db.execute(
            "SELECT refreshed_at FROM home_tv_refresh WHERE id=1"
        ).fetchone()
        if row and now - datetime.fromisoformat(row[0]) > timedelta(hours=26):
            log.warning(
                "TV snapshot is more than 26 hours old, refreshed_at=%s", row[0]
            )
        return max(0, (next_attempt(db, latest_daily(now)) - now).total_seconds())


async def run_daily_tv(
    database_path: Path, token: str, stop: Event, cipher=None
) -> None:
    while not stop.is_set():
        now = datetime.now(SHANGHAI)
        try:
            delay = await asyncio.to_thread(refresh_delay, database_path, now)
            if delay:
                await asyncio.sleep(min(delay, 900))
                continue
            done = await asyncio.to_thread(
                run_job,
                database_path,
                "daily_tv",
                partial(refresh, database_path, token, now, stop, scheduled=True),
            )
            if done and cipher is not None:
                from .tv_completion import scan_once

                await asyncio.to_thread(
                    run_job,
                    database_path,
                    "current_completion",
                    partial(scan_once, database_path, cipher, current_only=True),
                )
        except (source.ProviderError, sqlite3.Error, OSError) as exc:
            log.warning("TV refresh or follow-up scan failed (%s)", type(exc).__name__)
        # Recheck persisted deadlines, including when a different worker held the lease.
        await asyncio.sleep(5)


def main() -> None:
    try:
        ptgen_key = load_ptgen_key()
    except ConfigurationError as exc:
        raise SystemExit(str(exc)) from None
    path = Path(os.environ.get("ACTIVITY_DB_PATH", "data/activity.sqlite3"))
    initialize(path)
    if not refresh(
        path,
        ptgen_key,
        datetime.now(SHANGHAI),
        Event(),
        force=True,
    ):
        raise SystemExit("Another TV chart refresh is running")


if __name__ == "__main__":
    main()
