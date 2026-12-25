"""Read-only projections of a published schedule at one point in time."""

import sqlite3
import unicodedata
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from .periods import SHANGHAI
from .tv_schedule import season_number
from .tv_sources import AIRING

Precision = Literal["time", "date", "unknown"]
Status = Literal["upcoming", "airing", "hiatus", "season_ended", "ended", "unknown"]


def _day_has_passed(day: date, zone: str | None, now: datetime) -> bool | None:
    if zone:
        today = now.astimezone(ZoneInfo(zone)).date()
        return day < today if day != today else None
    # Only claim a day has passed (or is future) if true in every UTC offset.
    utc = now.astimezone(UTC)
    if day < (utc - timedelta(hours=12)).date():
        return True
    if day > (utc + timedelta(hours=14)).date():
        return False
    return None


class EpisodeInfo(BaseModel):
    season: int | None
    number: int
    airs_at: datetime | None = None
    air_date: date | None = None
    source_air_date: date | None = None
    source_timezone: str | None = None
    precision: Precision = "unknown"

    def has_aired(self, now: datetime) -> bool | None:
        if self.airs_at:
            return self.airs_at <= now
        if self.source_air_date:
            return _day_has_passed(self.source_air_date, self.source_timezone, now)
        return None


class AiringInfo(BaseModel):
    series_ended: bool | None = None
    completed_on: date | None = None
    airing_status: Status | None = "unknown"
    aired_episode_count: int | None = None
    latest_episode: EpisodeInfo | None = None
    next_episode: EpisodeInfo | None = None


class CalendarItem(BaseModel):
    douban_id: str
    title: str
    poster_url: str | None
    season: int
    number: int
    airs_at: datetime | None
    precision: Precision
    has_aired: bool | None
    is_season_finale: bool | None
    is_series_finale: bool | None
    source: str
    updated_at: datetime


class CalendarDay(BaseModel):
    date: date
    items: list[CalendarItem] = Field(default_factory=list)


class Calendar(BaseModel):
    timezone: str = "Asia/Shanghai"
    start: date = Field(alias="from")
    to: date
    refreshed_at: datetime | None
    days: list[CalendarDay]
    unscheduled_count: int


def read_episodes(
    db: sqlite3.Connection, ids: list[str]
) -> dict[str, list[sqlite3.Row]]:
    grouped: dict[str, list[sqlite3.Row]] = defaultdict(list)
    if ids:
        rows = db.execute(
            """
            SELECT e.*, s.episode_order, s.season_end, s.series_status, s.series_end, s.last_season
            FROM home_tv_episodes e JOIN home_tv_seasons s USING (douban_id)
            WHERE e.douban_id IN ("""
            + ",".join("?" for _ in ids)
            + ") ORDER BY e.douban_id, e.number",
            ids,
        )
        for row in rows:
            grouped[row["douban_id"]].append(row)
    return grouped


def _info(row: sqlite3.Row) -> EpisodeInfo:
    stamp = row["airs_at_utc"]
    return EpisodeInfo(
        season=row["season"],
        number=row["number"],
        airs_at=datetime.fromisoformat(stamp).astimezone(SHANGHAI) if stamp else None,
        air_date=row["air_date"],
        source_air_date=row["source_air_date"],
        source_timezone=row["source_timezone"],
        precision=row["precision"],
    )


def _final_number(show: sqlite3.Row, rows: list[sqlite3.Row]) -> int | None:
    if not rows or any(e["number"] != n for n, e in enumerate(rows, 1)):
        return None
    last = rows[-1]
    total = last["episode_order"]
    if (
        total is None
        and last["season_end"]
        and last["season_end"] == last["source_air_date"]
        and _series_finale(last, True)
    ):
        total = len(rows)
    if total != len(rows) or show["episodes_count"] not in (None, total):
        return None
    return total


def _series_finale(row: sqlite3.Row, finale: bool | None) -> bool | None:
    if finale is False or not row["last_season"]:
        return False
    if finale and row["series_status"] == "Ended" and row["series_end"]:
        return True if row["series_end"] == row["source_air_date"] else None
    return None


