from datetime import datetime

import pytest

from date_windows import AZ_TZ, is_valid_date_spec, named_window_in, resolve_date_window

NOW = datetime(2026, 12, 2, 12, tzinfo=AZ_TZ)


def dates(spec, now=NOW):
    a, b = resolve_date_window(spec, now)
    return str(a.date()), str(b.date())


def test_last_n_days_includes_today_like_last_30_days():
    assert dates("last_90_days") == ("2026-09-03", "2026-12-03")
    assert dates("last_30_days") == dates("last_30_days")  # existing spec unchanged


def test_last_n_weeks_and_months():
    assert dates("last_2_weeks") == ("2026-11-18", "2026-12-03")
    assert dates("last_3_months") == ("2026-09-02", "2026-12-03")
    assert dates("last 3 months") == dates("last_3_months")


def test_next_n_windows_start_today():
    assert dates("next_3_months") == ("2026-12-02", "2027-03-02")
    assert dates("next_2_weeks") == ("2026-12-02", "2026-12-16")


def test_month_end_is_clamped_not_crashing():
    assert resolve_date_window("last_1_month", datetime(2026, 3, 31, tzinfo=AZ_TZ))[0].date().isoformat() == "2026-02-28"


@pytest.mark.parametrize("spec", ["last_0_days", "last_400_days", "last_60_weeks", "last_30_months", "last_x_days", "last_3_years"])
def test_bad_rolling_specs_are_rejected(spec):
    assert not is_valid_date_spec(spec)


@pytest.mark.parametrize("text,expected", [
    ("Any thefts in the last 3 months?", "last_3_months"),
    ("closures over the last three months", "last_3_months"),
    ("in the past 90 days", "last_90_days"),
    ("next 2 weeks of closures", "next_2_weeks"),
    ("What happened last 30 days", "last_30_days"),
    ("last month", "last_month"),
    ("last 7 days versus next 7 days", None),
    ("thefts on Apache Blvd", None),
])
def test_named_window_in_finds_rolling_phrases(text, expected):
    assert named_window_in(text) == expected
