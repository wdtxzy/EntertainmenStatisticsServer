"""Compress API responses only. Keep health probes and operational endpoints untouched."""

import re

from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipMiddleware, IdentityResponder
from starlette.types import ASGIApp, Receive, Scope, Send

GZIP_MINIMUM_SIZE = 1024


class ApiGZipMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.gzip = GZipMiddleware(
            app,
            minimum_size=GZIP_MINIMUM_SIZE,
            compresslevel=5,
            exclude_content_types=("image/*", "text/event-stream"),
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/v1/"):
            await self.app(scope, receive, send)
            return
        # Starlette checks for the substring "gzip" even if explicitly refused.
        encoding = Headers(scope=scope).get("accept-encoding", "")
        if re.search(r"(?:^|,)\s*gzip\s*;\s*q=0(?:\.0*)?\s*(?:,|$)", encoding, re.IGNORECASE):
            await IdentityResponder(self.app, GZIP_MINIMUM_SIZE)(scope, receive, send)
            return
        await self.gzip(scope, receive, send)
