import argparse
import hashlib
import hmac
import os
import secrets
import sqlite3
import sys
import unicodedata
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
    nickname = parser.add_mutually_exclusive_group()
    nickname.add_argument(
        "--display-name", help="Optional nickname shown on PRD leaderboards (1 to 32 characters)"
    )
    nickname.add_argument(
        "--clear-display-name", action="store_true", help="Clear an existing leaderboard nickname"
    )
    args = parser.parse_args()
    if not valid_user_id(args.user_id):
        parser.error(
            "user_id must contain 1 to 64 printable ASCII characters without spaces; emby: is reserved"
        )
    display_name = args.display_name
    if display_name is not None:
        if any(unicodedata.category(char).startswith("C") for char in display_name):
            parser.error("display_name cannot contain control characters")
        display_name = display_name.strip()
        if not 1 <= len(display_name) <= 32:
            parser.error("display_name must be 1 to 32 non-blank characters")
    nickname_requested = display_name is not None or args.clear_display_name

    database_path = Path(os.environ.get("ACTIVITY_DB_PATH", "data/activity.sqlite3"))
    initialize(database_path)
    with closing(connect(database_path)) as database:
        existing = database.execute(
            "SELECT user_id, token_hash FROM prd_users WHERE user_id = ?", (args.user_id,)
        ).fetchone()
        if existing is not None:
            if not nickname_requested:
                parser.exit(1, "The user ID or token is already provisioned.\n")
            if args.token_stdin:
                supplied_token = sys.stdin.readline().rstrip("\r\n")
                if not supplied_token or any(
                    not ("!" <= char <= "~") for char in supplied_token
                ):
                    parser.error("A bearer token must be non-empty printable ASCII without spaces")
                if not hmac.compare_digest(
                    existing["token_hash"], hashlib.sha256(supplied_token.encode()).digest()
                ):
                    parser.exit(1, "The supplied token does not match the existing user.\n")
            database.execute(
                "UPDATE prd_users SET display_name = ? WHERE user_id = ?",
                (None if args.clear_display_name else display_name, args.user_id),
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
                (args.user_id, hashlib.sha256(token.encode()).digest(), display_name),
            )
        except sqlite3.IntegrityError:
            parser.exit(1, "The user ID or token is already provisioned.\n")
    if not args.token_stdin:
        print(token)


if __name__ == "__main__":
    main()
