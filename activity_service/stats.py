"""Daily source selection shared by the dashboard, personal statistics and rankings."""

import sqlite3
from datetime import date, timedelta
from enum import StrEnum

from .config import music_cutoff
from .db import query_statistics
from .models import Activity
from .periods import MICROSECOND, Window
from .prd_users import emby_prd_user_id


class Category(StrEnum):
    MOVIE = "movie"
    READING = "reading"
    FITNESS = "fitness"
    MUSIC = "music"

    @classmethod
    def from_dashboard(cls, activity: Activity) -> "Category":
        return cls.FITNESS if activity == Activity.EXERCISE else cls(activity.value)

    def dashboard_activity(self) -> Activity:
        return Activity.EXERCISE if self == Category.FITNESS else Activity(self.value)


def _period_bounds(window: Window) -> dict[str, str]:
    return {
        **window.query_parameters(),
        "music_cutoff": music_cutoff(),
        "last_full_day": (window.end.date() - timedelta(days=1)).isoformat(),
        "start": window.start.date().isoformat() if window.start else "",
        "end": (window.end - MICROSECOND).date().isoformat(),
    }


def _daily_cte(
    *, dashboard: bool, scoped: bool, category: Category | None = None
) -> str:
    # A scoped query retains the final exact PRD id check. The numeric account
    # filter also lets SQLite seek the (account, day) indexes for Emby sources.
    def account_filter(column: str) -> str:
        return f"AND {column} = substr(:user_id, 6)" if scoped else ""

    prd_filter = "AND user_id = :user_id" if scoped else ""
    activity_filter = "AND activity = :activity" if category else ""
    sources = []

    if dashboard or category in (None, Category.MUSIC):
        sources.append(f"""
            SELECT 'emby:' || account_id, day, 'music', duration_seconds, 1
            FROM musicops_listening_days
            WHERE day BETWEEN :start AND :end {account_filter("account_id")}
        """)
        # Overview uses every manual category. In PRD only Emby music falls
        # back to installation maxima. Even an event outside the time slice
        # suppresses that day's music fallback on both surfaces.
        exercise = Activity.EXERCISE
        fitness = Category.from_dashboard(exercise)
        profile_filter = (
            ""
            if dashboard
            else """
            AND activity = 'music' AND EXISTS (
                SELECT 1 FROM emby_profiles WHERE account_id = report.user_id
            )"""
        )
        sources.append(f"""
            SELECT 'emby:' || report.user_id, day,
                   CASE activity WHEN '{exercise}' THEN '{fitness}' ELSE activity END,
                   duration_seconds, 0
            FROM daily_reports AS report
            WHERE day BETWEEN :first_full_day AND :end {account_filter("report.user_id")}
              {profile_filter}
              AND (:music_cutoff = '' OR activity <> 'music' OR report.day < :music_cutoff)
              AND NOT (activity = 'music' AND (
                  EXISTS (SELECT 1 FROM user_daily_duration AS daily
                          WHERE daily.user_id = 'emby:' || report.user_id
                            AND daily.activity = 'music' AND daily.stat_date = report.day)
                  OR ('emby:' || report.user_id, report.day) IN (
                      SELECT user_id, stat_date FROM report_event
                      WHERE activity = 'music' AND stat_date BETWEEN :first_full_day AND :end
                        {prd_filter}
                  )
              ))
        """)

    # PRD reads the daily rollup for whole days and raw events at the two
    # time-of-day boundaries. The dashboard requests only whole calendar days.
    if dashboard:
        activity_filter = "AND activity = 'music'"
    sources.append(f"""
        SELECT user_id, stat_date, activity, duration_seconds, 0
        FROM user_daily_duration WHERE stat_date BETWEEN :first_full_day AND :last_full_day
          {prd_filter} {activity_filter}
          AND (:music_cutoff = '' OR activity <> 'music' OR stat_date < :music_cutoff)
    """)
    if not dashboard:
        sources.append(f"""
            SELECT user_id, stat_date, activity, sum(duration_seconds), 0
            FROM report_event
            WHERE ((received_at >= :leading_start AND received_at < :leading_end)
                OR (received_at >= :trailing_start AND received_at < :trailing_end))
              {prd_filter} {activity_filter}
              AND (:music_cutoff = '' OR activity <> 'music' OR stat_date < :music_cutoff)
            GROUP BY user_id, stat_date, activity
        """)

    if category in (None, Category.MOVIE):
        sources.append(f"""
            SELECT 'emby:' || account_id, day, 'movie', duration_seconds, 1
            FROM emby_movie_days
            WHERE day BETWEEN :start AND :end {account_filter("account_id")}
        """)
    if category in (None, Category.READING):
        if dashboard:
            table, owner, day = "weread_reading_days", "'emby:' || account_id", "day"
            scope = account_filter("account_id")
        else:
            table, owner, day = "prd_weread_reading_days", "user_id", "stat_date"
            scope = prd_filter
        sources.append(f"""
            SELECT {owner}, {day}, 'reading', duration_seconds, 1
            FROM {table} WHERE {day} BETWEEN :start AND :end {scope}
        """)
    if category in (None, Category.FITNESS):
        # On the dashboard workouts compete with installation totals by max.
        # For PRD they replace the manual fitness report.
        sources.append(f"""
            SELECT 'emby:' || user_id, day, 'fitness', sum(duration_seconds), {0 if dashboard else 1}
            FROM workout_reports WHERE day BETWEEN :start AND :end {account_filter("user_id")}
            GROUP BY day, user_id
        """)

    # On a rolling window's opening partial day a preferred day still excludes
    # manual events, but cannot contribute a whole day's synced duration.
    union = "\nUNION ALL\n".join(sources)
    return f"""
        WITH candidates(user_id, day, activity, seconds, preferred) AS ({union}),
        durations AS (
            SELECT user_id, day, activity,
                   min(86400, coalesce(
                       max(CASE WHEN day >= :first_full_day THEN seconds ELSE 0 END)
                           FILTER (WHERE preferred),
                       max(seconds)
                   )) AS duration_seconds
            FROM candidates
            {"WHERE user_id = :user_id" if scoped else ""}
            GROUP BY user_id, day, activity
        )
    """


