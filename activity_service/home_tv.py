import asyncio
import json
import logging
import os
import sqlite3
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import copy_context
from datetime import datetime, timedelta
from enum import StrEnum
from functools import partial
from pathlib import Path
from threading import Event

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field, JsonValue

from . import tv_sources as source
from .auth import OptionalIdentity, Session
from .config import ConfigurationError, load_ptgen_key
from .db import Database, connect, initialize
from .jobs import run_job
from .observability import ObservedRoute
from .periods import SHANGHAI

log = logging.getLogger("uvicorn.error.activity")

router = APIRouter(route_class=ObservedRoute, prefix="/v1/home", tags=["home"])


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


class HomeShow(BaseModel):
    douban_id: str
    douban_url: str
    title: str
    poster_url: str | None
    rating: float | None
    episodes_info: str
    rank: int | None
    newly_completed: bool
    ptgen: JsonValue
    completed: bool
    episodes_count: int | None
    subscribed: bool


class HomeChart(BaseModel):
    category: Category
    title: str
    items: list[HomeShow]


class HomeFeed(BaseModel):
    refreshed_at: datetime | None
    categories: list[HomeChart]
    ptgen_missing_douban_ids: list[str] = Field(
        description="Unique Douban IDs of displayed shows whose PTGen metadata is null."
    )


def latest_sunday(now: datetime) -> datetime:
    now = now.astimezone(SHANGHAI)
    sunday = now.replace(hour=9, minute=0, second=0, microsecond=0) - timedelta(
        days=(now.weekday() + 1) % 7
    )
    return sunday - timedelta(days=7) if now < sunday else sunday


def refresh(
    database_path: Path,
    token: str,
    now: datetime,
    stop: Event,
    *,
    force: bool = False,
) -> bool:
    # Docker runs on Linux. Import here so the read API can also run without the scheduler.
    import fcntl

    week = latest_sunday(now).date().isoformat()
    lock_path = database_path.with_name(f".{database_path.name}.tv-refresh.lock")
    with lock_path.open("a") as lock, closing(connect(database_path)) as database:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        last = database.execute(
            "SELECT week FROM home_tv_refresh WHERE id = 1"
        ).fetchone()
        if not force and last is not None and last["week"] >= week:
            return True
        return collect(database, token, week, stop)


def ordered_fetch[T](work: Callable[[str], T], ids: Iterable[str]) -> list[T]:
    workers = max(1, min(4, int(os.environ.get("ACTIVITY_TV_FETCH_WORKERS", "4"))))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tv-fetch") as pool:
        futures = [pool.submit(copy_context().run, work, show_id) for show_id in ids]
        return [future.result() for future in futures]


