"""Private, non-persistent artwork. Only concurrent callers share successful bytes."""

import re
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future
from http.client import HTTPException
from threading import Condition
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request

import pyvips

from . import http_client
from .musicops_client import (
    MusicOpsClient,
    MusicOpsError,
    RateLimited,
    ReauthRequired,
    Unavailable,
    _retry_after,
)

pyvips.cache_set_max(0)  # Do not retain private images in the operation cache.
MAX_BYTES = 8 * 1024 * 1024
Key = tuple[int, int, str]


class NoArtwork(MusicOpsError):
    pass


def thumbnail(data: bytes, mime: str) -> bytes:
    if not data or len(data) > MAX_BYTES:
        raise NoArtwork
    try:
        if mime == "image/jpeg":
            image = pyvips.Image.jpegload_buffer(
                data, access="sequential", fail_on="warning"
            )
        elif mime == "image/png":
            image = pyvips.Image.pngload_buffer(
                data, access="sequential", fail_on="warning"
            )
        elif mime == "image/webp":
            image = pyvips.Image.webpload_buffer(
                data, access="sequential", fail_on="warning"
            )
        else:
            raise NoArtwork
        size = max(image.width, image.height)
        if size > 4096 or image.get_n_pages() != 1:
            raise NoArtwork
        if size > 256:
            image = image.resize(256 / size)
        return image.jpegsave_buffer(Q=85, keep=0)
    except pyvips.Error:
        raise NoArtwork from None


def fetch(client: MusicOpsClient, token: str, digest: str) -> bytes:
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise NoArtwork
    request = Request(client._origin + "/v1/media/artwork/" + digest + ".jpg")
    request.add_unredirected_header("Authorization", "Bearer " + token)
    with client.budget(token, "artwork"):
        handler = http_client.NoRedirect(monotonic() + 5)
        try:
            with http_client.build_opener(handler).open(request, timeout=2) as response:
                if (
                    response.status != 200
                    or response.headers.get("Content-Encoding", "identity")
                    != "identity"
                ):
                    raise NoArtwork
                size = response.headers.get("Content-Length")
                if size is not None and (
                    not size.isdecimal() or len(size) > 10 or int(size) > MAX_BYTES
                ):
                    raise NoArtwork
                raw = response.read(MAX_BYTES + 1)
                if size is not None and len(raw) != int(size):
                    raise NoArtwork
                mime = (
                    response.headers.get("Content-Type", "")
                    .split(";")[0]
                    .strip()
                    .lower()
                )
        except HTTPError as exc:
            with exc:
                if exc.code == 401:
                    raise ReauthRequired from None
                if exc.code == 429:
                    raise RateLimited(
                        _retry_after(exc.headers.get("Retry-After", ""))
                    ) from None
                if exc.code == 404:
                    raise NoArtwork from None
                raise Unavailable from None
        except (OSError, HTTPException):
            raise Unavailable from None
        finally:
            if handler.timer:
                handler.timer.cancel()
            if monotonic() >= handler.deadline:
                raise Unavailable from None
    return thumbnail(raw, mime)


class ArtworkPool:
    def __init__(self, client: MusicOpsClient):
        self.client = client
        self.lock = Condition()
        self.revoked: set[Key] = set()
        self.pending: dict[Key, Future[bytes]] = {}
        self.failures: OrderedDict[Key, tuple[float, type[MusicOpsError]]] = (
            OrderedDict()
        )

    def clear(self, owner: int) -> None:
        with self.lock:
            self.revoked.update(k for k in self.pending if k[0] == owner)
            for key in list(self.failures):
                if key[0] == owner:
                    del self.failures[key]

    def load(self, key: Key, token: str, authorize: Callable[[], str]) -> bytes:
        with self.lock:
            # A cold chart can request ten covers at once. Briefly queue
            # distinct covers, while duplicate subscribers join immediately.
            if not self.lock.wait_for(
                lambda: (
                    key in self.pending
                    or (
                        len(self.pending) < 4
                        and sum(k[0] == key[0] for k in self.pending) < 2
                    )
                ),
                timeout=1,
            ):
                raise Unavailable
            failure = self.failures.get(key)
            if failure and monotonic() < failure[0]:
                raise failure[1]()
            existing = self.pending.get(key)
            if existing is None:
                future: Future[bytes] = Future()
                self.pending[key] = future
        if existing is not None:
            return existing.result()
        try:
            if authorize() != key[2]:
                raise NoArtwork
            result = fetch(self.client, token, key[2])
            future.set_result(result)
            return result
        except Exception as exc:
            future.set_exception(exc)
            if isinstance(exc, (NoArtwork, Unavailable)):
                with self.lock:
                    if key in self.revoked:
                        raise
                    self.failures[key] = (
                        monotonic() + (300 if isinstance(exc, NoArtwork) else 30),
                        type(exc),
                    )
                    if len(self.failures) > 2048:
                        self.failures.popitem(last=False)
            raise
        finally:
            with self.lock:
                del self.pending[key]
                self.revoked.discard(key)
                self.lock.notify_all()