def airing(show: sqlite3.Row, rows: list[sqlite3.Row], now: datetime) -> AiringInfo:
    result = AiringInfo()
    episodes = [_info(row) for row in rows]
    aired = [e for e in episodes if e.has_aired(now) is True]
    if aired:
        result.latest_episode = aired[-1]
        if all(e.number == n for n, e in enumerate(aired, 1)):
            result.aired_episode_count = len(aired)

    progress = AIRING.fullmatch(
        "".join(unicodedata.normalize("NFKC", show["episodes_info"]).split())
    )
    latest = result.latest_episode.number if result.latest_episode else 0
    if (
        show["is_released"] != 0
        and progress
        and len(progress[1]) <= 5
        and int(progress[1]) > latest
    ):
        latest = int(progress[1])
        result.latest_episode = EpisodeInfo(
            season=rows[0]["season"] if rows else season_number(show["title"]),
            number=latest,
        )
        result.aired_episode_count = None

    result.next_episode = next((e for e in episodes if e.number > latest), None)
    finale = _final_number(show, rows)
    finished = bool(finale and len(aired) == finale and latest == finale)
    if finished:
        result.completed_on = aired[-1].air_date

    if rows:
        status = rows[0]["series_status"]
        if status == "Ended" and rows[0]["series_end"]:
            end = date.fromisoformat(rows[0]["series_end"])
            if (finished and _series_finale(rows[-1], True)) or (
                _day_has_passed(end, rows[0]["source_timezone"], now)
                and not result.next_episode
            ):
                result.series_ended = True
        elif status in {"Running", "On Hiatus", "In Development"}:
            result.series_ended = False
    else:
        status = None

    # The legacy TVMaze notification check may use the currently listed
    # episode count as a total. Never use that as independent finale evidence.
    confirmed = show["completed"] and show["completion_source"] != "tvmaze"
    if finished or (confirmed and not result.next_episode):
        result.airing_status = (
            "ended" if finished and _series_finale(rows[-1], True) else "season_ended"
        )
    elif status == "On Hiatus":
        result.airing_status = "hiatus"
    elif result.latest_episode:
        result.airing_status = "airing"
    elif show["is_released"] == 0 or (
        episodes and episodes[0].number == 1 and episodes[0].has_aired(now) is False
    ):
        result.airing_status = "upcoming"
        result.aired_episode_count = 0
    return result


def calendar(
    shows: dict[str, sqlite3.Row],
    grouped: dict[str, list[sqlite3.Row]],
    refreshed_at: datetime | None,
    now: datetime,
    start: date,
    end: date,
) -> Calendar:
    dates = [start + timedelta(days=i) for i in range((end - start).days)]
    days = {day: CalendarDay(date=day) for day in dates}
    unscheduled = 0
    for show_id, rows in grouped.items():
        show = shows[show_id]
        final = _final_number(show, rows)
        for row in rows:
            info = _info(row)
            if not info.air_date:
                if info.has_aired(now) is not True:
                    unscheduled += 1
                continue
            if info.air_date not in days:
                continue
            last = info.number == final if final else None
            days[info.air_date].items.append(
                CalendarItem(
                    douban_id=show_id,
                    title=show["title"],
                    poster_url=show["poster_url"],
                    season=row["season"],
                    number=info.number,
                    airs_at=info.airs_at,
                    precision=info.precision,
                    has_aired=info.has_aired(now),
                    is_season_finale=last,
                    is_series_finale=_series_finale(row, last),
                    source=row["source"],
                    updated_at=row["updated_at"],
                )
            )
    for day in days.values():
        day.items.sort(
            key=lambda item: (
                item.airs_at is None,
                item.airs_at,
                item.douban_id,
                item.season,
                item.number,
            )
        )
    return Calendar(
        **{"from": start},
        to=end,
        refreshed_at=refreshed_at,
        days=list(days.values()),
        unscheduled_count=unscheduled,
    )
