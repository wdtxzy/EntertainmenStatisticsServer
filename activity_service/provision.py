import argparse
import hashlib
import os
import secrets
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from .auth import valid_user_id
from .db import connect, initialize


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Provision a user ID and login credential for the PRD API."
    )
    parser.add_argument("user_id", help="Externally assigned, case-sensitive user ID")
    parser.add_argument(
        "--token-stdin", action="store_true", help="Read an existing token from stdin"
    )
    parser.add_argument(
        "--display-name", help="Optional nickname shown on PRD leaderboards (up to 256 characters)"
    )
    args = parser.parse_args()
    if not valid_user_id(args.user_id):
        parser.error(
            "user_id must contain 1 to 64 printable ASCII characters without spaces"
        )
    if args.display_name is not None and (
        not args.display_name.strip() or len(args.display_name) > 256
    ):
        parser.error("display_name must be 1 to 256 non-blank characters")

    database_path = Path(os.environ.get("ACTIVITY_DB_PATH", "data/activity.sqlite3"))
    initialize(database_path)
    with closing(connect(database_path)) as database:
        existing = database.execute(
            "SELECT user_id FROM prd_users WHERE user_id = ?", (args.user_id,)
        ).fetchone()
        if existing is not None:
            if args.display_name is None:
                parser.exit(1, "The user ID or token is already provisioned.\n")
            database.execute(
                "UPDATE prd_users SET display_name = ? WHERE user_id = ?",
                (args.display_name, args.user_id),
            )
            return

        token = (
            sys.stdin.readline().rstrip("\r\n")
            if args.token_stdin
            else secrets.token_urlsafe(32)
        )
        if not token or any(not ("!" <= char <= "~") for char in token):
            parser.error("A bearer token must be non-empty printable ASCII without spaces")
        try:
            database.execute(
                "INSERT INTO prd_users (user_id, token_hash, display_name) VALUES (?, ?, ?)",
                (args.user_id, hashlib.sha256(token.encode()).digest(), args.display_name),
            )
        except sqlite3.IntegrityError:
            parser.exit(1, "The user ID or token is already provisioned.\n")
    if not args.token_stdin:
        print(token)


if __name__ == "__main__":
    main()
