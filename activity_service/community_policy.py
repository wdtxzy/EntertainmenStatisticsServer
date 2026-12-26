"""Community transport, content rules and account-level gates."""

import os
import re
import sqlite3
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from time import time
from typing import Annotated, Literal, Self

from fastapi import Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .auth import CurrentSession
from .db import Database

PREFIX = "/v1/community"
TERMS = 1
BASE_WORDS = (
    "代开发票",
    "博彩下注",
    "裸聊",
    "招嫖",
    "出售毒品",
    "加群返利",
    "刷单返现",
    "办假证",
)
CONTACT = re.compile(
    r"https?[:：]|www\.|[a-z0-9-]+\.(?:[a-z]{2,}|中国)(?:[^\w]|$)|"
    r"[\w.+-]+@[\w.-]+\.\w+|1[3-9]\d{9}|(?:微信|加微信|加我微信|加微|加v|vx|v信|qq|电话|电报群|telegram)[:：号是]*[a-z0-9_-]{3,}"
    r"|(?:\d{1,3}\.){3}\d{1,3}|[a-z]+://"
)


def normalized(value: str) -> str:
    return "".join(
        c
        for c in unicodedata.normalize("NFKC", value).casefold()
        if not c.isspace() and not unicodedata.category(c).startswith("C")
    )


@dataclass(frozen=True)
class Settings:
    read: bool
    write: bool
    admins: frozenset[int]
    threshold: int
    words: tuple[str, ...]

    @classmethod
    def load(cls) -> Self:
        def get(key: str, default: str = "") -> str:
            return os.getenv("ACTIVITY_COMMUNITY_" + key, default)

        admins = frozenset(
            int(s) for s in get("ADMIN_ACCOUNT_IDS").split(",") if s.strip()
        )
        threshold = int(get("REPORT_THRESHOLD", "3"))
        if threshold < 1 or any(i < 1 for i in admins):
            raise ValueError("Invalid community moderation settings")
        words = BASE_WORDS + tuple(
            normalized(w) for w in get("BLOCKED_WORDS").split(",") if normalized(w)
        )
        return cls(get("READ") == "1", get("WRITE") == "1", admins, threshold, words)

    def check(self, *values: str | None) -> None:
        for value in values:
            if value is None:
                continue
            clean = normalized(value)
            if (
                not clean
                or any(w in clean for w in self.words)
                or CONTACT.search(clean)
                or re.search(r"1[3-9]\d{9}", re.sub(r"[-().]", "", clean))
                or re.search(r"<[^>]+>", value)
            ):
                raise HTTPException(422, "content_rejected")