def collect(database: sqlite3.Connection, token: str, week: str, stop: Event) -> bool:
    chart_entries: dict[tuple[Category, str], int] = {}
    samples: dict[str, dict] = {}
    for category, (_, source_type) in CATEGORIES.items():
        if stop.is_set():
            return False
        for rank, item in enumerate(source.fetch_chart(source_type), start=1):
            douban_id = item["id"]
            samples.setdefault(douban_id, item)
            chart_entries.setdefault((category, douban_id), rank)

    previous = {
        row["douban_id"]: dict(row)
        for row in database.execute("SELECT * FROM home_tv_shows")
    }
    pending = (show_id for show_id, row in previous.items() if not row["completed"])
    newly_completed = (
        show_id
        for show_id, row in previous.items()
        if row["newly_completed_week"] == week
    )
    show_ids = dict.fromkeys((*samples, *pending, *newly_completed))
    douban_limited = Event()

    def fetch_show(show_id: str) -> tuple | None:
        if stop.is_set():
            return None
        old = previous.get(show_id, {})
        item = samples.get(show_id, {})
        result = source.explicit_completion(item)
        detail = item
        count = item.get("episodes_count")
        need_detail = not old.get("completed") and (
            result.state != "completed"
            or type(count) is not int
            or count <= 0
        )
        if need_detail and not douban_limited.is_set():
            try:
                detail = source.fetch_detail(show_id)
            except source.ProviderError as exc:
                if exc.status == 429:
                    douban_limited.set()
                log.warning("Douban details unavailable for show %s", show_id)
            else:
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
                            result = source.fetch_tvmaze_completion(detail, datetime.now(SHANGHAI))
                    except source.ProviderError as exc:
                        log.warning("TVMaze completion unavailable for show %s (%s)", show_id, type(exc).__name__)

        was_completed = old.get("completed", False)
        completed = bool(result.completed or was_completed)
        state = "completed" if completed else result.state
        label = result.label or old.get("episodes_info", "")
        if was_completed and not result.completed:
            label = old["episodes_info"]
        episodes_count = result.episodes_count
        if episodes_count is None:
            value = detail.get("episodes_count") if isinstance(detail, dict) else None
            episodes_count = value if type(value) is int and value > 0 else old.get("episodes_count")
        completed_week = old.get("newly_completed_week")
        if old and completed and not was_completed:
            completed_week = week
        return (
            show_id,
            detail.get("title") or item.get("title") or old.get("title", show_id),
            source.poster_url(detail) or source.poster_url(item) or old.get("poster_url"),
            source.rating_value(detail) or source.rating_value(item) or old.get("rating"),
            label,
            int(completed),
            completed_week,
            episodes_count,
            state,
            result.source,
            datetime.now(SHANGHAI).isoformat(),
            result.external_show_id,
            result.last_episode_airdate,
            old.get("ptgen_json"),
        )

    revised = [row for row in ordered_fetch(fetch_show, show_ids) if row is not None]
    if stop.is_set():
        return False
    database.execute("BEGIN IMMEDIATE")
    with database:
        database.executemany(
            """
            INSERT INTO home_tv_shows
                (douban_id, title, poster_url, rating, episodes_info, completed,
                 newly_completed_week, episodes_count, completion_state,
                 completion_source, completion_checked_at, external_show_id,
                 last_episode_airdate, ptgen_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                ptgen_json = excluded.ptgen_json
            """,
            revised,
        )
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
            INSERT INTO home_tv_refresh (id, week, refreshed_at) VALUES (1, ?, ?)
            ON CONFLICT (id) DO UPDATE SET week = excluded.week, refreshed_at = excluded.refreshed_at
            """,
            (week, datetime.now(SHANGHAI).isoformat()),
        )
    backfill_ptgen(database, token, samples, revised, week, stop)
    return True


def backfill_ptgen(
    database: sqlite3.Connection,
    token: str,
    samples: dict[str, dict],
    revised: list[tuple],
    week: str,
    stop: Event,
) -> None:
    if not token:
        return
    unavailable = Event()
    displayed = list(samples)
    displayed.extend(
        show_id for show_id, *_rest in revised if _rest[5] == week and show_id not in samples
    )
    missing = {row["douban_id"] for row in database.execute(
        "SELECT douban_id FROM home_tv_shows WHERE ptgen_json IS NULL"
    )}

    def fetch_missing(show_id: str) -> tuple[str, str] | None:
        if stop.is_set() or unavailable.is_set():
            return None
        try:
            return json.dumps(source.fetch_ptgen(show_id, token), ensure_ascii=False), show_id
        except source.ProviderError as exc:
            if exc.status in (401, 403, 429):
                unavailable.set()
            log.warning("PTGen metadata unavailable for show %s", show_id)
            return None

    rows = ordered_fetch(fetch_missing, (show_id for show_id in displayed if show_id in missing))
    with database:
        database.execute("BEGIN IMMEDIATE")
        database.executemany("UPDATE home_tv_shows SET ptgen_json = ? WHERE douban_id = ?",
                             (row for row in rows if row is not None))


async def run_weekly(database_path: Path, token: str, stop: Event, cipher=None) -> None:
    while not stop.is_set():
        now = datetime.now(SHANGHAI)
        try:
            done = await asyncio.to_thread(
                run_job, database_path, "weekly_tv", partial(refresh, database_path, token, now, stop),
                since=latest_sunday(now).timestamp(),
            )
            if done and cipher is not None:
                from .tv_completion import scan_once

                await asyncio.to_thread(
                    run_job, database_path, "completion", partial(scan_once, database_path, cipher, now),
                    since=now.timestamp(),
                )
        except (source.ProviderError, sqlite3.Error, OSError) as exc:
            log.warning(
                "TV charts refresh failed (%s); retrying in 15 minutes",
                type(exc).__name__,
            )
            done = False
        delay: float = 15 * 60
        if done:
            next_run = latest_sunday(now) + timedelta(days=7)
            delay = max(1, (next_run - datetime.now(SHANGHAI)).total_seconds())
        await asyncio.sleep(delay)


@router.get(
    "/tv-shows",
    openapi_extra={"security": [{}]},
    responses={
        401: {"description": "Invalid or expired session credentials"},
        429: {"description": "Anonymous home feed rate limit reached"},
    },
)
def home_feed(
    request: Request, response: Response, database: Database, session: OptionalIdentity
) -> HomeFeed:
    if session is None:
        request.app.state.auth_rate_limiter.check(request, "anonymous_home", limit=30)
        response.headers["Cache-Control"] = "public, max-age=300"
        response.headers["Vary"] = "Cookie, Authorization"

    database.execute("BEGIN")
    with database:
        state = database.execute(
            "SELECT week, refreshed_at FROM home_tv_refresh"
        ).fetchone()
        week = state["week"] if state is not None else None
        rows = database.execute(
            """
            SELECT category, home_tv_shows.*,
                   CASE WHEN in_chart = 1 THEN rank END AS visible_rank
            FROM home_tv_charts JOIN home_tv_shows USING (douban_id)
            WHERE in_chart = 1 OR (completed = 1 AND newly_completed_week = ?)
            ORDER BY in_chart DESC, rank ASC, douban_id ASC
            """,
            (week,),
        ).fetchall()

        subscribed_ids: set[str] = set()
        if isinstance(session, Session):
            subscribed_ids = {
                row["douban_id"]
                for row in database.execute(
                    "SELECT douban_id FROM tv_completion_subscriptions "
                    "WHERE account_id = ? AND status = 'pending'",
                    (session.user_id,),
                )
            }

    by_category = {
        key: HomeChart(category=key, title=title, items=[])
        for key, (title, _) in CATEGORIES.items()
    }
    for row in rows:
        show_id = row["douban_id"]
        by_category[row["category"]].items.append(
            HomeShow(
                douban_id=show_id,
                douban_url=source.douban_url(show_id),
                title=row["title"],
                poster_url=row["poster_url"],
                rating=row["rating"],
                episodes_info=row["episodes_info"],
                rank=row["visible_rank"],
                newly_completed=week is not None
                and row["newly_completed_week"] == week,
                ptgen=json.loads(row["ptgen_json"])
                if row["ptgen_json"] is not None
                else None,
                completed=bool(row["completed"]),
                episodes_count=row["episodes_count"],
                subscribed=not bool(row["completed"]) and show_id in subscribed_ids,
            )
        )
    categories = list(by_category.values())
    missing_ids = dict.fromkeys(
        item.douban_id
        for category in categories
        for item in category.items
        if item.ptgen is None
    )
    return HomeFeed(
        refreshed_at=state["refreshed_at"] if state is not None else None,
        categories=categories,
        ptgen_missing_douban_ids=list(missing_ids),
    )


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
