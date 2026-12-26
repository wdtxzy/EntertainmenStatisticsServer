"""Consistent SQLite snapshot, independent safety ledger and offline recovery.

Always write a new file. Never edit a live database or a backup in place.
"""

import argparse
import os
import sqlite3
from contextlib import closing
from pathlib import Path

LEDGER = {
    "origin": "SELECT lineage FROM community_origin",
    "merges": "SELECT retired_id,target_id FROM merged_accounts",
    "content": "SELECT id,version,state,updated_at FROM community_content",
    "deletions": "SELECT content_id,deleted_at FROM community_deletions",
    "mutes": "SELECT account_id,until_at FROM community_mutes",
    "blocks": "SELECT account_id,blocked_id FROM community_blocks",
    "likes": "SELECT account_id,content_id FROM community_likes",
    "terms": "SELECT account_id,version FROM community_terms",
    "scrubbed": "SELECT id FROM community_reports WHERE detail IS NULL",
}


def readonly(path: Path) -> str:
    return path.resolve().as_uri() + "?mode=ro"


def reconcile(db: sqlite3.Connection, ledger: Path) -> None:
    db.execute("ATTACH DATABASE ? AS safety", (readonly(ledger),))
    db.execute("BEGIN IMMEDIATE")
    if not db.execute(
        "SELECT 1 FROM community_origin JOIN safety.origin USING(lineage)"
    ).fetchone():
        raise ValueError("Different database lineage")
    for left, right in (
        ("merged_accounts", "safety.merges"),
        ("safety.merges", "merged_accounts"),
    ):
        if db.execute(
            f"SELECT retired_id,target_id FROM {left} EXCEPT SELECT retired_id,target_id FROM {right}"
        ).fetchone():
            raise ValueError("Reconcile account merges before recovery")
    if db.execute("""SELECT 1 FROM community_content c LEFT JOIN safety.content s USING(id)
        WHERE s.id IS NULL OR s.version<c.version OR s.updated_at<c.updated_at""").fetchone():
        raise ValueError("Outdated safety ledger")
    db.execute("""INSERT OR IGNORE INTO community_deletions(content_id,deleted_at)
        SELECT content_id,deleted_at FROM safety.deletions JOIN community_content ON id=content_id""")
    db.execute("""UPDATE community_content SET body='',title=NULL,item=NULL,rating=NULL,
        state='deleted',version=version+1,updated_at=d.deleted_at FROM safety.deletions d
        WHERE id=d.content_id AND state<>'deleted'""")
    # Never republish an earlier revision that was replaced or reported.
    db.execute("""UPDATE community_content AS c SET state=CASE WHEN s.state='removed'
        THEN 'removed' ELSE 'hidden' END FROM safety.content s WHERE c.id=s.id
        AND c.state<>'deleted' AND (s.version>c.version OR s.state IN ('reported','hidden','removed'))""")
    db.execute(
        """UPDATE community_reports SET detail=NULL WHERE id IN (SELECT id FROM safety.scrubbed)"""
    )
    db.execute("""UPDATE community_reports SET closed_at=unixepoch(),detail=NULL
        WHERE target_type IN ('post','comment') AND target_id IN (SELECT content_id FROM community_deletions)""")
    db.execute("DELETE FROM community_hot")
    db.execute(
        """DELETE FROM community_likes WHERE (account_id,content_id) NOT IN (SELECT * FROM safety.likes)"""
    )
    db.execute(
        """DELETE FROM community_terms WHERE (account_id,version) NOT IN (SELECT * FROM safety.terms)"""
    )
    db.execute("""INSERT OR IGNORE INTO community_blocks SELECT * FROM safety.blocks
          WHERE account_id IN (SELECT id FROM users) AND blocked_id IN (SELECT id FROM users)""")
    db.execute("""INSERT INTO community_mutes SELECT account_id,until_at,'recovery' FROM safety.mutes
         WHERE account_id IN (SELECT id FROM users) ON CONFLICT(account_id) DO UPDATE SET
         until_at=max(until_at,excluded.until_at)""")


def backup(
    source: Path, output: Path, *, ledger_only: bool = False, replay: Path | None = None
) -> None:
    os.close(os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        with closing(sqlite3.connect(output.resolve().as_uri(), uri=True)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            if ledger_only:
                db.execute("ATTACH DATABASE ? AS live", (readonly(source),))
                db.execute("BEGIN")
                for table, query in LEDGER.items():
                    db.execute(f"CREATE TABLE {table} AS {query}")
            else:
                with closing(sqlite3.connect(readonly(source), uri=True)) as src:
                    src.backup(db)
                if replay:
                    reconcile(db, replay)
            if (
                db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or db.execute("PRAGMA foreign_key_check").fetchone()
            ):
                raise ValueError("Backup consistency check failed")
    except BaseException:
        output.unlink(missing_ok=True)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--ledger-only", action="store_true")
    mode.add_argument("--replay", type=Path)
    backup(**vars(parser.parse_args()))


if __name__ == "__main__":
    main()
