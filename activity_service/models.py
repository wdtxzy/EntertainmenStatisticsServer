import re
from datetime import date
from enum import StrEnum
from functools import cache
from importlib.resources import files
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    HttpUrl,
    SecretStr,
    field_validator,
)


def parse_calendar_date(value: object) -> date:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value
    ):
        raise ValueError("Use a date in YYYY-MM-DD format")
    return date.fromisoformat(value)


CalendarDate = Annotated[date, BeforeValidator(parse_calendar_date)]


class Activity(StrEnum):
    MOVIE = "movie"
    READING = "reading"
    EXERCISE = "exercise"
    MUSIC = "music"


@cache
def supported_timezones() -> set[str]:
    return set(files("tzdata").joinpath("zones").read_text(encoding="utf-8").splitlines())


class Credentials(BaseModel):
    username: str = Field(min_length=3, max_length=32, pattern=r"^[a-zA-Z0-9_-]+$")
    password: SecretStr = Field(min_length=10, max_length=128)

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        return value.lower()


class Registration(Credentials):
    timezone: str = Field(default="Asia/Shanghai", min_length=1, max_length=128)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        if value not in supported_timezones():
            raise ValueError("Unknown IANA time zone")
        return value


class Account(BaseModel):
    username: str
    timezone: str


class Login(Credentials):
    installation_id: UUID


class SessionInfo(BaseModel):
    timezone: str


class EmbyProfile(BaseModel):
    user_id: str = Field(min_length=1, max_length=128)
    user_name: str = Field(min_length=1, max_length=256)
    display_name: str = Field(min_length=1, max_length=256)
    avatar_url: HttpUrl | None = None

    @field_validator("user_id", "user_name", "display_name")
    @classmethod
    def require_profile_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Emby profile fields cannot be blank")
        return value


class EmbyLogin(EmbyProfile):
    installation_id: UUID


class EmbySessionInfo(SessionInfo):
    profile: EmbyProfile
    account_id: str = Field(min_length=1)
    alias_user_ids: list[str] = Field(min_length=1)


class EmbyMovieSyncStatus(BaseModel):
    date: date
    status: Literal["synced", "pending", "reauthorize", "not_enrolled", "no_data"]
    duration_seconds: int | None = None


class DailyReport(BaseModel):
    duration_seconds: int = Field(strict=True, ge=0)
    revision: int = Field(strict=True, ge=1, le=2**63 - 1)


class DailyStats(BaseModel):
    date: date
    durations_seconds: dict[Activity, int]


class StatsResponse(BaseModel):
    timezone: str
    days: list[DailyStats]
    totals_seconds: dict[Activity, int]
