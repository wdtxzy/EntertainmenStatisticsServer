"""Operator-only, transactional merge of two verified Emby accounts.

Run with python -m activity_service.merge_accounts. Dry runs simulate the very
same transaction on an in-memory snapshot of a read-only connection.
"""

import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from .emby_identity import alias_digest, audit, fill_verified_alias, prefix
from .periods import SHANGHAI
from .prd_users import emby_prd_user_id, upsert_prd_user_for_emby_in_tx

# Static allowlist for every interpolated SQL identifier. New owner fields
# are a hard stop even if the corresponding table happens to be empty.
OWNERS = {
    "community_content": "account_id",
    "community_blocks": "account_id",
    "community_reports": "account_id",
    "community_actions": "account_id",
    "community_mutes": "account_id",
    "community_likes": "account_id",
    "community_terms": "account_id",
    "community_rates": "account_id",
    "community_hot": "account_id",
    "users": "id",
    "merged_accounts": "target_id",
    "emby_profiles": "account_id",
    "emby_aliases": "account_id",
    "emby_identity_audit": "account_id",
    "emby_fingerprints": "account_id",
    "emby_sync_accounts": "account_id",
    "emby_movie_pending_days": "account_id",
    "emby_movie_days": "account_id",
    "sessions": "user_id",
    "daily_reports": "user_id",
    "workout_reports": "user_id",
    "weread_reading_days": "account_id",
    "weread_books": "account_id",
    "musicops_seen_pages": "account_id",
    "musicops_sync_state": "account_id",
    "musicops_plays": "account_id",
    "musicops_dirty_days": "account_id",
    "musicops_bindings": "account_id",
    "musicops_listening_days": "account_id",
    "musicops_top_tracks": "account_id",
    "telegram_notify_configs": "account_id",
    "tv_completion_subscriptions": "account_id",
    "prd_users": "user_id",
    "prd_sessions": "user_id",
    "report_event": "user_id",
    "user_daily_duration": "user_id",
    "prd_weread_reading_days": "user_id",
}
PRD = {
    "prd_users",
    "prd_sessions",
    "report_event",
    "user_daily_duration",
    "prd_weread_reading_days",
}
# Match only genuine unique keys. In particular NULL workout keys are distinct.
KEEP_TARGET = {
    "community_terms": ("version",),
    "community_likes": ("content_id",),
    "emby_fingerprints": ("fingerprint",),
    "emby_movie_pending_days": ("day",),
    "daily_reports": ("day", "activity", "installation_id"),
    "workout_reports": ("idempotency_key",),
    "musicops_bindings": (),
    "musicops_listening_days": ("day",),
    "musicops_top_tracks": ("day", "rank"),
    "telegram_notify_configs": (),
    "tv_completion_subscriptions": ("douban_id",),
    "report_event": ("session_id",),
    "user_daily_duration": ("activity", "stat_date"),
}


class MergeError(Exception):
    """Only operator-safe diagnostics, never raw row data."""


def check_schema(db: sqlite3.Connection) -> None:
    tables = {
        r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
    }
    found = set()
    for table in tables:
        for row in db.execute("SELECT name FROM pragma_table_info(?)", (table,)):
            if row[0] in {"account_id", "user_id"}:
                found.add((table, row[0]))
        for parent, column in db.execute(
            'SELECT "table", "from" FROM pragma_foreign_key_list(?)', (table,)
        ):
            if parent in OWNERS:
                found.add((table, column))
    extra = found - set(OWNERS.items()) - {
        ("merged_accounts", "retired_id"),
        ("community_blocks", "blocked_id"),
        ("community_content", "parent_id"),
        ("community_likes", "content_id"),
        ("community_deletions", "content_id"),
    }
    problems = [f"{table}.{column}" for table, column in sorted(extra)]
    problems += [f"missing {t}" for t in sorted(OWNERS.keys() - tables)]
    if problems:
        raise MergeError("Unhandled schema: " + ", ".join(problems))


def move_unique(
    db: sqlite3.Connection, table: str, owners: tuple[int, int] | tuple[str, str]
) -> int:
    column = OWNERS[table]
    match = "".join(f" AND dst.{k}=src.{k}" for k in KEEP_TARGET[table])
    db.execute(
        f"""DELETE FROM {table} AS src WHERE src.{column}=? AND EXISTS (
            SELECT 1 FROM {table} AS dst WHERE dst.{column}=? {match})""",
        owners,
    )
    duplicates = db.execute("SELECT changes()").fetchone()[0]
    db.execute(f"UPDATE {table} SET {column}=? WHERE {column}=?", owners[::-1])
    return duplicates


