"""Serialize scheduled work across processes sharing the SQLite database."""

import logging
import os
import socket
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from threading import Event, Thread
from time import perf_counter
from uuid import uuid4

from .db import connect
from .observability import record_run

log = logging.getLogger("uvicorn.error.activity")
TTL = 300  # Longer than any single upstream attempt or SQLite busy timeout.


def acquire_lease(path: Path, name: str, holder: str, ttl: float) -> bool:
    with closing(connect(path)) as db:
        return (
            db.execute(
                """
            INSERT INTO job_leases(job_name, holder, expires_at, updated_at)
            VALUES (?, ?, unixepoch() + ?, unixepoch())
            ON CONFLICT(job_name) DO UPDATE SET holder=excluded.holder,
                expires_at=excluded.expires_at, updated_at=excluded.updated_at
            WHERE job_leases.expires_at <= unixepoch() OR job_leases.holder = excluded.holder
            """,
                (name, holder, ttl),
            ).rowcount
            == 1
        )


def renew(path: Path, name: str, holder: str, ttl: float) -> bool:
    with closing(connect(path)) as db:
        return (
            db.execute(
                """UPDATE job_leases SET expires_at=unixepoch()+?, updated_at=unixepoch()
               WHERE job_name=? AND holder=? AND expires_at > unixepoch()""",
                (ttl, name, holder),
            ).rowcount
            == 1
        )


def release(path: Path, name: str, holder: str) -> None:
    with closing(connect(path)) as db:
        db.execute(
            "DELETE FROM job_leases WHERE job_name=? AND holder=?", (name, holder)
        )


def run_job(
    path: Path, name: str, work: Callable[[], bool | None], *, since: float = 0
) -> bool:
    holder = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex}"
    if not acquire_lease(path, name, holder, TTL):
        log.info("Skipping %s because another worker holds its lease", name)
        return False

    # Keep ownership in the worker thread: cancellation of asyncio.to_thread
    # must never release the lease while the synchronous work is still running.
    finished = Event()

    def heartbeat() -> None:
        delay = TTL / 3
        while not finished.wait(delay):
            try:
                if not renew(path, name, holder, TTL):
                    log.error("Lost lease for %s", name)
                    return
                delay = TTL / 3
            except sqlite3.Error:
                log.warning("Lease renewal unavailable for %s", name)
                delay = 1

    try:
        if since:
            with closing(connect(path)) as db:
                recent = db.execute(
                    "SELECT 1 FROM job_runs WHERE job_name=? AND last_success > ?",
                    (name, since),
                ).fetchone()
            if recent:
                log.info(
                    "Skipping %s because another iteration already succeeded", name
                )
                return False
        thread = Thread(target=heartbeat, name=f"{name}-lease", daemon=True)
        thread.start()
        started = perf_counter()
        success = False
        try:
            success = work() is not False
            return success
        finally:
            try:
                if renew(path, name, holder, TTL):
                    record_run(path, name, success, perf_counter() - started)
            finally:
                finished.set()
                thread.join()
    finally:
        release(path, name, holder)