def daily_durations(
    database: sqlite3.Connection, identity: int | str, start: date, end: date
) -> list[sqlite3.Row]:
    """Read inclusive calendar days for an integer account id or a PRD user id."""
    dashboard = isinstance(identity, int)
    user_id = emby_prd_user_id(identity) if isinstance(identity, int) else identity
    return query_statistics(
        database,
        _daily_cte(dashboard=dashboard, scoped=True) + "SELECT * FROM durations",
        {
            "user_id": user_id,
            "music_cutoff": music_cutoff(),
            "start": start.isoformat(),
            "first_full_day": start.isoformat(),
            "last_full_day": end.isoformat(),
            "end": end.isoformat(),
            "leading_start": "",
            "leading_end": "",
            "trailing_start": "",
            "trailing_end": "",
        },
    )


def personal_totals(
    database: sqlite3.Connection, user_id: str, window: Window
) -> dict[Category, int]:
    rows = query_statistics(
        database,
        _daily_cte(dashboard=False, scoped=True)
        + """
            SELECT activity, sum(duration_seconds) AS seconds FROM durations GROUP BY activity
        """,
        {**_period_bounds(window), "user_id": user_id},
    )
    totals = dict.fromkeys(Category, 0)
    for row in rows:
        totals[Category(row["activity"])] = row["seconds"]
    return totals


def leaderboard_totals(
    database: sqlite3.Connection, window: Window, category: Category | None
) -> list[sqlite3.Row]:
    # Only the four public categories contribute to the total leaderboard.
    activities = ", ".join(f"'{item.value}'" for item in Category)
    return query_statistics(
        database,
        _daily_cte(dashboard=False, scoped=False, category=category)
        + f"""
            SELECT durations.user_id, prd_users.display_name, sum(duration_seconds) AS seconds
            FROM durations JOIN prd_users USING (user_id)
            WHERE activity IN ({activities})
            GROUP BY durations.user_id
            HAVING sum(duration_seconds) > 0 ORDER BY seconds DESC, durations.user_id ASC
        """,
        {**_period_bounds(window), "activity": category.value if category else "total"},
    )
