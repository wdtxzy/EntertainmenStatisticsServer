"""Record one scheduled iteration, including failures returned by best-effort jobs."""
from collections.abc import Callable
from pathlib import Path
from time import perf_counter

from .observability import record_run


def run_job(path: Path, name: str, work: Callable[[], bool | None]) -> bool:
    started = perf_counter()
    success = False
    try:
        success = work() is not False
        return success
    finally:
        record_run(path, name, success, perf_counter() - started)
