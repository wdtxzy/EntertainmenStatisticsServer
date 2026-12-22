"""Helpers for mapping Emby accounts to internal PRD leaderboard users."""

import secrets
import sqlite3
import unicodedata

from . import observability
from .periods import SHANGHAI


def emby_prd_user_id(account_id: int) -> str:
    return f"emby:{account_id}"


def clean_emby_display_name(display_name: str | None, user_name: str | None) -> str | None:
    """Return a safe, bounded leaderboard display name from an Emby profile."""
    for candidate in (display_name, user_name):
        if not candidate:
            continue
        value = "".join(
            char for char in candidate if not unicodedata.category(char).startswith("C")
        ).strip()[:32]
        if value:
            return value
    return None


def upsert_prd_user_for_emby_in_tx(
    database: sqlite3.Connection,
    account_id: int,
    display_name: str | None,
    user_name: str | None,
) -> str:
    """Create or update an Emby's PRD user while the caller owns the transaction."""
    user_id = emby_prd_user_id(account_id)
    nickname = clean_emby_display_name(display_name, user_name)
    existing = database.execute(
        "SELECT user_id FROM prd_users WHERE user_id = ?", (user_id,)
    ).fetchone()
    if existing is not None:
        database.execute(
            "UPDATE prd_users SET display_name = ? WHERE user_id = ?",
            (nickname, user_id),
        )
        return user_id

    # Generate the opaque credential only for a newly inserted row. It is never
    # returned to clients and cannot be guessed through /v1/auth/prd.
    database.execute(
        "INSERT INTO prd_users (user_id, token_hash, display_name) VALUES (?, ?, ?)",
        (user_id, secrets.token_bytes(32), nickname),
    )

    # Upgrade users that already synced their reading history before automatic
    # PRD provisioning was introduced. The date guard keeps future rows out of
    # the leaderboard and the conflict clause makes this backfill idempotent.
    today = observability.utc_now().astimezone(SHANGHAI).date().isoformat()
    database.execute(
        """
        INSERT INTO prd_weread_reading_days
            (user_id, stat_date, duration_seconds, source_account_hash, updated_at)
        SELECT ?, day, duration_seconds, source_account_hash, updated_at
        FROM weread_reading_days
        WHERE account_id = ? AND day <= ?
        ON CONFLICT (user_id, stat_date) DO NOTHING
        """,
        (user_id, account_id, today),
    )
    return user_id


def ensure_prd_user_for_emby(database: sqlite3.Connection, account_id: int) -> str:
    """Lazily provision an Emby's PRD user, avoiding a write lock on the fast path."""
    user_id = emby_prd_user_id(account_id)
    found = database.execute(
        "SELECT user_id FROM prd_users WHERE user_id = ?", (user_id,)
    ).fetchone()
    if found is not None:
        return user_id

    database.execute("BEGIN IMMEDIATE")
    with database:
        # Another request may have provisioned the user while this request was
        # waiting for the write lock.
        found = database.execute(
            "SELECT user_id FROM prd_users WHERE user_id = ?", (user_id,)
        ).fetchone()
        if found is not None:
            return user_id
        profile = database.execute(
            "SELECT display_name, user_name FROM emby_profiles WHERE account_id = ?",
            (account_id,),
        ).fetchone()
        if profile is None:
            # Session.is_emby is derived from this profile, so this indicates a
            # stale database row rather than a normal authentication failure.
            raise ValueError(f"No Emby profile exists for account {account_id}")
        return upsert_prd_user_for_emby_in_tx(
            database, account_id, profile["display_name"], profile["user_name"]
        )
