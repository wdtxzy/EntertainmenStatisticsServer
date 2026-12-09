import asyncio
import json
import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from threading import Event

from fastapi import APIRouter
from pydantic import BaseModel, Field, JsonValue

from . import tv_sources as source
from .config import ConfigurationError, load_ptgen_key
from .db import Database, connect, initialize
from .periods import SHANGHAI

log = logging.getLogger("uvicorn.error.activity")
router = APIRouter(prefix="/v1/home", tags=["home"])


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


def collect(database: sqlite3.Connection, token: str, week: str, stop: Event) -> bool:
    chart_entries = {}
    samples = {}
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
    revised = []
    douban_limited = False
    ptgen_unavailable = False
    for show_id in show_ids:
        if stop.is_set():
            return False
        old = previous.get(show_id, {})
        item = samples.get(show_id, {})
        completed, label = source.episode_status(item)
        if not completed and not old.get("completed") and not douban_limited:
            try:
                detail = source.fetch_detail(show_id)
            except source.ProviderError as exc:
                douban_limited = exc.status == 429
                log.warning("Douban details unavailable for show %s", show_id)
            else:
                completed, detail_label = source.episode_status(detail)
                label = detail_label or label

        was_completed = old.get("completed", False)
        if was_completed and not completed:
            label = old["episodes_info"]
        completed = completed or was_completed
        completed_week = old.get("newly_completed_week")
        if old and completed and not was_completed:
            completed_week = week

        ptgen_json = old.get("ptgen_json")
        visible = completed and (show_id in samples or completed_week == week)
        if token and visible and ptgen_json is None and not ptgen_unavailable:
            try:
                ptgen_json = json.dumps(
                    source.fetch_ptgen(show_id, token), ensure_ascii=False
                )
            except source.ProviderError as exc:
                ptgen_unavailable = exc.status in (401, 403, 429)
                log.warning("PTGen metadata unavailable for show %s", show_id)
        revised.append(
            (
                show_id,
                item.get("title") or old["title"],
                source.poster_url(item) or old.get("poster_url"),
                source.rating_value(item) or old.get("rating"),
                label or old.get("episodes_info", ""),
                int(completed),
                completed_week,
                ptgen_json,
            )
        )

    if stop.is_set():
        return False
    database.execute("BEGIN IMMEDIATE")
    with database:
        database.executemany(
            """
            INSERT INTO home_tv_shows
                (douban_id, title, poster_url, rating, episodes_info, completed,
                 newly_completed_week, ptgen_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (douban_id) DO UPDATE SET
                title = excluded.title,
                poster_url = excluded.poster_url,
                rating = excluded.rating,
                episodes_info = excluded.episodes_info,
                completed = excluded.completed,
                newly_completed_week = excluded.newly_completed_week,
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
    return True


async def run_weekly(database_path: Path, token: str, stop: Event) -> None:
    while not stop.is_set():
        now = datetime.now(SHANGHAI)
        try:
            done = await asyncio.to_thread(refresh, database_path, token, now, stop)
        except (source.ProviderError, sqlite3.Error, OSError) as exc:
            log.warning(
                "TV charts refresh failed (%s); retrying in 15 minutes",
                type(exc).__name__,
            )
            done = False
        delay = 15 * 60
        if done:
            next_run = latest_sunday(now) + timedelta(days=7)
            delay = max(1, (next_run - datetime.now(SHANGHAI)).total_seconds())
        await asyncio.sleep(delay)


@router.get("/tv-shows")
def home_feed(database: Database) -> HomeFeed:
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
            WHERE completed = 1 AND (in_chart = 1 OR newly_completed_week = ?)
            ORDER BY in_chart DESC, rank, douban_id
            """,
            (week,),
        ).fetchall()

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
