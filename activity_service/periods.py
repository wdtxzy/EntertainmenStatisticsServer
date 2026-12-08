from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
DAY = timedelta(days=1)
MICROSECOND = timedelta(microseconds=1)


class Period(StrEnum):
    YESTERDAY = "yesterday"
    THIS_WEEK = "this_week"
    THIS_MONTH = "this_month"
    LAST_MONTH = "last_month"
    LAST_180_DAYS = "last_180_days"
    YEAR_TO_DATE = "year_to_date"


def midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, SHANGHAI)


def utc_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class Window:
    start: datetime | None
    end: datetime

    def query_parameters(self) -> dict[str, str]:
        end_midnight = midnight(self.end.date())
        first_full_day = ""
        leading_start = leading_end = ""
        trailing_start = end_midnight
        if self.start is not None:
            first_full_day = self.start.date().isoformat()
            trailing_start = max(end_midnight, self.start)
            if self.start.time() != time.min:
                next_midnight = midnight(self.start.date() + DAY)
                first_full_day = next_midnight.date().isoformat()
                leading_start = utc_timestamp(self.start)
                leading_end = utc_timestamp(min(next_midnight, end_midnight))

        return {
            "first_full_day": first_full_day,
            "end_day": end_midnight.date().isoformat(),
            "leading_start": leading_start,
            "leading_end": leading_end,
            "trailing_start": utc_timestamp(trailing_start),
            "trailing_end": utc_timestamp(self.end),
        }


def period_window(as_of: datetime, period: Period | None) -> Window:
    now = as_of.astimezone(SHANGHAI)
    day = now.date()
    today = midnight(day)
    this_month = midnight(day.replace(day=1))
    # Queries include the captured instant; an exclusive end keeps midnight boundaries exact.
    through_now = (as_of.astimezone(UTC) + MICROSECOND).astimezone(SHANGHAI)

    match period:
        case Period.YESTERDAY:
            return Window(midnight(day - DAY), today)
        case Period.THIS_WEEK:
            return Window(midnight(day - timedelta(days=day.weekday())), through_now)
        case Period.THIS_MONTH:
            return Window(this_month, through_now)
        case Period.LAST_MONTH:
            previous_month = (this_month.date() - DAY).replace(day=1)
            return Window(midnight(previous_month), this_month)
        case Period.LAST_180_DAYS:
            beginning = (as_of.astimezone(UTC) - timedelta(days=180)).astimezone(
                SHANGHAI
            )
            return Window(beginning, through_now)
        case Period.YEAR_TO_DATE:
            return Window(midnight(day.replace(month=1, day=1)), through_now)
        case None:
            return Window(None, through_now)
