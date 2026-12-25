from typing import Annotated, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query
from pydantic import (
    AliasChoices,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
)

from . import observability
from .auth import CurrentSession
from .db import Database
from .models import CalendarDate
from .observability import ObservedRoute
from .periods import SHANGHAI
from .prd_users import upsert_prd_user_for_emby_in_tx


class ApiModel(BaseModel):
    model_config = ConfigDict(validate_by_name=True)


class ReadingDay(ApiModel):
    date: CalendarDate
    duration_seconds: int = Field(
        strict=True,
        ge=0,
        le=86_400,
        validation_alias=AliasChoices("duration_seconds", "durationSeconds"),
    )


class ReadingDaysPayload(ApiModel):
    source_account_hash: str = Field(
        min_length=1,
        max_length=128,
        validation_alias=AliasChoices("source_account_hash", "sourceAccountHash"),
    )
    days: list[ReadingDay] = Field(min_length=1, max_length=366)

    @field_validator("source_account_hash")
    @classmethod
    def normalize_source_hash(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("source_account_hash cannot be blank")
        return value


class WereadBook(ApiModel):
    book_id: str = Field(
        min_length=1,
        max_length=512,
        validation_alias=AliasChoices("book_id", "bookId"),
    )
    item_type: Literal["ebook", "album"] = "ebook"
    title: str = Field(min_length=1, max_length=2048)
    author: str | None = Field(default=None, max_length=2048)
    cover_url: str | None = Field(
        default=None, max_length=4096, validation_alias=AliasChoices("cover_url", "coverUrl")
    )
    progress: int | None = Field(default=None, strict=True, ge=0, le=100)
    finish_reading: bool = Field(
        default=False,
        validation_alias=AliasChoices("finish_reading", "finishReading"),
    )
    reading_seconds: int = Field(
        default=0,
        strict=True,
        ge=0,
        validation_alias=AliasChoices("reading_seconds", "readingSeconds"),
    )
    last_read_at: AwareDatetime | None = Field(
        default=None, validation_alias=AliasChoices("last_read_at", "lastReadAt")
    )
    reader_link: str | None = Field(
        default=None, max_length=4096, validation_alias=AliasChoices("reader_link", "readerLink")
    )

    @field_validator("cover_url", "reader_link")
    @classmethod
    def validate_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            scheme = urlsplit(value).scheme.lower()
        except ValueError:
            scheme = ""
        if scheme not in {"http", "https"}:
            raise ValueError("URL must use http:// or https://")
        return value


class BooksPayload(ApiModel):
    source_account_hash: str = Field(
        min_length=1,
        max_length=128,
        validation_alias=AliasChoices("source_account_hash", "sourceAccountHash"),
    )
    books: list[WereadBook] = Field(max_length=50)

    @field_validator("source_account_hash")
    @classmethod
    def normalize_source_hash(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("source_account_hash cannot be blank")
        return value


class BooksResponse(ApiModel):
    books: list[WereadBook]


router = APIRouter(route_class=ObservedRoute, prefix="/v1/weread", tags=["weread"])


def _validate_unique_dates(days: list[ReadingDay]) -> None:
    if len({item.date for item in days}) != len(days):
        raise HTTPException(422, "The same date may only appear once")


def _validate_main_dates(days: list[ReadingDay], session: CurrentSession) -> None:
    _validate_unique_dates(days)
    now = observability.utc_now()
    latest = max(
        now.astimezone(ZoneInfo(session.timezone)).date(),
        now.astimezone(ZoneInfo("Asia/Shanghai")).date(),
    )
    if any(item.date > latest for item in days):
        raise HTTPException(422, "Reading date cannot be in the future")


@router.put("/reading-days")
def save_reading_days(
    payload: ReadingDaysPayload, session: CurrentSession, database: Database
) -> dict[str, int]:
    _validate_main_dates(payload.days, session)
    updated_at = observability.utc_now().isoformat(timespec="microseconds")
    database.execute("BEGIN IMMEDIATE")
    with database:
        database.executemany(
            """
            INSERT INTO weread_reading_days
                (account_id, day, duration_seconds, source_account_hash, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (account_id, day) DO UPDATE SET
                duration_seconds = excluded.duration_seconds,
                source_account_hash = excluded.source_account_hash,
                updated_at = excluded.updated_at
            """,
            (
                (
                    session.user_id,
                    item.date.isoformat(),
                    item.duration_seconds,
                    payload.source_account_hash,
                    updated_at,
                )
                for item in payload.days
            ),
        )
        if session.is_emby:
            profile = database.execute(
                "SELECT display_name, user_name FROM emby_profiles WHERE account_id = ?",
                (session.user_id,),
            ).fetchone()
            if profile is None:
                raise HTTPException(403, "Emby profile is unavailable")
            prd_user_id = upsert_prd_user_for_emby_in_tx(
                database,
                session.user_id,
                profile["display_name"],
                profile["user_name"],
            )
            shanghai_today = observability.utc_now().astimezone(SHANGHAI).date()
            database.executemany(
                """
                INSERT INTO prd_weread_reading_days
                    (user_id, stat_date, duration_seconds, source_account_hash, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (user_id, stat_date) DO UPDATE SET
                    duration_seconds = excluded.duration_seconds,
                    source_account_hash = excluded.source_account_hash,
                    updated_at = excluded.updated_at
                """,
                (
                    (
                        prd_user_id,
                        item.date.isoformat(),
                        item.duration_seconds,
                        payload.source_account_hash,
                        updated_at,
                    )
                    for item in payload.days
                    if item.date <= shanghai_today
                ),
            )
    return {"upserted_days": len(payload.days)}


def _validate_unique_books(books: list[WereadBook]) -> None:
    keys = [(book.item_type, book.book_id) for book in books]
    if len(set(keys)) != len(keys):
        raise HTTPException(422, "The same item_type and book_id may only appear once")


@router.put("/books")
def save_books(
    payload: BooksPayload, session: CurrentSession, database: Database
) -> dict[str, int]:
    _validate_unique_books(payload.books)
    updated_at = observability.utc_now().isoformat(timespec="microseconds")
    database.execute("BEGIN IMMEDIATE")
    with database:
        database.execute("DELETE FROM weread_books WHERE account_id = ?", (session.user_id,))
        database.executemany(
            """
            INSERT INTO weread_books
                (account_id, item_type, book_id, title, author, cover_url, progress,
                 finish_reading, reading_seconds, last_read_at, reader_link,
                 source_account_hash, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                (
                    session.user_id,
                    book.item_type,
                    book.book_id,
                    book.title,
                    book.author,
                    book.cover_url,
                    book.progress,
                    int(book.finish_reading),
                    book.reading_seconds,
                    book.last_read_at.isoformat() if book.last_read_at else None,
                    book.reader_link,
                    payload.source_account_hash,
                    updated_at,
                )
                for book in payload.books
            ),
        )
    return {"saved_books": len(payload.books)}


@router.get("/books", response_model=BooksResponse)
def get_books(
    session: CurrentSession,
    database: Database,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> BooksResponse:
    rows = database.execute(
        """
        SELECT item_type, book_id, title, author, cover_url, progress,
               finish_reading, reading_seconds, last_read_at, reader_link
        FROM weread_books
        WHERE account_id = ?
        ORDER BY last_read_at DESC NULLS LAST, reading_seconds DESC, book_id ASC
        LIMIT ?
        """,
        (session.user_id, limit),
    ).fetchall()
    return BooksResponse(
        books=[
            WereadBook(
                item_type=row["item_type"],
                book_id=row["book_id"],
                title=row["title"],
                author=row["author"],
                cover_url=row["cover_url"],
                progress=row["progress"],
                finish_reading=bool(row["finish_reading"]),
                reading_seconds=row["reading_seconds"],
                last_read_at=row["last_read_at"],
                reader_link=row["reader_link"],
            )
            for row in rows
        ]
    )
