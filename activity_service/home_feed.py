"""Read the public TV snapshot. Only account subscriptions are personalized."""

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cached_property
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, JsonValue

from . import tv_airing
from .auth import OptionalIdentity, Session
from .compression import GZIP_MINIMUM_SIZE
from .db import Database
from .home_tv import CATEGORIES, Category, latest_sunday, shows_per_category
from .models import CalendarDate
from .observability import ObservedRoute
from .periods import SHANGHAI
from .tv_sources import douban_url

router = APIRouter(
    route_class=ObservedRoute,
    prefix="/v1/home",
    tags=["home"],
    responses={
        401: {"description": "Invalid or expired session credentials"},
        304: {"description": "Unchanged anonymous response"},
        429: {"description": "Anonymous home rate limit reached"},
    },
)


class HomeShow(tv_airing.AiringInfo):
    douban_id: str
    douban_url: str
    title: str
    poster_url: str | None
    rating: float | None
    episodes_info: str
    rank: int
    newly_completed: bool
    ptgen: JsonValue
    completed: bool
    episodes_count: int | None
    subscribed: bool


class SummaryShow(HomeShow):
    poster_small_url: str | None


class HomeChart[T: HomeShow](BaseModel):
    category: Category
    title: str
    items: list[T]


class HomeFeed(BaseModel):
    refreshed_at: datetime | None
    categories: list[HomeChart[HomeShow]]
    ptgen_missing_douban_ids: list[str] = Field(
        description="Unique Douban IDs of displayed shows whose PTGen metadata is null."
    )


class SummaryFeed(BaseModel):
    refreshed_at: datetime | None
    categories: list[HomeChart[SummaryShow]]


def _now() -> datetime:
    return datetime.now(SHANGHAI)


def _small_poster(url: str | None) -> str | None:
    if url and re.fullmatch(
        r"https://img[0-9]+\.doubanio\.com/view/photo/m_ratio_poster/public/p[0-9]+\.jpg",
        url,
    ):
        return url.replace("/m_ratio_poster/", "/s_ratio_poster/")
    return None


def _preview(value: JsonValue) -> JsonValue:
    # Both mobile decoders use year for matching and up to eight names for
    # fallback text. Never pass through arbitrary nested provider data.
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, str) and value.lstrip().startswith("{"):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict):
        return None
    preview: dict[str, JsonValue] = {}
    year = str(value.get("year", "")).strip()
    if re.fullmatch(r"[0-9]{4}", year):
        preview["year"] = int(year)
    for key in ("cast", "casts", "actors"):
        people = value.get(key)
        if isinstance(people, str):
            people = [people]
        if isinstance(people, list):
            names: list[JsonValue] = []
            for person in people[:8]:
                name = person.get("name") if isinstance(person, dict) else person
                if isinstance(name, str) and name.strip():
                    names.append(name.strip()[:80])
            if names:
                preview["cast"] = names
                break
    return preview or None


def _summary(show: HomeShow) -> SummaryShow:
    return SummaryShow(
        **show.model_dump(exclude={"ptgen"}),
        ptgen=_preview(show.ptgen),
        poster_small_url=_small_poster(show.poster_url),
    )