def merge_reading(
    db: sqlite3.Connection, src: int, dst: int, report: dict[str, Any]
) -> None:
    # Include independent PRD-only imports as well as the dashboard days.
    # For equal durations prefer the destination, then the primary day.
    psrc, pdst = emby_prd_user_id(src), emby_prd_user_id(dst)
    rows = db.execute(
        """SELECT account_id, day, duration_seconds, source_account_hash, updated_at
           FROM weread_reading_days WHERE account_id IN (?,?)
           UNION ALL
           SELECT CAST(substr(user_id,6) AS INTEGER), stat_date, duration_seconds,
                  source_account_hash, updated_at
           FROM prd_weread_reading_days WHERE user_id IN (?,?)""",
        (src, dst, psrc, pdst),
    ).fetchall()
    best: dict[str, sqlite3.Row] = {}
    variants: dict[str, set[int]] = {}
    for row in rows:
        day, seconds = row["day"], row["duration_seconds"]
        variants.setdefault(day, set()).add(seconds)
        prev = best.get(day)
        if prev is None or (seconds, row["account_id"] == dst) > (
            prev["duration_seconds"],
            prev["account_id"] == dst,
        ):
            best[day] = row
    report["reading_max_conflicts"] = {
        day: sorted(values) for day, values in variants.items() if len(values) > 1
    }
    db.execute("DELETE FROM weread_reading_days WHERE account_id IN (?,?)", (src, dst))
    db.executemany(
        """INSERT INTO weread_reading_days
           (account_id,day,duration_seconds,source_account_hash,updated_at) VALUES (?,?,?,?,?)""",
        [(dst, *tuple(row)[1:]) for row in best.values()],
    )
    db.execute(
        "DELETE FROM prd_weread_reading_days WHERE user_id IN (?,?)", (psrc, pdst)
    )
    db.execute(
        """INSERT INTO prd_weread_reading_days
           (user_id,stat_date,duration_seconds,source_account_hash,updated_at)
           SELECT ?, day, duration_seconds, source_account_hash, updated_at
           FROM weread_reading_days WHERE account_id=? AND day<=?""",
        (pdst, dst, datetime.now(SHANGHAI).date().isoformat()),
    )
    snapshots = dict(
        db.execute(
            """SELECT account_id, max(updated_at) FROM weread_books
           WHERE account_id IN (?,?) GROUP BY account_id""",
            (src, dst),
        )
    )
    take_source = snapshots.get(src, "") > snapshots.get(dst, "")
    report["books_snapshot"] = {
        "from": snapshots.get(src),
        "into": snapshots.get(dst),
        "keep": src if take_source else dst,
    }
    db.execute(
        "DELETE FROM weread_books WHERE account_id=?", (dst if take_source else src,)
    )
    if take_source:
        db.execute(
            "UPDATE weread_books SET account_id=? WHERE account_id=?", (dst, src)
        )


def merge_movies(
    db: sqlite3.Connection, src: int, dst: int, report: dict[str, Any]
) -> None:
    report["movie_max_conflicts"] = [
        dict(row)
        for row in db.execute(
            """SELECT day, a.duration_seconds AS from_seconds, b.duration_seconds AS into_seconds,
                      max(a.duration_seconds,b.duration_seconds) AS keep_seconds
               FROM emby_movie_days a JOIN emby_movie_days b USING (day)
               WHERE a.account_id=? AND b.account_id=? AND a.duration_seconds<>b.duration_seconds
               ORDER BY day""",
            (src, dst),
        )
    ]
    db.execute(
        """INSERT INTO emby_movie_days(account_id, day, duration_seconds)
           SELECT ?,day,duration_seconds FROM emby_movie_days WHERE account_id=?
           ON CONFLICT (account_id,day) DO UPDATE SET
               duration_seconds=max(emby_movie_days.duration_seconds,excluded.duration_seconds)""",
        (dst, src),
    )
    db.execute("DELETE FROM emby_movie_days WHERE account_id=?", (src,))
    # Install a missing target checkpoint before reparenting pending days.
    db.execute(
        """INSERT INTO emby_sync_accounts(account_id,encrypted_key,first_day,next_day,needs_login)
           SELECT ?,encrypted_key,first_day,next_day,needs_login FROM emby_sync_accounts
           WHERE account_id=? ON CONFLICT(account_id) DO NOTHING""",
        (dst, src),
    )
    report["keep_target_duplicates"]["emby_movie_pending_days"] = move_unique(
        db, "emby_movie_pending_days", (src, dst)
    )
    db.execute(
        """DELETE FROM emby_movie_pending_days WHERE account_id=?
           AND day IN (SELECT day FROM emby_movie_days WHERE account_id=?)""",
        (dst, dst),
    )
    db.execute("DELETE FROM emby_sync_accounts WHERE account_id=?", (src,))