class CommunityMiddleware:
    """Bound even chunked input before JSON parsing. Cover error responses too."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(PREFIX):
            await self.app(scope, receive, send)
            return

        async def private(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["cache-control"] = "private, no-store"
            await send(message)

        body = bytearray()
        while True:
            part = await receive()
            if part["type"] == "http.disconnect":
                return
            chunk = part.get("body", b"")
            if len(body) + len(chunk) > 32768:
                await JSONResponse({"detail": "body_too_large"}, 413)(
                    scope, receive, private
                )
                return
            body.extend(chunk)
            if not part.get("more_body"):
                break
        headers = Request(scope).headers
        if (
            body
            and headers.get("content-type", "").partition(";")[0].strip().lower()
            != "application/json"
        ):
            await JSONResponse({"detail": "json_required"}, 415)(
                scope, receive, private
            )
            return
        ready = True

        async def replay() -> Message:
            nonlocal ready
            if ready:
                ready = False
                return {"type": "http.request", "body": bytes(body)}
            return await receive()

        await self.app(scope, replay, private)


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @model_validator(mode="before")
    @classmethod
    def clean(cls, data: object) -> object:
        if isinstance(data, dict):
            for key, value in data.items():
                if isinstance(value, str):
                    value = unicodedata.normalize(
                        "NFC", value.replace("\r\n", "\n")
                    ).strip()
                    if not normalized(value) or any(
                        unicodedata.category(c) in {"Cc", "Cs"} and c != "\n"
                        for c in value
                    ):
                        raise ValueError("invalid text")
                    data[key] = value
        return data


Kind = Literal["film", "music", "book", "thought"]
Target = Literal["post", "comment", "user"]


class Item(Payload):
    kind: Literal["film", "music", "book"]
    title: str = Field(min_length=1, max_length=160)
    subtitle: str | None = Field(None, max_length=120)
    external_id: str | None = Field(None, pattern=r"^[1-9][0-9]{0,17}$")


class Post(Payload):
    kind: Kind
    title: str | None = Field(None, max_length=60)
    body: str = Field(min_length=1, max_length=2000)
    rating: int | None = Field(None, ge=1, le=5)
    item: Item | None = None

    @model_validator(mode="after")
    def valid_item(self) -> Self:
        if self.kind != "thought" and (not self.item or self.item.kind != self.kind):
            raise ValueError("matching item required")
        if self.rating and not self.item:
            raise ValueError("rating needs item")
        if self.item and self.item.kind != "film" and self.item.external_id:
            raise ValueError("only a film can reference a Douban subject")
        return self


class Edit(Post):
    version: int = Field(ge=1)


class Comment(Payload):
    body: str = Field(min_length=1, max_length=500)


class Agreement(Payload):
    version: Literal[1]


class Report(Payload):
    target_type: Target
    target_id: int = Field(gt=0, lt=2**63)
    reason: Literal["spam", "abuse", "privacy", "illegal", "copyright", "other"]
    detail: str | None = Field(None, max_length=300)


class Reason(Payload):
    reason: str = Field(min_length=1, max_length=300)


class Decision(Reason):
    action: Literal["hide", "remove", "restore", "dismiss"]
    version: int = Field(gt=0)


class Mute(Reason):
    seconds: int = Field(ge=60, le=365 * 86400)


@dataclass
class Context:
    db: sqlite3.Connection
    uid: int
    now: int
    settings: Settings

    def require_admin(self) -> None:
        if self.uid not in self.settings.admins:
            raise HTTPException(403, "admin_required")

    def user(self, uid: int) -> None:
        if not self.db.execute(
            """SELECT 1 FROM users WHERE id=? AND id NOT IN
             (SELECT retired_id FROM merged_accounts)""",
            (uid,),
        ).fetchone():
            raise HTTPException(404, "not_found")

    def mute_until(self) -> int | None:
        row = self.db.execute(
            "SELECT until_at FROM community_mutes WHERE account_id=? AND until_at>?",
            (self.uid, self.now),
        ).fetchone()
        return row[0] if row else None

    def agreed(self) -> bool:
        return bool(
            self.db.execute(
                "SELECT 1 FROM community_terms WHERE account_id=? AND version=?",
                (self.uid, TERMS),
            ).fetchone()
        )

    def publish(self) -> None:
        if self.mute_until():
            raise HTTPException(403, "muted")
        if not self.agreed():
            raise HTTPException(403, "terms_required")

    def quota(self, action: str, seconds: int, limit: int) -> None:
        local = self.now + 8 * 3600
        bucket = local // seconds
        if not self.db.execute(
            """INSERT INTO community_rates VALUES(?,?,?,1)
            ON CONFLICT(account_id,action) DO UPDATE SET bucket=excluded.bucket,
            hits=CASE WHEN bucket=excluded.bucket THEN hits+1 ELSE 1 END
            WHERE bucket<>excluded.bucket OR hits<?""",
            (self.uid, action, bucket, limit),
        ).rowcount:
            raise HTTPException(
                429,
                "rate_limited",
                headers={"Retry-After": str(seconds - local % seconds)},
            )


def context(
    request: Request, session: CurrentSession, database: Database
) -> Iterator[Context]:
    ctx = Context(database, session.user_id, int(time()), request.app.state.community)
    if not ctx.settings.read:
        raise HTTPException(503, "community_disabled")
    write = request.method != "GET"
    if (
        write
        and not request.headers.get("origin")
        and request.headers.get("x-community-client") != "1"
    ):
        raise HTTPException(403, "client_header_required")
    if request.scope["route"].path.startswith(PREFIX + "/admin/"):
        ctx.require_admin()
    if write and not ctx.settings.write and request.scope["route"].name not in SAFETY:
        raise HTTPException(503, "read_only")
    with database:
        database.execute("BEGIN IMMEDIATE")
        ctx.user(ctx.uid)
        ctx.quota("write" if write else "read", 60, 60 if write else 90)
    with database:
        database.execute(
            "BEGIN IMMEDIATE"
            if write or request.query_params.get("sort") == "hot"
            else "BEGIN"
        )
        ctx.user(ctx.uid)
        yield ctx


SAFETY = {
    "delete_post",
    "delete_comment",
    "clear_community",
    "report",
    "appeal",
    "block",
    "unblock",
    "moderate",
    "resolve",
    "mute",
    "unmute",
    "unlike_post",
    "unlike_comment",
}
Actor = Annotated[Context, Depends(context, scope="function")]
Limit = Annotated[int, Query(ge=1, le=50)]
