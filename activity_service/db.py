import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from time import monotonic
from typing import Annotated

from fastapi import Depends, Request

from . import community_schema

SCHEMA = """
BEGIN;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    timezone TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS emby_profiles (
    external_user_id TEXT PRIMARY KEY NOT NULL,
    account_id INTEGER NOT NULL UNIQUE REFERENCES users(id),
    user_name TEXT NOT NULL,
    display_name TEXT NOT NULL,
    avatar_url TEXT
);

-- Historical databases may already have multiple owners of one credential.
-- Retain the ambiguity until an operator completes a verified merge.
CREATE TABLE IF NOT EXISTS emby_fingerprints (
    fingerprint BLOB NOT NULL CHECK(length(fingerprint) = 32),
    account_id INTEGER NOT NULL REFERENCES emby_profiles(account_id),
    PRIMARY KEY (fingerprint, account_id)
);
CREATE INDEX IF NOT EXISTS fingerprints_owner ON emby_fingerprints(account_id);

CREATE TABLE IF NOT EXISTS emby_aliases (
    external_id_digest BLOB PRIMARY KEY NOT NULL CHECK(length(external_id_digest) = 32),
    account_id INTEGER NOT NULL REFERENCES emby_profiles(account_id),
    source TEXT NOT NULL,
    verified_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    note TEXT NOT NULL,
    external_user_id TEXT
);

CREATE TABLE IF NOT EXISTS emby_identity_audit (
    account_id INTEGER NOT NULL REFERENCES emby_profiles(account_id),
    occurred_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    original_prefix TEXT NOT NULL CHECK(length(original_prefix) <= 4),
    observed_prefix TEXT NOT NULL CHECK(length(observed_prefix) <= 4),
    source TEXT NOT NULL
);

-- Retain the local numeric ID so SQLite cannot recycle it.
CREATE TABLE IF NOT EXISTS merged_accounts (
    retired_id INTEGER PRIMARY KEY REFERENCES users(id),
    target_id INTEGER NOT NULL REFERENCES users(id),
    merged_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK(retired_id <> target_id)
);

CREATE TABLE IF NOT EXISTS emby_sync_accounts (
    account_id INTEGER PRIMARY KEY REFERENCES emby_profiles(account_id),
    encrypted_key BLOB NOT NULL,
    first_day TEXT NOT NULL,
    next_day TEXT NOT NULL,
    needs_login INTEGER NOT NULL DEFAULT 0 CHECK (needs_login IN (0, 1))
);

CREATE TABLE IF NOT EXISTS emby_movie_days (
    account_id INTEGER NOT NULL REFERENCES emby_profiles(account_id),
    day TEXT NOT NULL,
    duration_seconds INTEGER NOT NULL CHECK (duration_seconds BETWEEN 0 AND 86400),
    PRIMARY KEY (account_id, day)
);

CREATE TABLE IF NOT EXISTS emby_movie_pending_days (
    account_id INTEGER NOT NULL REFERENCES emby_sync_accounts(account_id),
    day TEXT NOT NULL,
    PRIMARY KEY (account_id, day)
);

CREATE TABLE IF NOT EXISTS sessions (
    user_id INTEGER NOT NULL REFERENCES users(id),
    installation_id TEXT NOT NULL,
    token_hash BLOB NOT NULL UNIQUE,
    last_used_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, installation_id)
);

CREATE TABLE IF NOT EXISTS daily_reports (
    user_id INTEGER NOT NULL REFERENCES users(id),
    day TEXT NOT NULL,
    activity TEXT NOT NULL,
    installation_id TEXT NOT NULL,
    duration_seconds INTEGER NOT NULL CHECK (duration_seconds >= 0),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    PRIMARY KEY (user_id, day, activity, installation_id)
);

CREATE TABLE IF NOT EXISTS weread_reading_days (
    account_id INTEGER NOT NULL REFERENCES users(id),
    day TEXT NOT NULL,
    duration_seconds INTEGER NOT NULL CHECK (duration_seconds BETWEEN 0 AND 86400),
    source_account_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_id, day)
);

CREATE TABLE IF NOT EXISTS weread_books (
    account_id INTEGER NOT NULL REFERENCES users(id),
    item_type TEXT NOT NULL CHECK (item_type IN ('ebook', 'album')),
    book_id TEXT NOT NULL,
    title TEXT NOT NULL,
    author TEXT,
    cover_url TEXT,
    progress INTEGER CHECK (progress IS NULL OR (progress BETWEEN 0 AND 100)),
    finish_reading INTEGER NOT NULL DEFAULT 0 CHECK (finish_reading IN (0, 1)),
    reading_seconds INTEGER NOT NULL DEFAULT 0 CHECK (reading_seconds >= 0),
    last_read_at TEXT,
    reader_link TEXT,
    source_account_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (account_id, item_type, book_id)
);

CREATE TABLE IF NOT EXISTS workout_reports (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    idempotency_key TEXT,
    day TEXT NOT NULL,
    duration_seconds INTEGER NOT NULL CHECK (duration_seconds > 0),
    activity_type INTEGER NOT NULL,
    calories_kcal REAL NOT NULL CHECK (calories_kcal >= 0),
    UNIQUE (user_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS workout_reports_user_day ON workout_reports(user_id, day);
CREATE INDEX IF NOT EXISTS workout_reports_day_user ON workout_reports(day, user_id);
CREATE INDEX IF NOT EXISTS emby_movie_days_day_account ON emby_movie_days(day, account_id);
CREATE INDEX IF NOT EXISTS daily_reports_music_day_user
    ON daily_reports(day, user_id) WHERE activity = 'music';

CREATE TABLE IF NOT EXISTS musicops_bindings (
    account_id INTEGER PRIMARY KEY REFERENCES users(id),
    upstream_user_id TEXT UNIQUE,
    display_name TEXT,
    encrypted_token BLOB,
    status TEXT NOT NULL CHECK (status IN ('active','reauth_required','disabled')),
    binding_version INTEGER NOT NULL DEFAULT 1,
    backfill_from TEXT,
    backfill_to TEXT,
    backfill_done_through TEXT,
    last_success_at INTEGER,
    next_attempt_at INTEGER,
    last_error_code TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_requested_at INTEGER,
    last_scheduled_slot INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS musicops_bindings_due ON musicops_bindings(next_attempt_at)
    WHERE status = 'active';

CREATE TABLE IF NOT EXISTS musicops_listening_days (
    account_id INTEGER NOT NULL REFERENCES users(id),
    day TEXT NOT NULL,
    duration_seconds INTEGER NOT NULL CHECK (duration_seconds BETWEEN 0 AND 86400),
    play_count INTEGER NOT NULL CHECK (play_count >= 0),
    finalized INTEGER NOT NULL CHECK (finalized IN (0, 1)),
    upstream_updated_at TEXT NOT NULL,
    fetched_at INTEGER NOT NULL,
    PRIMARY KEY(account_id, day)
);
CREATE INDEX IF NOT EXISTS musicops_days_day_account ON musicops_listening_days(day, account_id);

CREATE TABLE IF NOT EXISTS musicops_top_tracks (
    account_id INTEGER NOT NULL REFERENCES users(id),
    day TEXT NOT NULL,
    rank INTEGER NOT NULL CHECK (rank BETWEEN 0 AND 10),
    track_key TEXT,
    title TEXT,
    artist TEXT,
    album TEXT,
    play_count INTEGER NOT NULL DEFAULT 0 CHECK (play_count >= 0),
    played_seconds INTEGER NOT NULL DEFAULT 0 CHECK (played_seconds BETWEEN 0 AND 86400),
    last_played_at TEXT,
    computed_at INTEGER NOT NULL,
    truncated INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0, 1)),
    PRIMARY KEY(account_id, day, rank)
);

-- Only published days and charts are read by statistics and public routes.
CREATE TABLE IF NOT EXISTS musicops_sync_state (
    account_id INTEGER PRIMARY KEY REFERENCES users(id),
    binding_version INTEGER NOT NULL,
    generation BLOB NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    phase TEXT NOT NULL DEFAULT 'replay',
    rebuilding INTEGER NOT NULL DEFAULT 1,
    cursor TEXT,
    page_cursor TEXT,
    calibrated TEXT,
    audited TEXT,
    target TEXT,
    oldest_dirty_at INTEGER
);
CREATE TABLE IF NOT EXISTS musicops_plays (
    account_id INTEGER NOT NULL REFERENCES users(id),
    generation BLOB NOT NULL,
    play_key BLOB NOT NULL,
    day TEXT NOT NULL,
    detail TEXT,
    PRIMARY KEY(account_id,generation,play_key)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS musicops_plays_day ON musicops_plays(account_id,generation,day);
CREATE INDEX IF NOT EXISTS musicops_plays_expiry ON musicops_plays(day) WHERE detail IS NOT NULL;
CREATE TABLE IF NOT EXISTS musicops_dirty_days (
    account_id INTEGER NOT NULL REFERENCES users(id),
    day TEXT NOT NULL,
    snapshot TEXT,
    PRIMARY KEY(account_id,day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS musicops_seen_pages (
    account_id INTEGER NOT NULL REFERENCES users(id),
    cursor_digest BLOB NOT NULL,
    PRIMARY KEY(account_id,cursor_digest)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS musicops_quota (
    bucket BLOB NOT NULL,
    expires INTEGER NOT NULL,
    kind TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS musicops_quota_bucket ON musicops_quota(bucket,expires);
CREATE INDEX IF NOT EXISTS musicops_quota_expiry ON musicops_quota(expires);

CREATE TABLE IF NOT EXISTS prd_users (
    user_id TEXT PRIMARY KEY NOT NULL,
    token_hash BLOB NOT NULL UNIQUE,
    display_name TEXT
);

CREATE TABLE IF NOT EXISTS prd_sessions (
    token_hash BLOB PRIMARY KEY NOT NULL,
    user_id TEXT NOT NULL REFERENCES prd_users(user_id),
    last_used_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(last_used_at);
CREATE INDEX IF NOT EXISTS prd_sessions_expiry ON prd_sessions(last_used_at);

CREATE TABLE IF NOT EXISTS user_daily_duration (
    user_id TEXT NOT NULL REFERENCES prd_users(user_id),
    activity TEXT NOT NULL,
    stat_date TEXT NOT NULL,
    duration_seconds INTEGER NOT NULL CHECK (duration_seconds > 0),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, activity, stat_date)
);

CREATE TABLE IF NOT EXISTS prd_weread_reading_days (
    user_id TEXT NOT NULL REFERENCES prd_users(user_id),
    stat_date TEXT NOT NULL,
    duration_seconds INTEGER NOT NULL CHECK (duration_seconds BETWEEN 0 AND 86400),
    source_account_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, stat_date)
);

CREATE INDEX IF NOT EXISTS prd_weread_reading_days_date
    ON prd_weread_reading_days(stat_date);

CREATE INDEX IF NOT EXISTS daily_duration_activity_date
    ON user_daily_duration(activity, stat_date);
CREATE INDEX IF NOT EXISTS daily_duration_date ON user_daily_duration(stat_date);

CREATE TABLE IF NOT EXISTS report_event (
    user_id TEXT NOT NULL REFERENCES prd_users(user_id),
    session_id TEXT NOT NULL,
    activity TEXT NOT NULL,
    stat_date TEXT NOT NULL,
    duration_seconds INTEGER NOT NULL CHECK (duration_seconds BETWEEN 1 AND 86400),
    received_at TEXT NOT NULL,
    client_timestamp TEXT NOT NULL,
    PRIMARY KEY (user_id, session_id)
);

CREATE INDEX IF NOT EXISTS report_event_received_at ON report_event(received_at);
CREATE INDEX IF NOT EXISTS report_event_music_date_user
    ON report_event(stat_date, user_id) WHERE activity = 'music';

CREATE TABLE IF NOT EXISTS home_tv_shows (
    douban_id TEXT PRIMARY KEY NOT NULL,
    title TEXT NOT NULL,
    poster_url TEXT,
    rating REAL,
    episodes_info TEXT NOT NULL,
    completed INTEGER NOT NULL CHECK (completed IN (0, 1)),
    newly_completed_week TEXT,
    ptgen_json TEXT
);

CREATE TABLE IF NOT EXISTS telegram_notify_configs (
    account_id INTEGER PRIMARY KEY REFERENCES users(id),
    encrypted_bot_token BLOB NOT NULL,
    bot_id_prefix TEXT NOT NULL,
    masked_token TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    verified_at TEXT,
    last_push_at TEXT,
    last_error TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tv_completion_subscriptions (
    account_id INTEGER NOT NULL REFERENCES users(id),
    douban_id TEXT NOT NULL,
    title TEXT NOT NULL,
    poster_url TEXT,
    status TEXT NOT NULL CHECK (status IN ('pending', 'notified', 'canceled')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    notified_at TEXT,
    last_error TEXT,
    notification_claimed_at TEXT,
    PRIMARY KEY (account_id, douban_id)
);

CREATE INDEX IF NOT EXISTS tv_completion_subscriptions_pending
    ON tv_completion_subscriptions(status, douban_id);

CREATE TABLE IF NOT EXISTS home_tv_charts (
    category TEXT NOT NULL,
    douban_id TEXT NOT NULL REFERENCES home_tv_shows(douban_id),
    rank INTEGER NOT NULL,
    in_chart INTEGER NOT NULL CHECK (in_chart IN (0, 1)),
    PRIMARY KEY (category, douban_id)
);

CREATE TABLE IF NOT EXISTS home_tv_refresh (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    week TEXT NOT NULL,
    refresh_day TEXT,
    refreshed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS home_tv_attempts (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    refresh_day TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    retry_at REAL NOT NULL,
    charts_json TEXT NOT NULL DEFAULT '{}'
);

-- Display evidence is deliberately separate from completion/notification state.
CREATE TABLE IF NOT EXISTS home_tv_seasons (
    douban_id TEXT PRIMARY KEY REFERENCES home_tv_shows(douban_id),
    show_id INTEGER NOT NULL,
    season_id INTEGER NOT NULL,
    season INTEGER NOT NULL,
    series_status TEXT,
    series_end TEXT,
    last_season INTEGER NOT NULL,
    episode_order INTEGER,
    season_end TEXT
);

CREATE TABLE IF NOT EXISTS home_tv_episodes (
    douban_id TEXT NOT NULL REFERENCES home_tv_seasons(douban_id) ON DELETE CASCADE,
    episode_id INTEGER NOT NULL,
    season INTEGER NOT NULL,
    number INTEGER NOT NULL,
    source_air_date TEXT,
    source_timezone TEXT,
    airs_at_utc TEXT,
    air_date TEXT,
    precision TEXT NOT NULL CHECK (precision IN ('time','date','unknown')),
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (douban_id, episode_id)
);
CREATE INDEX IF NOT EXISTS home_tv_episodes_calendar ON home_tv_episodes(air_date, douban_id);

CREATE TABLE IF NOT EXISTS readiness_probe (id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS job_runs (
    job_name TEXT PRIMARY KEY,
    last_success REAL NOT NULL DEFAULT 0,
    last_failure REAL NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    duration REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS job_leases (
    job_name TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    expires_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

COMMIT;
"""


def connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        path, timeout=5, isolation_level=None, check_same_thread=False
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def initialize(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as connection:
        connection.execute("PRAGMA journal_mode = WAL").close()
        connection.executescript(SCHEMA)
        connection.executescript(community_schema.SCHEMA)
        connection.execute("BEGIN IMMEDIATE")
        with connection:
            columns = {
                r["name"]
                for r in connection.execute("PRAGMA table_info(musicops_top_tracks)")
            }
            for name in ("artwork_digest", "artwork_key"):
                if name not in columns:
                    connection.execute(
                        f"ALTER TABLE musicops_top_tracks ADD COLUMN {name} TEXT"
                    )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS musicops_artwork ON musicops_top_tracks(account_id,artwork_key)"
            )
            if not any(
                r["name"] == "quota_digest"
                for r in connection.execute("PRAGMA table_info(musicops_bindings)")
            ):
                connection.execute(
                    "ALTER TABLE musicops_bindings ADD COLUMN quota_digest BLOB"
                )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS musicops_quota_digest ON musicops_bindings(quota_digest)"
            )
            # Legacy alias rows have only a digest. A verified login or the
            # pre-merge profile can supply the original ID after this upgrade.
            if not any(
                row["name"] == "external_user_id"
                for row in connection.execute("PRAGMA table_info(emby_aliases)")
            ):
                connection.execute(
                    "ALTER TABLE emby_aliases ADD COLUMN external_user_id TEXT"
                )
            # The old queue stored both interval refreshes and explicit work in
            # next_attempt_at. Preserve backfills, queued manual requests and retries.
            if not any(
                row["name"] == "last_scheduled_slot"
                for row in connection.execute("PRAGMA table_info(musicops_bindings)")
            ):
                connection.execute(
                    "ALTER TABLE musicops_bindings ADD COLUMN last_scheduled_slot INTEGER"
                )
                connection.execute(
                    """UPDATE musicops_bindings SET next_attempt_at=NULL
                       WHERE last_error_code IS NULL AND backfill_done_through >= backfill_to
                         AND next_attempt_at IS NOT last_requested_at"""
                )
                connection.execute(
                    """UPDATE musicops_bindings SET last_requested_at=NULL
                       WHERE last_requested_at=created_at OR
                           (last_success_at IS NULL AND last_requested_at=updated_at)"""
                )
        # Databases created before PRD nicknames have no display_name column.
        # Inspecting the schema keeps this upgrade idempotent across restarts.
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(prd_users)")
        }
        if "display_name" not in columns:
            connection.execute("ALTER TABLE prd_users ADD COLUMN display_name TEXT")
        if not any(
            row["name"] == "refresh_day"
            for row in connection.execute("PRAGMA table_info(home_tv_refresh)")
        ):
            connection.execute("ALTER TABLE home_tv_refresh ADD COLUMN refresh_day TEXT")
        show_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(home_tv_shows)")
        }
        additions = (
            ("episodes_count", "INTEGER"),
            (
                "completion_state",
                "TEXT NOT NULL DEFAULT 'unknown' CHECK (completion_state IN ('completed', 'pending', 'unknown'))",
            ),
            ("completion_source", "TEXT"),
            ("completion_checked_at", "TEXT"),
            ("external_provider", "TEXT"),
            ("external_show_id", "TEXT"),
            ("last_episode_airdate", "TEXT"),
            ("is_released", "INTEGER"),
        )
        for name, definition in additions:
            if name not in show_columns:
                connection.execute(f"ALTER TABLE home_tv_shows ADD COLUMN {name} {definition}")
        connection.execute(
            "UPDATE home_tv_shows SET completion_state = 'completed' "
            "WHERE completed = 1 AND completion_state <> 'completed'"
        )
        telegram_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(telegram_notify_configs)")
        }
        telegram_additions = (
            ("masked_token", "TEXT NOT NULL DEFAULT ''"),
            ("last_push_at", "TEXT"),
            ("push_paused", "INTEGER NOT NULL DEFAULT 0"),
        )
        for name, definition in telegram_additions:
            if name not in telegram_columns:
                connection.execute(
                    f"ALTER TABLE telegram_notify_configs ADD COLUMN {name} {definition}"
                )
        for table in ("emby_sync_accounts", "tv_completion_subscriptions"):
            columns = {
                row["name"] for row in connection.execute(f"PRAGMA table_info({table})")
            }
            for field in ("consecutive_failures", "next_retry_at"):
                if field not in columns:
                    connection.execute(
                        f"ALTER TABLE {table} ADD COLUMN {field} INTEGER NOT NULL DEFAULT 0"
                    )
        subscription_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(tv_completion_subscriptions)")
        }
        if "notification_claimed_at" not in subscription_columns:
            connection.execute(
                "ALTER TABLE tv_completion_subscriptions ADD COLUMN notification_claimed_at TEXT"
            )