def counts(db: sqlite3.Connection, src: int, dst: int) -> dict[str, list[int]]:
    result = {}
    for table, column in OWNERS.items():
        result[table] = [
            db.execute(
                f"SELECT count(*) FROM {table} WHERE {column}=?",
                (emby_prd_user_id(i) if table in PRD else i,),
            ).fetchone()[0]
            for i in (src, dst)
        ]
    return result


def merge_community(db: sqlite3.Connection, src: int, dst: int) -> None:
    # Transform both ends of relationships before deduplicating. A block
    # between the merging profiles must not become a self-block.
    db.execute(
        """INSERT OR IGNORE INTO community_blocks
           SELECT CASE WHEN account_id=:src THEN :dst ELSE account_id END,
                  CASE WHEN blocked_id=:src THEN :dst ELSE blocked_id END
           FROM community_blocks WHERE (account_id=:src OR blocked_id=:src)
             AND NOT (account_id IN (:src,:dst) AND blocked_id IN (:src,:dst))""",
        {"src": src, "dst": dst},
    )
    db.execute("DELETE FROM community_blocks WHERE account_id=? OR blocked_id=?", (src, src))
    db.execute("DELETE FROM community_hot WHERE account_id IN (?,?)", (src, dst))
    db.execute(
        """INSERT INTO community_mutes SELECT ?,until_at,reason FROM community_mutes
           WHERE account_id=? ON CONFLICT(account_id) DO UPDATE SET
           until_at=excluded.until_at,reason=excluded.reason WHERE excluded.until_at>until_at""",
        (dst, src),
    )
    db.execute("DELETE FROM community_mutes WHERE account_id=?", (src,))
    db.execute(
        """INSERT INTO community_rates SELECT ?,action,bucket,hits FROM community_rates
           WHERE account_id=? ON CONFLICT(account_id,action) DO UPDATE SET
           hits=CASE WHEN bucket=excluded.bucket THEN hits+excluded.hits ELSE excluded.hits END,
           bucket=excluded.bucket WHERE bucket<=excluded.bucket""",
        (dst, src),
    )
    db.execute("DELETE FROM community_rates WHERE account_id=?", (src,))
    for table in ("community_content", "community_actions"):
        db.execute(f"UPDATE {table} SET account_id=? WHERE account_id=?", (dst, src))
    for table in ("community_reports", "community_actions"):
        db.execute(
            f"""UPDATE OR IGNORE {table} SET target_id=?
                WHERE target_type IN ('user','appeal') AND target_id=?""",
            (dst, src),
        )
    # Only duplicate open reports can conflict. Preserve closed history.
    db.execute("DELETE FROM community_reports WHERE target_type IN ('user','appeal') AND target_id=?", (src,))
    db.execute("UPDATE OR IGNORE community_reports SET account_id=? WHERE account_id=?", (dst, src))
    db.execute("DELETE FROM community_reports WHERE account_id=?", (src,))
    db.execute("""DELETE FROM community_reports WHERE account_id=? AND closed_at IS NULL
                  AND ((target_type='user' AND target_id=?) OR
                  (target_type IN ('post','comment') AND target_id IN
                  (SELECT id FROM community_content WHERE account_id=?)))""", (dst,dst,dst))
    db.execute("""UPDATE community_content SET state='visible' WHERE state='reported'
                  AND NOT EXISTS (SELECT 1 FROM community_reports WHERE target_type IN ('post','comment')
                                  AND target_id=community_content.id AND closed_at IS NULL)""")


