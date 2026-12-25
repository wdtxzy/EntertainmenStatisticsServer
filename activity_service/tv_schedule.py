"""Independent TVMaze evidence for display. Never writes notification decisions."""

import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import TypeGuard
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import tv_sources as source
from .periods import SHANGHAI

SEASON = re.compile(
    r"第\s*([零〇一二两三四五六七八九十\d]+)\s*季|(?:\bseason|시즌)\s*(\d+)\b",
    re.IGNORECASE,
)
COUNTRIES = {
    "中国大陆": "CN",
    "中国": "CN",
    "中国香港": "HK",
    "中国台湾": "TW",
    "日本": "JP",
    "韩国": "KR",
    "美国": "US",
    "英国": "GB",
    "加拿大": "CA",
    "法国": "FR",
    "德国": "DE",
    "西班牙": "ES",
    "意大利": "IT",
    "澳大利亚": "AU",
}


def season_number(title: str) -> int | None:
    match = SEASON.search(unicodedata.normalize("NFKC", title))
    if not match:
        return None
    value = (match[1] or match[2]).translate(
        str.maketrans("零〇一二两三四五六七八九", "001223456789")
    )
    if "十" in value:
        tens, _, ones = value.partition("十")
        value = (tens or "1") + (ones or "0")
    return int(value) if value.isdecimal() and len(value) <= 3 else None


def _names(item: dict) -> list[str]:
    return list(
        dict.fromkeys(
            base
            for term in source._title_terms(item)
            if (base := SEASON.sub("", unicodedata.normalize("NFKC", term)).strip())
        )
    )


def _country(show: dict) -> dict:
    for field in ("network", "webChannel"):
        channel = show.get(field)
        if isinstance(channel, dict) and isinstance(channel.get("country"), dict):
            return channel["country"]
    return {}


def _region_matches(item: dict, show: dict) -> bool:
    regions = item.get("countries")
    country = _country(show)
    if isinstance(regions, str):
        regions = [name.strip() for name in re.split(r"[/,，、]", regions)]
    if not (country.get("code") or country.get("name")) or not isinstance(
        regions, list
    ):
        return True
    names = [v.get("name") if isinstance(v, dict) else v for v in regions]
    codes = {COUNTRIES.get(v, v) for v in names if isinstance(v, str) and v}
    return not codes or country.get("code") in codes or country.get("name") in codes


def _positive(value: object) -> TypeGuard[int]:
    return type(value) is int and 0 < value <= 2**63 - 1


def _target(item: dict, show: dict, cached: sqlite3.Row | None) -> dict | None:
    embedded = show.get("_embedded")
    if not isinstance(embedded, dict) or not isinstance(embedded.get("seasons"), list):
        return None
    seasons = [
        s
        for s in embedded["seasons"]
        if isinstance(s, dict) and _positive(s.get("id")) and _positive(s.get("number"))
    ]
    numbers = {n for term in source._title_terms(item) if (n := season_number(term))}
    if len(numbers) > 1:
        return None
    if cached:
        seasons = [
            s
            for s in seasons
            if s["id"] == cached["season_id"] and s["number"] == cached["season"]
        ]
    elif not _region_matches(item, show):
        return None
    if numbers:
        seasons = [s for s in seasons if s["number"] in numbers]
    year = str(item.get("year") or "")[:4]
    if year.isdecimal():
        seasons = [
            s
            for s in seasons
            if str(
                s.get("premiereDate")
                or (show.get("premiered") if s["number"] == 1 else "")
            )[:4]
            == year
        ]
    return seasons[0] if len(seasons) == 1 else None


@dataclass(frozen=True)
class Episode:
    episode_id: int
    number: int
    source_date: date | None
    utc: datetime | None
    beijing_date: date | None

    @property
    def precision(self) -> str:
        if self.utc:
            return "time"
        return "date" if self.source_date else "unknown"


@dataclass(frozen=True)
class Schedule:
    show_id: int
    season_id: int
    season: int
    status: str | None
    series_end: date | None
    last_season: bool
    episode_order: int | None
    season_end: date | None
    timezone: str | None
    episodes: list[Episode]


def _episode(raw: dict, zone: ZoneInfo | None) -> Episode:
    day = source._parse_airdate(raw.get("airdate"))
    stamp = raw.get("airstamp")
    # Some providers synthesize noon UTC even when airtime is blank.
    if isinstance(stamp, str) and re.fullmatch(
        r"(?:[01]\d|2[0-3]):[0-5]\d", str(raw.get("airtime"))
    ):
        try:
            parsed = datetime.fromisoformat(stamp)
        except ValueError:
            pass
        else:
            if parsed.tzinfo is not None:
                return Episode(
                    raw["id"],
                    raw["number"],
                    day,
                    parsed.astimezone(UTC),
                    parsed.astimezone(SHANGHAI).date(),
                )
    beijing = None
    if day and zone:
        # Keep a date only when the whole local day maps to one Beijing day.
        first = datetime.combine(day, time.min, zone).astimezone(SHANGHAI)
        last = datetime.combine(day, time.max, zone).astimezone(SHANGHAI)
        if first.date() == last.date():
            beijing = first.date()
    return Episode(raw["id"], raw["number"], day, None, beijing)


