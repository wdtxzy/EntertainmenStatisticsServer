from datetime import UTC, datetime, timedelta

from activity_service.periods import SHANGHAI, Period, period_window


def test_yesterday_on_leap_day_uses_february_29():
    as_of = datetime(2024, 3, 1, 12, tzinfo=SHANGHAI)

    window = period_window(as_of, Period.YESTERDAY)

    assert window.start == datetime(2024, 2, 29, tzinfo=SHANGHAI)
    assert window.end == datetime(2024, 3, 1, tzinfo=SHANGHAI)


def test_last_month_at_new_year_crosses_the_previous_year():
    as_of = datetime(2025, 1, 1, 0, 0, tzinfo=SHANGHAI)

    window = period_window(as_of, Period.LAST_MONTH)

    assert window.start == datetime(2024, 12, 1, tzinfo=SHANGHAI)
    assert window.end == datetime(2025, 1, 1, tzinfo=SHANGHAI)


def test_this_week_starts_on_monday_and_includes_the_captured_instant():
    as_of = datetime(2024, 1, 7, 23, 59, 59, 999999, tzinfo=SHANGHAI)

    window = period_window(as_of, Period.THIS_WEEK)

    assert window.start == datetime(2024, 1, 1, tzinfo=SHANGHAI)
    assert window.end == datetime(2024, 1, 8, tzinfo=SHANGHAI)
    assert window.end.astimezone(UTC) == as_of.astimezone(UTC) + timedelta(microseconds=1)


def test_period_query_parameters_preserve_microsecond_exclusive_boundary():
    as_of = datetime(2026, 12, 22, 23, 59, 59, 999999, tzinfo=SHANGHAI)

    parameters = period_window(as_of, Period.THIS_MONTH).query_parameters()

    assert parameters["first_full_day"] == "2026-12-01"
    assert parameters["end_day"] == "2026-12-23"
    assert parameters["trailing_end"] == "2026-12-22T16:00:00.000000+00:00"