def merge(db: sqlite3.Connection, src: int, dst: int) -> dict[str, Any]:
    if src <= 0 or dst <= 0 or src == dst:
        raise MergeError("Choose two distinct positive internal IDs")
    check_schema(db)
    prior = db.execute(
        "SELECT target_id FROM merged_accounts WHERE retired_id=?", (src,)
    ).fetchone()
    if prior and prior[0] == dst:
        return {"status": "already merged", "from": src, "into": dst}
    profiles = {
        r["account_id"]: r
        for r in db.execute(
            """SELECT account_id,external_user_id,user_name,display_name FROM emby_profiles
           WHERE account_id IN (?,?)""",
            (src, dst),
        )
    }
    if len(profiles) != 2 or prior:
        raise MergeError("Two active Emby profiles required")
    if db.execute("SELECT 1 FROM job_leases WHERE expires_at>unixepoch()").fetchone():
        raise MergeError("A background job is active")
    old, main = profiles[src]["external_user_id"], profiles[dst]["external_user_id"]
    before = counts(db, src, dst)
    report: dict[str, Any] = {
        "from": src,
        "into": dst,
        "unhandled": [],
        "keep_target_duplicates": {
            "emby_sync_accounts": min(before["emby_sync_accounts"])
        },
        "alias_prefix": prefix(old),
        "canonical_prefix": prefix(main),
    }
    psrc, pdst = emby_prd_user_id(src), emby_prd_user_id(dst)
    if not before["prd_users"][1]:
        upsert_prd_user_for_emby_in_tx(
            db, dst, profiles[dst]["display_name"], profiles[dst]["user_name"]
        )
    db.execute("DELETE FROM sessions WHERE user_id=?", (src,))
    db.execute("DELETE FROM prd_sessions WHERE user_id=?", (psrc,))
    merge_movies(db, src, dst, report)
    merge_reading(db, src, dst, report)
    merge_community(db, src, dst)
    # Private workspaces and chart capabilities never migrate between owners.
    if any(before["musicops_bindings"]):
        for table in (
            "musicops_sync_state",
            "musicops_seen_pages",
            "musicops_plays",
            "musicops_dirty_days",
            "musicops_top_tracks",
        ):
            db.execute(f"DELETE FROM {table} WHERE account_id IN (?,?)", (src, dst))
        db.execute(
            """UPDATE musicops_bindings SET binding_version=binding_version+1,
                   next_attempt_at=0 WHERE account_id IN (?,?) AND status='active'""",
            (src, dst),
        )
    # Do not discard a working binding or pending reminder in favor of
    # a disabled/canceled target. A notified target still prevents resends.
    report["prefer_source"] = {
        "musicops_bindings": db.execute(
            """DELETE FROM musicops_bindings WHERE account_id=? AND status<>'active'
               AND EXISTS (SELECT 1 FROM musicops_bindings WHERE account_id=? AND status='active')""",
            (dst, src),
        ).rowcount,
        "tv_completion_subscriptions": db.execute(
            """DELETE FROM tv_completion_subscriptions WHERE account_id=? AND status='canceled'
               AND douban_id IN (SELECT douban_id FROM tv_completion_subscriptions
                                 WHERE account_id=? AND status='pending')""",
            (dst, src),
        ).rowcount,
    }
    for table in KEEP_TARGET:
        if table != "emby_movie_pending_days":
            report["keep_target_duplicates"][table] = move_unique(
                db, table, (psrc, pdst) if table in PRD else (src, dst)
            )
    # Session IDs deduplicate events. Whole days and partial windows must
    # agree, so recompute event-backed rollups, preserving standalone imports.
    if before["report_event"][0]:
        db.execute(
            """INSERT INTO user_daily_duration(user_id, activity, stat_date, duration_seconds, updated_at)
               SELECT user_id, activity, stat_date, min(86400,sum(duration_seconds)), max(received_at)
               FROM report_event WHERE user_id=? GROUP BY activity, stat_date
               ON CONFLICT(user_id,activity,stat_date) DO UPDATE SET
                   duration_seconds=excluded.duration_seconds, updated_at=excluded.updated_at""",
            (pdst,),
        )
    for table in ("emby_aliases", "emby_identity_audit", "merged_accounts"):
        column = OWNERS[table]
        db.execute(f"UPDATE {table} SET {column}=? WHERE {column}=?", (dst, src))
    db.execute("DELETE FROM prd_users WHERE user_id=?", (psrc,))
    db.execute("DELETE FROM emby_profiles WHERE account_id=?", (src,))
    alias = db.execute(
        """INSERT INTO emby_aliases(external_id_digest, account_id, source, note, external_user_id)
           VALUES (?, ?, 'merge', ?, ?)
           ON CONFLICT(external_id_digest) DO UPDATE SET external_user_id=excluded.external_user_id
           WHERE account_id=excluded.account_id AND
                 (external_user_id IS NULL OR external_user_id=excluded.external_user_id)""",
        (alias_digest(old), dst, f"Retired internal account {src}", old),
    )
    if not alias.rowcount:
        raise MergeError("Alias already belongs to a different identity")
    audit(db, dst, main, old, "merge")
    db.execute(
        "INSERT INTO merged_accounts(retired_id,target_id) VALUES (?,?)", (src, dst)
    )
    after = counts(db, src, dst)
    if any(values[0] for t, values in after.items() if t != "users"):
        raise MergeError("A retired account reference remains")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise MergeError("Foreign key verification failed")
    report["columns"] = ["from_before", "into_before", "from_after", "into_after"]
    report["tables"] = {t: before[t] + after[t] for t in before}
    return report


