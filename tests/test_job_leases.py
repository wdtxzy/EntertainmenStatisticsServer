from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from time import time

import pytest

from activity_service import jobs
from activity_service.db import connect, initialize


def test_atomic_competition_and_expired_takeover(tmp_path):
    path = tmp_path / "jobs.db"
    initialize(path)
    barrier = Barrier(2, timeout=5)

    def compete(holder):
        barrier.wait()
        return jobs.acquire_lease(path, "scan", holder, 60)

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = list(pool.map(compete, ["a", "b"]))
    assert sorted(winners) == [False, True]
    winner, other = ("a", "b") if winners[0] else ("b", "a")
    assert jobs.renew(path, "scan", winner, 120)
    assert not jobs.renew(path, "scan", other, 60)
    with closing(connect(path)) as db:
        db.execute("UPDATE job_leases SET expires_at=unixepoch()-1")
    assert jobs.acquire_lease(path, "scan", other, 60)
    jobs.release(path, "scan", winner)
    assert not jobs.acquire_lease(path, "scan", winner, 60)


def test_finished_job_releases_and_skips_same_interval(tmp_path):
    path = tmp_path / "jobs.db"
    initialize(path)
    since = time() - 60
    assert jobs.run_job(path, "scan", lambda: True, since=since)
    assert not jobs.run_job(path, "scan", lambda: pytest.fail("duplicate"), since=since)
    with pytest.raises(ValueError):
        jobs.run_job(path, "scan", lambda: (_ for _ in ()).throw(ValueError("failed")))
    assert jobs.acquire_lease(path, "scan", "other", 60)
    with closing(connect(path)) as db:
        row = db.execute("SELECT * FROM job_runs").fetchone()
        assert row["last_success"] > 0 and row["last_failure"] > 0
        assert row["consecutive_failures"] == 1
