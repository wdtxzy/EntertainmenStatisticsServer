import os
from datetime import datetime
from enum import IntEnum
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Header, HTTPException, Response
from pydantic import BaseModel, Field, field_validator

from .auth import CurrentSession
from .db import Database
from .models import CalendarDate
from .observability import ObservedRoute

router = APIRouter(route_class=ObservedRoute, prefix="/v1", tags=["workouts"])


class WorkoutActivityType(IntEnum):
    """Raw values of Apple's HKWorkoutActivityType on iOS and watchOS."""

    AMERICAN_FOOTBALL = 1
    ARCHERY = 2
    AUSTRALIAN_FOOTBALL = 3
    BADMINTON = 4
    BASEBALL = 5
    BASKETBALL = 6
    BOWLING = 7
    BOXING = 8
    CLIMBING = 9
    CRICKET = 10
    CROSS_TRAINING = 11
    CURLING = 12
    CYCLING = 13
    DANCE = 14
    DANCE_INSPIRED_TRAINING = 15
    ELLIPTICAL = 16
    EQUESTRIAN_SPORTS = 17
    FENCING = 18
    FISHING = 19
    FUNCTIONAL_STRENGTH_TRAINING = 20
    GOLF = 21
    GYMNASTICS = 22
    HANDBALL = 23
    HIKING = 24
    HOCKEY = 25
    HUNTING = 26
    LACROSSE = 27
    MARTIAL_ARTS = 28
    MIND_AND_BODY = 29
    MIXED_METABOLIC_CARDIO_TRAINING = 30
    PADDLE_SPORTS = 31
    PLAY = 32
    PREPARATION_AND_RECOVERY = 33
    RACQUETBALL = 34
    ROWING = 35
    RUGBY = 36
    RUNNING = 37
    SAILING = 38
    SKATING_SPORTS = 39
    SNOW_SPORTS = 40
    SOCCER = 41
    SOFTBALL = 42
    SQUASH = 43
    STAIR_CLIMBING = 44
    SURFING_SPORTS = 45
    SWIMMING = 46
    TABLE_TENNIS = 47
    TENNIS = 48
    TRACK_AND_FIELD = 49
    TRADITIONAL_STRENGTH_TRAINING = 50
    VOLLEYBALL = 51
    WALKING = 52
    WATER_FITNESS = 53
    WATER_POLO = 54
    WATER_SPORTS = 55
    WRESTLING = 56
    YOGA = 57
    BARRE = 58
    CORE_TRAINING = 59
    CROSS_COUNTRY_SKIING = 60
    DOWNHILL_SKIING = 61
    FLEXIBILITY = 62
    HIGH_INTENSITY_INTERVAL_TRAINING = 63
    JUMP_ROPE = 64
    KICKBOXING = 65
    PILATES = 66
    SNOWBOARDING = 67
    STAIRS = 68
    STEP_TRAINING = 69
    WHEELCHAIR_WALK_PACE = 70
    WHEELCHAIR_RUN_PACE = 71
    TAI_CHI = 72
    MIXED_CARDIO = 73
    HAND_CYCLING = 74
    DISC_SPORTS = 75
    FITNESS_GAMING = 76
    CARDIO_DANCE = 77
    SOCIAL_DANCE = 78
    PICKLEBALL = 79
    COOLDOWN = 80
    SWIM_BIKE_RUN = 82
    TRANSITION = 83
    UNDERWATER_DIVING = 84
    OTHER = 3000


class WorkoutReport(BaseModel):
    date: CalendarDate
    duration_seconds: int = Field(strict=True, gt=0, le=2**31 - 1)
    activity_type: WorkoutActivityType
    calories_kcal: float = Field(strict=True, ge=0, allow_inf_nan=False)

    @field_validator("activity_type", mode="before")
    @classmethod
    def validate_activity_type(cls, value: object) -> object:
        if type(value) is not int and not isinstance(value, WorkoutActivityType):
            raise ValueError("Use an integer HealthKit activity type")
        return value


@router.post(
    "/workouts",
    status_code=204,
    responses={
        409: {"description": "Idempotency key already used for a different workout"},
        503: {"description": "Statistics service temporarily unavailable"},
    },
)
def report_workout(
    payload: WorkoutReport,
    session: CurrentSession,
    database: Database,
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", max_length=128, pattern=r"^[!-~]+$")
    ] = None,
) -> Response:
    if (
        session.is_emby
        and not idempotency_key
        and os.getenv("ACTIVITY_REQUIRE_WORKOUT_KEY") == "1"
    ):
        raise HTTPException(422, "Idempotency-Key required")
    if payload.date > datetime.now(ZoneInfo(session.timezone)).date():
        raise HTTPException(
            422, "Workout date is in the future in the account time zone"
        )

    values = (
        payload.date.isoformat(),
        payload.duration_seconds,
        payload.activity_type.value,
        payload.calories_kcal,
    )
    database.execute("BEGIN IMMEDIATE")
    with database:
        result = database.execute(
            """
            INSERT INTO workout_reports (
                user_id, idempotency_key, day, duration_seconds, activity_type, calories_kcal
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (user_id, idempotency_key) DO NOTHING
            """,
            (session.user_id, idempotency_key, *values),
        )
        if result.rowcount == 0:
            existing = database.execute(
                """
                SELECT day, duration_seconds, activity_type, calories_kcal
                FROM workout_reports WHERE user_id = ? AND idempotency_key = ?
                """,
                (session.user_id, idempotency_key),
            ).fetchone()
            if tuple(existing) != values:
                raise HTTPException(
                    409, "Idempotency key already used for a different workout"
                )
    return Response(status_code=204)


@router.delete("/workouts", status_code=204)
def withdraw_workout(
    session: CurrentSession,
    database: Database,
    idempotency_key: Annotated[
        str, Header(alias="Idempotency-Key", max_length=128, pattern=r"^[!-~]+$")
    ],
) -> Response:
    # Use the same header as POST to keep the HealthKit identifier out of URLs.
    database.execute(
        "DELETE FROM workout_reports WHERE user_id=? AND idempotency_key=?",
        (session.user_id, idempotency_key),
    )
    return Response(status_code=204)