def restore_alias(
    db: sqlite3.Connection, src: int, dst: int, backup: Path
) -> dict[str, Any]:
    """Recover a legacy alias only for an already completed merge."""
    if not db.execute(
        "SELECT 1 FROM merged_accounts WHERE retired_id=? AND target_id=?", (src, dst)
    ).fetchone():
        raise MergeError("No matching completed merge")
    with closing(
        sqlite3.connect(backup.resolve().as_uri() + "?mode=ro", uri=True)
    ) as prior:
        profile = prior.execute(
            "SELECT external_user_id FROM emby_profiles WHERE account_id=?", (src,)
        ).fetchone()
    if not profile:
        raise MergeError("Missing source profile in the pre-merge backup")
    external = profile[0]
    if fill_verified_alias(db, dst, external):
        status = "alias restored"
    elif db.execute(
        """SELECT 1 FROM emby_aliases
           WHERE account_id=? AND external_id_digest=? AND external_user_id=?""",
        (dst, alias_digest(external), external),
    ).fetchone():
        status = "alias already recorded"
    else:
        raise MergeError("Backup profile does not match a verified alias of the target")
    return {"status": status, "from": src, "into": dst}


def run(
    path: Path,
    src: int,
    dst: int,
    *,
    apply: bool,
    expected: dict[str, Any] | None = None,
    alias_backup: Path | None = None,
) -> dict[str, Any]:
    uri = path.resolve().as_uri()
    with closing(
        sqlite3.connect(uri + "?mode=rw" if apply else ":memory:", uri=True)
    ) as db:
        if not apply:
            with closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as live:
                live.backup(db)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            result = (
                restore_alias(db, src, dst, alias_backup)
                if alias_backup is not None
                else merge(db, src, dst)
            )
            if expected is not None and result != expected:
                raise MergeError(
                    "Plan changed. Transaction rolled back. Review a new dry run."
                )
            return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database",
        type=Path,
        default=os.getenv("ACTIVITY_DB_PATH", "data/activity.sqlite3"),
    )
    parser.add_argument("--from", dest="src", type=int, required=True)
    parser.add_argument("--into", type=int, required=True)
    parser.add_argument(
        "--alias-backup",
        type=Path,
        help="Only restore a verified alias from a pre-merge SQLite backup",
    )
    parser.add_argument(
        "--expect-plan",
        action="store_true",
        help="Require the reviewed dry-run JSON on stdin before commit",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        expected = None
        if args.expect_plan:
            expected = json.load(sys.stdin)
            if not args.apply or not isinstance(expected, dict):
                raise MergeError("Expected a dry-run JSON object with --apply")
        result = run(
            args.database,
            args.src,
            args.into,
            apply=args.apply,
            expected=expected,
            alias_backup=args.alias_backup,
        )
    except json.JSONDecodeError:
        print("Invalid plan JSON", file=sys.stderr)
        return 1
    except MergeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except sqlite3.Error as exc:
        print(
            f"Merge failed ({type(exc).__name__}). Transaction not committed.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
