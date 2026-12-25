"""Audit cached TVMaze completions. Only reopen an explicitly reviewed title."""

import argparse
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .periods import SHANGHAI


def audit(path: Path, *, title: str | None = None, apply: bool = False) -> int:
    if apply and not title:
        raise ValueError("--apply requires an exact --title")
    mode = "rw" if apply else "ro"
    uri = path.resolve().as_uri() + "?mode=" + mode
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        rows = db.execute(
            """
            SELECT h.douban_id, title, episodes_count, episode_order,
                CASE WHEN json_valid(ptgen_json) THEN
                    cast(json_extract(ptgen_json, '$.episodes') AS INTEGER) END AS metadata,
                count(number) AS listed, count(distinct number) AS numbered,
                min(number) AS first, max(number) AS last,
                count(source_air_date) AS dated, max(source_air_date) AS latest,
                max(datetime(airs_at_utc)) > datetime('now') AS future
            FROM home_tv_shows h
            LEFT JOIN home_tv_seasons USING(douban_id)
            LEFT JOIN home_tv_episodes USING(douban_id)
            WHERE h.completed=1 AND h.completion_source='tvmaze'
              AND (? IS NULL OR title=?)
            GROUP BY h.douban_id ORDER BY title
            """,
            (title, title),
        ).fetchall()
        if title and len(rows) != 1:
            raise ValueError("Expected exactly one completed TVMaze title")
        today = datetime.now(SHANGHAI).date().isoformat()
        for row in rows:
            total = row["episodes_count"]
            reasons = []
            if not row["listed"]:
                reasons.append("缺少排期")
            elif row["dated"] < row["listed"] or row["future"] or row["latest"] > today:
                reasons.append("日期待定或未来")
            elif not (
                row["first"] == 1
                and row["last"] == row["numbered"] == row["listed"] == total
            ):
                reasons.append("集号或数量不符")
            if not row["episode_order"]:
                reasons.append("缺少订购集数")
            elif row["episode_order"] != total:
                reasons.append("订购集数冲突")
            if row["metadata"] and row["metadata"] != total:
                reasons.append(f"元数据 {row['metadata']} 与缓存 {total} 冲突")
            if reasons or title:
                print(row["title"], "、".join(reasons) or "缓存一致")
        if apply:
            db.execute(
                """UPDATE home_tv_shows SET completed=0, completion_state='unknown',
                       newly_completed_week=NULL, completion_checked_at=NULL
                   WHERE douban_id=? AND completed=1 AND completion_source='tvmaze'""",
                (rows[0]["douban_id"],),
            )
        return len(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=os.getenv("ACTIVITY_DB_PATH"))
    parser.add_argument("--title")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not args.database:
        parser.error("Provide --database or ACTIVITY_DB_PATH")
    try:
        count = audit(args.database, title=args.title, apply=args.apply)
    except ValueError as exc:
        parser.error(str(exc))
    print("已回退" if args.apply else "只读核对", count)


if __name__ == "__main__":
    main()