@dataclass
class Snapshot:
    refreshed_at: datetime | None
    rows: list[sqlite3.Row]
    shows: dict[str, sqlite3.Row]
    episodes: dict[str, list[sqlite3.Row]]
    now: datetime
    per_category: int
    # Only public successful views are cached: two feeds, visible IDs and
    # the bounded set of seven-day calendar intervals. No user input on misses.
    public: dict[str, tuple[bytes, str]] = field(default_factory=dict)

    @cached_property
    def expires(self) -> datetime:
        # Date-only schedules change at local midnight. Recheck every minute
        # and also at exact episode instants (including non-zero seconds).
        deadline = self.now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        for group in self.episodes.values():
            for row in group:
                if row["airs_at_utc"]:
                    stamp = datetime.fromisoformat(row["airs_at_utc"])
                    if self.now < stamp < deadline:
                        deadline = stamp
        return deadline

    @cached_property
    def feed(self) -> HomeFeed:
        return _build_feed(self)

    @cached_property
    def summary(self) -> SummaryFeed:
        return SummaryFeed(
            refreshed_at=self.refreshed_at,
            categories=[
                HomeChart[SummaryShow](
                    category=c.category,
                    title=c.title,
                    items=[_summary(i) for i in c.items],
                )
                for c in self.feed.categories
            ],
        )

    def respond(
        self,
        request: Request,
        key: str,
        payload: BaseModel | Callable[[], BaseModel],
        anonymous: bool,
    ) -> Response:
        cached = self.public.get(key)
        if cached is None:
            if callable(payload):
                payload = payload()
            data = payload.model_dump_json(by_alias=True).encode()
            # Weak validators compare the uncompressed representation across
            # content codings. The cap also invalidates an unchanged calendar.
            digest = hashlib.sha256(f"{self.per_category}:".encode())
            digest.update(data)
            cached = self.public[key] = data, '"' + digest.hexdigest() + '"'
        data, tag = cached
        if not anonymous:
            return _private(data)
        headers = {
            "Cache-Control": "public, max-age=300",
            "Vary": "Cookie, Authorization",
            "ETag": "W/" + tag,
        }
        if any(
            value.strip().removeprefix("W/") in (tag, "*")
            for value in request.headers.get("if-none-match", "").split(",")
        ):
            # GZipMiddleware adds Vary on eligible 200s but sees no body here.
            if len(data) >= GZIP_MINIMUM_SIZE:
                headers["Vary"] += ", Accept-Encoding"
            return Response(status_code=304, headers=headers)
        return Response(data, media_type="application/json", headers=headers)


def _private(data: bytes) -> Response:
    return Response(
        data, media_type="application/json", headers={"Cache-Control": "no-store"}
    )


def _snapshot(
    request: Request, database: sqlite3.Connection, now: datetime
) -> Snapshot:
    per_category = shows_per_category()
    state = database.execute("SELECT refreshed_at FROM home_tv_refresh").fetchone()
    week = latest_sunday(now).date().isoformat()
    rows = database.execute(
        """
        SELECT category, rank, home_tv_shows.*,
               newly_completed_week = :week AS newly_completed
        FROM home_tv_charts JOIN home_tv_shows USING (douban_id)
        WHERE in_chart = 1 AND rank BETWEEN 1 AND :per_category
        ORDER BY category, rank, douban_id
        """,
        {"week": week, "per_category": per_category},
    ).fetchall()
    shows = {row["douban_id"]: row for row in rows}
    episodes = tv_airing.read_episodes(database, list(shows))
    refreshed = datetime.fromisoformat(state["refreshed_at"]) if state else None
    # Refresh time alone misses PTGen backfills, completion scans and schedule
    # edits. Compare the actual public SQLite rows inside the same read snapshot.
    previous: Snapshot | None = getattr(request.app.state, "home_snapshot", None)
    if (
        previous is not None
        and previous.per_category == per_category
        and previous.refreshed_at == refreshed
        and previous.now <= now < previous.expires
        and previous.rows == rows
        and previous.episodes == episodes
    ):
        return previous
    current = Snapshot(refreshed, rows, shows, episodes, now, per_category)
    request.app.state.home_snapshot = current
    return current