def get_database(request: Request) -> Iterator[sqlite3.Connection]:
    with closing(connect(request.app.state.database_path)) as connection:
        yield connection


def is_database_unavailable(exc: sqlite3.OperationalError) -> bool:
    return (getattr(exc, "sqlite_errorcode", 0) & 0xFF) in (
        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_INTERRUPT
    )


_GLOBAL_DATABASE_ERROR_CODES = frozenset(
    {
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
        sqlite3.SQLITE_FULL,
        sqlite3.SQLITE_IOERR,
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_NOTADB,
        sqlite3.SQLITE_READONLY,
        sqlite3.SQLITE_CANTOPEN,
        sqlite3.SQLITE_INTERRUPT,
        sqlite3.SQLITE_NOMEM,
    }
)
_GLOBAL_DATABASE_ERROR_MARKERS = (
    "database is locked",
    "database table is locked",
    "database or disk is full",
    "disk full",
    "database disk image is malformed",
    "unable to open database file",
    "attempt to write a readonly database",
)


def is_global_database_error(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    if code in _GLOBAL_DATABASE_ERROR_CODES:
        return True
    detail = str(exc).casefold()
    return any(marker in detail for marker in _GLOBAL_DATABASE_ERROR_MARKERS)


def query_statistics(
    connection: sqlite3.Connection, statement: str, parameters: dict[str, str]
) -> list[sqlite3.Row]:
    deadline = monotonic() + 5
    connection.set_progress_handler(lambda: int(monotonic() >= deadline), 1_000)
    try:
        return connection.execute(statement, parameters).fetchall()
    finally:
        connection.set_progress_handler(None, 0)


Database = Annotated[sqlite3.Connection, Depends(get_database)]