def _schedule(item: dict, show: dict, season: dict) -> Schedule | None:
    embedded = show["_embedded"]
    raw = embedded.get("episodes")
    if not isinstance(raw, list):
        return None
    zone_name = _country(show).get("timezone")
    try:
        zone = ZoneInfo(zone_name) if isinstance(zone_name, str) else None
    except (ZoneInfoNotFoundError, ValueError):
        zone = None
    episodes = []
    for e in raw:
        if not isinstance(e, dict):
            return None
        if e.get("season") != season["number"] or e.get("type", "regular") != "regular":
            continue
        if not _positive(e.get("id")) or not _positive(e.get("number")):
            return None
        episodes.append(_episode(e, zone))
    if not episodes or any(
        len(set(values)) != len(episodes)
        for values in ([e.episode_id for e in episodes], [e.number for e in episodes])
    ):
        return None
    count = season.get("episodeOrder")
    total = count if _positive(count) else item.get("episodes_count")
    return Schedule(
        show["id"],
        season["id"],
        season["number"],
        show.get("status") if isinstance(show.get("status"), str) else None,
        source._parse_airdate(show.get("ended")),
        not any(
            isinstance(s, dict)
            and _positive(s.get("number"))
            and s["number"] > season["number"]
            for s in embedded["seasons"]
        ),
        total if _positive(total) else None,
        source._parse_airdate(season.get("endDate")),
        zone.key if zone else None,
        episodes,
    )


def fetch_schedule(item: dict, cached: sqlite3.Row | None) -> Schedule | None:
    """Require a unique title/alias and target season. Never guess the latest season."""
    if cached:
        show = source.tvmaze_show(str(cached["show_id"]))
        if isinstance(show, dict) and show.get("id") == cached["show_id"]:
            target = _target(item, show, cached)
            if target:
                return _schedule(item, show, target)
        return None

    terms = _names(item)
    wanted = {source._normalized(t) for t in terms}
    visited: set[int] = set()
    for term in terms[:5]:
        results = source.search_tvmaze(term)
        if not isinstance(results, list):
            continue
        matches = []
        for rank, candidate in enumerate(results):
            entry = candidate.get("show") if isinstance(candidate, dict) else None
            if not isinstance(entry, dict):
                continue
            show_id = entry.get("id")
            if not _positive(show_id):
                continue
            # Check exact main-title hits and the top local-language alias hits.
            if show_id in visited or not _region_matches(item, entry):
                continue
            if source._normalized(str(entry.get("name"))) not in wanted and rank >= 3:
                continue
            visited.add(show_id)
            body = source.tvmaze_show(str(show_id))
            if not isinstance(body, dict) or body.get("id") != entry["id"]:
                continue
            season = _target(item, body, None)
            if not season:
                continue
            embedded = body.get("_embedded")
            aliases = embedded.get("akas") if isinstance(embedded, dict) else None
            names = [body.get("name"), entry.get("name")]
            if isinstance(aliases, list):
                names.extend(a.get("name") for a in aliases if isinstance(a, dict))
            if any(
                source._normalized(n) in wanted for n in names if isinstance(n, str)
            ):
                matches.append((body, season))
        if len(matches) > 1:
            return None
        if matches:
            return _schedule(item, *matches[0])
    return None


def save_schedule(
    db: sqlite3.Connection, show_id: str, schedule: Schedule, now: datetime
) -> None:
    """Publish within the chart transaction, only after a valid nonempty fetch."""
    db.execute(
        """
        INSERT INTO home_tv_seasons
            (douban_id, show_id, season_id, season, series_status, series_end,
             last_season, episode_order, season_end)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(douban_id) DO UPDATE SET
            show_id=excluded.show_id, season_id=excluded.season_id, season=excluded.season,
            series_status=excluded.series_status, series_end=excluded.series_end,
            last_season=excluded.last_season, episode_order=excluded.episode_order,
            season_end=excluded.season_end
        """,
        (
            show_id,
            schedule.show_id,
            schedule.season_id,
            schedule.season,
            schedule.status,
            schedule.series_end.isoformat() if schedule.series_end else None,
            schedule.last_season,
            schedule.episode_order,
            schedule.season_end.isoformat() if schedule.season_end else None,
        ),
    )
    db.executemany(
        """
        INSERT INTO home_tv_episodes
            (douban_id, episode_id, season, number, source_air_date, source_timezone,
             airs_at_utc, air_date, precision, source, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'tvmaze', ?)
        ON CONFLICT(douban_id, episode_id) DO UPDATE SET
            season=excluded.season, number=excluded.number,
            source_air_date=excluded.source_air_date, source_timezone=excluded.source_timezone,
            airs_at_utc=excluded.airs_at_utc, air_date=excluded.air_date,
            precision=excluded.precision, updated_at=excluded.updated_at
        """,
        [
            (
                show_id,
                e.episode_id,
                schedule.season,
                e.number,
                e.source_date.isoformat() if e.source_date else None,
                schedule.timezone,
                e.utc.isoformat() if e.utc else None,
                e.beijing_date.isoformat() if e.beijing_date else None,
                e.precision,
                now.isoformat(),
            )
            for e in schedule.episodes
        ],
    )
    db.execute(
        "DELETE FROM home_tv_episodes WHERE douban_id = ? AND episode_id NOT IN "
        "(SELECT value FROM json_each(?))",
        (show_id, json.dumps([e.episode_id for e in schedule.episodes])),
    )