def _build_feed(snapshot: Snapshot) -> HomeFeed:
    by_category = {
        key: HomeChart[HomeShow](category=key, title=title, items=[])
        for key, (title, _) in CATEGORIES.items()
    }
    info = {
        key: tv_airing.airing(row, snapshot.episodes.get(key, []), snapshot.now)
        for key, row in snapshot.shows.items()
    }
    for row in snapshot.rows:
        show_id = row["douban_id"]
        by_category[row["category"]].items.append(
            HomeShow(
                **info[show_id].model_dump(),
                douban_id=show_id,
                douban_url=douban_url(show_id),
                title=row["title"],
                poster_url=row["poster_url"],
                rating=row["rating"],
                episodes_info=row["episodes_info"],
                rank=row["rank"],
                newly_completed=bool(row["newly_completed"]),
                ptgen=json.loads(row["ptgen_json"])
                if row["ptgen_json"] is not None
                else None,
                completed=bool(row["completed"]),
                episodes_count=row["episodes_count"],
                subscribed=False,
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
        refreshed_at=snapshot.refreshed_at,
        categories=categories,
        ptgen_missing_douban_ids=list(missing_ids),
    )


def _shows(
    request: Request,
    database: Database,
    session: OptionalIdentity,
    *,
    summary: bool = False,
    douban_id: str | None = None,
) -> Response:
    if session is None:
        request.app.state.auth_rate_limiter.check(request, "anonymous_home", limit=30)
    database.execute("BEGIN")
    with database:
        snapshot = _snapshot(request, database, _now())
        pending: set[str] = set()
        if isinstance(session, Session):
            pending = {
                row["douban_id"]
                for row in database.execute(
                    "SELECT douban_id FROM tv_completion_subscriptions "
                    "WHERE account_id = ? AND status = 'pending'",
                    (session.user_id,),
                )
            }

    def personalize[T: HomeShow](show: T) -> T:
        if not show.completed and show.douban_id in pending:
            return show.model_copy(update={"subscribed": True})
        return show

    if douban_id is not None:
        for category in snapshot.feed.categories:
            for show in category.items:
                if show.douban_id == douban_id:
                    item = personalize(show)
                    if item.subscribed:
                        return _private(item.model_dump_json().encode())
                    return snapshot.respond(
                        request, f"show:{douban_id}", show, session is None
                    )
        raise HTTPException(404, "Show not in the current charts")

    feed = snapshot.summary if summary else snapshot.feed
    if pending.intersection(snapshot.shows):
        # Copy only the personalized projection. Cached public objects never
        # contain account data, including when the first reader is signed in.
        groups = [
            group.model_copy(update={"items": [personalize(i) for i in group.items]})
            for group in feed.categories
        ]
        return _private(
            feed.model_copy(update={"categories": groups}).model_dump_json().encode()
        )
    return snapshot.respond(
        request, "summary" if summary else "full", feed, session is None
    )


@router.get("/tv-shows", openapi_extra={"security": [{}]}, response_model=HomeFeed)
def home_feed(
    request: Request, database: Database, session: OptionalIdentity
) -> Response:
    return _shows(request, database, session)


@router.get(
    "/tv-shows/summary", openapi_extra={"security": [{}]}, response_model=SummaryFeed
)
def home_summary(
    request: Request, database: Database, session: OptionalIdentity
) -> Response:
    return _shows(request, database, session, summary=True)


@router.get(
    "/tv-shows/{douban_id}",
    openapi_extra={"security": [{}]},
    response_model=HomeShow,
    responses={404: {"description": "Show not in the current charts"}},
)
def home_detail(
    douban_id: str, request: Request, database: Database, session: OptionalIdentity
) -> Response:
    return _shows(request, database, session, douban_id=douban_id)


@router.get(
    "/tv-calendar", openapi_extra={"security": [{}]}, response_model=tv_airing.Calendar
)
def tv_calendar(
    request: Request,
    database: Database,
    session: OptionalIdentity,
    start: Annotated[CalendarDate | None, Query(alias="from")] = None,
    end: Annotated[CalendarDate | None, Query(alias="to")] = None,
) -> Response:
    if session is None:
        request.app.state.auth_rate_limiter.check(request, "anonymous_home", limit=30)
    now = _now()
    today = now.date()
    limit = today + timedelta(days=7)
    start = start or today
    end = end or limit
    if not today <= start < end <= limit:
        raise HTTPException(
            422, "Use a nonempty interval within the next seven Shanghai dates"
        )
    database.execute("BEGIN")
    with database:
        snapshot = _snapshot(request, database, now)
    return snapshot.respond(
        request,
        f"calendar:{start}:{end}",
        lambda: tv_airing.calendar(
            snapshot.shows, snapshot.episodes, snapshot.refreshed_at, now, start, end
        ),
        session is None,
    )
