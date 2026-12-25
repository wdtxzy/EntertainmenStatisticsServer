"""Read the public TV snapshot. Only account subscriptions are personalized."""

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, JsonValue

from . import tv_airing
from .auth import OptionalIdentity, Session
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


def _now() -> datetime:
    return datetime.now(SHANGHAI)


def _respond(
    request: Request, payload: BaseModel, anonymous: bool, per_category: int
) -> Response:
    data = payload.model_dump_json(by_alias=True).encode()
    if not anonymous:
        return Response(
            data, media_type="application/json", headers={"Cache-Control": "no-store"}
        )
    # A smaller chart may leave the calendar body unchanged (no scheduled
    # episodes for the removed shows). Invalidate both endpoints together.
    digest = hashlib.sha256(f"{per_category}:".encode())
    digest.update(data)
    tag = '"' + digest.hexdigest() + '"'
    headers = {
        "Cache-Control": "public, max-age=300",
        "Vary": "Cookie, Authorization",
        "ETag": tag,
    }
    if any(
        value.strip().removeprefix("W/") in (tag, "*")
        for value in request.headers.get("if-none-match", "").split(",")
    ):
        return Response(status_code=304, headers=headers)
    return Response(data, media_type="application/json", headers=headers)


def _snapshot(
    database: sqlite3.Connection, now: datetime, per_category: int
) -> tuple[
    datetime | None,
    list[sqlite3.Row],
    dict[str, sqlite3.Row],
    dict[str, list[sqlite3.Row]],
]:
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
    return refreshed, rows, shows, episodes


@router.get("/tv-shows", openapi_extra={"security": [{}]}, response_model=HomeFeed)
def home_feed(
    request: Request, database: Database, session: OptionalIdentity
) -> Response:
    if session is None:
        request.app.state.auth_rate_limiter.check(request, "anonymous_home", limit=30)
    now = _now()
    per_category = shows_per_category()
    database.execute("BEGIN")
    with database:
        refreshed_at, rows, shows, episodes = _snapshot(database, now, per_category)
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
    info = {
        key: tv_airing.airing(row, episodes.get(key, []), now)
        for key, row in shows.items()
    }
    for row in rows:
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
    feed = HomeFeed(
        refreshed_at=refreshed_at,
        categories=categories,
        ptgen_missing_douban_ids=list(missing_ids),
    )
    return _respond(request, feed, session is None, per_category)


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
    per_category = shows_per_category()
    database.execute("BEGIN")
    with database:
        refreshed_at, _, shows, episodes = _snapshot(database, now, per_category)
    calendar = tv_airing.calendar(shows, episodes, refreshed_at, now, start, end)
    return _respond(request, calendar, session is None, per_category)
