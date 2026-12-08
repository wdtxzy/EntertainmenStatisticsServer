import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Annotated

from fastapi import Depends, Request

SCHEMA = """
BEGIN;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    timezone TEXT NOT NULL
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


def get_database(request: Request) -> Iterator[sqlite3.Connection]:
    with closing(connect(request.app.state.database_path)) as connection:
        yield connection


Database = Annotated[sqlite3.Connection, Depends(get_database)]
