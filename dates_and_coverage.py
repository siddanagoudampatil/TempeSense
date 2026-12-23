"""
Requested date windows (Phoenix local time), tool date filters, and source coverage.

Phoenix does not observe daylight saving time, so local midnight is always
07:00 UTC. Both Tempe layers store date fields in UTC, so every window is
converted to UTC TIMESTAMP literals before it reaches ArcGIS.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple
from zoneinfo import ZoneInfo

PHOENIX = ZoneInfo("America/Phoenix")


# ==============================================================================
# Requested date windows
# ==============================================================================
class UnsupportedDateError(ValueError):
    """The question mentions dates in a form TempeSense cannot answer reliably."""


SUPPORTED_DATE_INPUTS = (
    "'today', 'yesterday', 'this weekend', a single date (2026-12-19 or 12/19/2026), "
    "or a range such as 'from 2026-12-01 to 2026-12-07'"
)


@dataclass(frozen=True)
class DateWindow:
    """An inclusive range of Phoenix calendar days."""

    first_day: date
    last_day: date
    phrase: Optional[str] = None  # The user's wording for relative dates, e.g. "this weekend".

    @property
    def start_utc(self) -> datetime:
        return _phoenix_midnight_utc(self.first_day)

    @property
    def end_utc(self) -> datetime:
        """Exclusive end: the Phoenix midnight after the last requested day."""
        return _phoenix_midnight_utc(self.last_day + timedelta(days=1))

    def days(self) -> str:
        if self.first_day == self.last_day:
            return self.first_day.isoformat()
        return f"{self.first_day.isoformat()} to {self.last_day.isoformat()}"

    def describe(self) -> str:
        return f"{self.phrase} ({self.days()})" if self.phrase else self.days()

    def as_dict(self) -> Dict[str, Any]:
        return {"phrase": self.phrase, "first_day": self.first_day.isoformat(), "last_day": self.last_day.isoformat()}


def _phoenix_midnight_utc(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=PHOENIX).astimezone(timezone.utc)


_DATE = r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})"
_RANGE_PATTERN = re.compile(
    rf"(?:\b(?:from|between)\s+)?{_DATE}\s*(?:to|through|thru|until|and|-|–)\s*{_DATE}", re.IGNORECASE
)
_SINGLE_DATE_PATTERN = re.compile(_DATE)
_TODAY_PATTERN = re.compile(r"\btoday\b", re.IGNORECASE)
# "The day before yesterday" and "since yesterday" name other windows; they are rejected below.
_YESTERDAY_PATTERN = re.compile(r"(?<!before\s)(?<!since\s)\byesterday\b", re.IGNORECASE)
_THIS_WEEKEND_PATTERN = re.compile(r"\bthis\s+weekend\b", re.IGNORECASE)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_DAY = r"\d{1,2}(?:st|nd|rd|th)?"
_YEAR = r"(?:19|20)\d{2}"
# A number followed by a street direction is an address ("in 2026 E Apache Blvd"), not a year.
_NOT_AN_ADDRESS = r"(?!\s+(?:[NSEW]|north|south|east|west)\b)"

# Date expressions that would silently change the answer if ignored. Each one is
# rejected with a short example of a supported way to ask; bare numbers (street
# numbers, ZIP codes, record IDs) never match.
_MONTH_DAY_PATTERN = re.compile(
    rf"\b(?P<month>{_MONTH})\.?\s+(?P<day>{_DAY})(?:,?\s+(?P<year>{_YEAR}))?\b"
    rf"|\b(?P<day2>{_DAY})\s+(?:of\s+)?(?P<month2>{_MONTH})\b(?:,?\s+(?P<year2>{_YEAR})\b)?",
    re.IGNORECASE,
)
_MONTH_OR_YEAR_PATTERN = re.compile(
    rf"\b(?P<month>{_MONTH})\.?,?\s+(?P<year>{_YEAR})\b"
    rf"|\b(?:in|during|since|throughout|for)\s+(?:the\s+(?:year|month)\s+(?:of\s+)?)?"
    rf"(?:(?P<month2>{_MONTH})\b|(?P<year2>{_YEAR})\b{_NOT_AN_ADDRESS})",
    re.IGNORECASE,
)
_RELATIVE_PATTERN = re.compile(
    r"\b(?:tomorrow|tonight|(?:day\s+before|since)\s+yesterday|(?:(?:last|next|past|coming)\s+)?weekend"
    r"|(?:last|next|past|this|coming)\s+(?:week|month|year|morning|afternoon|evening|night)"
    r"|(?:(?:on|this|next|last|coming|past)\s+)?(?:mon|tues|wednes|thurs|fri|satur|sun)days?)\b",
    re.IGNORECASE,
)

def parse_date_window(question: str, today: date) -> Optional[DateWindow]:
    """
    Find the one date window a question asks about, or None if it names no dates.

    User dates are inclusive. "Yesterday" is the Phoenix calendar day before
    today. "This weekend" is the Saturday and Sunday of the current week: the
    coming one from Monday to Friday, the current one on Saturday or Sunday. Raises UnsupportedDateError for other date phrases,
    invalid dates, reversed ranges, or more than one date expression.
    """
    windows: List[DateWindow] = []
    remaining = question

    def take(pattern: re.Pattern, build) -> None:
        nonlocal remaining
        for match in pattern.finditer(remaining):
            windows.append(build(match))
        remaining = pattern.sub(" ", remaining)

    take(_RANGE_PATTERN, lambda m: _explicit_range(m.group(1), m.group(2)))
    take(_SINGLE_DATE_PATTERN, lambda m: _explicit_range(m.group(1), m.group(1)))
    take(_THIS_WEEKEND_PATTERN, lambda m: _this_weekend(today))
    take(_TODAY_PATTERN, lambda m: DateWindow(today, today, "today"))
    take(_YESTERDAY_PATTERN, lambda m: DateWindow(today - timedelta(days=1), today - timedelta(days=1), "yesterday"))

    _reject_unsupported_dates(remaining, today)
    if len(windows) > 1:
        raise UnsupportedDateError(f"ask about one date range at a time; use {SUPPORTED_DATE_INPUTS}")
    return windows[0] if windows else None


def strip_date_phrases(text: str) -> str:
    """
    The text with every date expression removed, supported or not. Callers use
    the rest to tell a bare date ("yesterday?") from a question about something.
    """
    for pattern in (
        _RANGE_PATTERN, _SINGLE_DATE_PATTERN, _THIS_WEEKEND_PATTERN, _TODAY_PATTERN, _YESTERDAY_PATTERN,
        _MONTH_DAY_PATTERN, _MONTH_OR_YEAR_PATTERN, _RELATIVE_PATTERN,
    ):
        text = pattern.sub(" ", text)
    return text


def _reject_unsupported_dates(text: str, today: date) -> None:
    month_day = _MONTH_DAY_PATTERN.search(text)
    if month_day:
        raise UnsupportedDateError(
            f"'{month_day.group(0)}' is not a supported date format; write it as {_iso_example(month_day, today)}"
        )
    month_or_year = _MONTH_OR_YEAR_PATTERN.search(text)
    if month_or_year:
        raise UnsupportedDateError(
            f"'{month_or_year.group(0)}' is not supported; ask for a range such as {_range_example(month_or_year, today)}"
        )
    relative = _RELATIVE_PATTERN.search(text)
    if relative:
        raise UnsupportedDateError(
            f"'{relative.group(0)}' is not a supported date phrase; use 'today', 'yesterday', 'this weekend', "
            f"or a date such as {today.isoformat()}"
        )


def _iso_example(match: re.Match, today: date) -> str:
    """The ISO form of a "December 5"-style match, or today's date if it is not a real date."""
    month_text = (match.group("month") or match.group("month2")).lower()[:3]
    day_text = re.match(r"\d+", match.group("day") or match.group("day2")).group(0)
    year_text = match.group("year") or match.group("year2")
    try:
        return date(int(year_text) if year_text else today.year, _MONTHS.index(month_text) + 1, int(day_text)).isoformat()
    except ValueError:
        return today.isoformat()


def _range_example(match: re.Match, today: date) -> str:
    """A "from ... to ..." range covering the month or year a match names."""
    year_text = match.group("year") or match.group("year2")
    year = int(year_text) if year_text else today.year
    month_text = match.group("month") or match.group("month2")
    if not month_text:
        return f"from {year}-01-01 to {year}-12-31"
    month = _MONTHS.index(month_text.lower()[:3]) + 1
    last_day = calendar.monthrange(year, month)[1]
    return f"from {year}-{month:02d}-01 to {year}-{month:02d}-{last_day:02d}"


def _this_weekend(today: date) -> DateWindow:
    saturday = today - timedelta(days=1) if today.weekday() == 6 else today + timedelta(days=5 - today.weekday())
    return DateWindow(saturday, saturday + timedelta(days=1), "this weekend")


def _explicit_range(first_text: str, last_text: str) -> DateWindow:
    first_day, last_day = _parse_date(first_text), _parse_date(last_text)
    if last_day < first_day:
        raise UnsupportedDateError(f"the range {first_text} to {last_text} ends before it starts")
    return DateWindow(first_day, last_day)


def _parse_date(text: str) -> date:
    try:
        if "/" in text:
            return datetime.strptime(text, "%m/%d/%Y").date()
        return date.fromisoformat(text)
    except ValueError:
        raise UnsupportedDateError(f"'{text}' is not a valid date") from None


# ==============================================================================
# Tool date filters
# ==============================================================================
def timestamp_literal(moment: datetime) -> str:
    return f"TIMESTAMP '{moment.astimezone(timezone.utc):%Y-%m-%d %H:%M:%S}'"


@dataclass(frozen=True)
class InstantDateFilter:
    """Rows dated by one instant (when an offense occurred): match instants inside the window."""

    field: str
    # How answers describe the dates the rows matched on.
    label = "Phoenix time"

    @property
    def fields(self) -> Tuple[str, ...]:
        return (self.field,)

    def predicate(self, window: DateWindow) -> str:
        return (
            f"{self.field} >= {timestamp_literal(window.start_utc)} "
            f"AND {self.field} < {timestamp_literal(window.end_utc)}"
        )


@dataclass(frozen=True)
class CalendarDateFilter:
    """
    Rows dated by a calendar day with no time of day (when a permit was issued).

    The source stores the day as midnight UTC of that date, so a Phoenix-time
    window would shift each day by seven hours. The requested days are matched
    as UTC calendar days instead: a row matches when its day is one of them.
    """

    field: str
    meaning: str  # What the date records, e.g. "issue date".

    @property
    def label(self) -> str:
        return f"by {self.meaning}"

    @property
    def fields(self) -> Tuple[str, ...]:
        return (self.field,)

    def predicate(self, window: DateWindow) -> str:
        first = datetime.combine(window.first_day, time(0), tzinfo=timezone.utc)
        after_last = datetime.combine(window.last_day + timedelta(days=1), time(0), tzinfo=timezone.utc)
        return f"{self.field} >= {timestamp_literal(first)} AND {self.field} < {timestamp_literal(after_last)}"


@dataclass(frozen=True)
class SpanDateFilter:
    """
    Rows active over a span of days (a closure from StartDate through EndDate).

    A row matches when its span overlaps any requested day. EndDate is the last
    active day, inclusive (the layer stores it as that day's Phoenix midnight),
    a missing EndDate is treated as open-ended, and daily work hours are ignored.
    """

    start_field: str
    end_field: str
    label = "Phoenix time"

    @property
    def fields(self) -> Tuple[str, ...]:
        return (self.start_field, self.end_field)

    def predicate(self, window: DateWindow) -> str:
        return (
            f"{self.start_field} < {timestamp_literal(window.end_utc)} "
            f"AND ({self.end_field} >= {timestamp_literal(window.start_utc)} OR {self.end_field} IS NULL)"
        )


# ==============================================================================
# Source coverage
# ==============================================================================
@dataclass(frozen=True)
class SourceCoverage:
    """
    What a source's metadata says about time. The reported span (a layer's
    timeExtent) is only the time range ArcGIS reports for the layer; it counts
    as confirmed coverage, the dates for which the source holds every record,
    only when the tool states that its publisher establishes that. The last
    edit time, and the dates of rows that happen to exist, never do.
    """

    reported_from: Optional[date] = None
    reported_through: Optional[date] = None
    confirmed: bool = False  # The reported span is the source's established coverage.
    last_edit: Optional[datetime] = None
    unavailable_reason: Optional[str] = None


def read_source_coverage(metadata: Mapping[str, Any], time_extent_confirms_coverage: bool = False) -> SourceCoverage:
    """
    Read a layer's reported time span and last edit time from its metadata JSON.

    The span is timeInfo.timeExtent, present only on time-enabled layers; each
    bound counts the whole Phoenix day it falls on, and a null bound stays
    unknown. It is confirmed coverage only if time_extent_confirms_coverage.
    """
    editing = metadata.get("editingInfo") if isinstance(metadata.get("editingInfo"), dict) else {}
    last_edit = _from_epoch_ms(editing.get("dataLastEditDate", editing.get("lastEditDate")))

    time_info = metadata.get("timeInfo") if isinstance(metadata.get("timeInfo"), dict) else {}
    extent = time_info.get("timeExtent")
    start = end = None
    if isinstance(extent, list) and len(extent) == 2:
        start, end = _from_epoch_ms(extent[0]), _from_epoch_ms(extent[1])
    return SourceCoverage(
        reported_from=start.date() if start else None,
        reported_through=end.date() if end else None,
        confirmed=time_extent_confirms_coverage and bool(start or end),
        last_edit=last_edit,
    )


def _from_epoch_ms(value: Any) -> Optional[datetime]:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc).astimezone(PHOENIX)
    except (OverflowError, OSError, ValueError):
        return None


class CoverageStatus:
    CONFIRMED = "confirmed"  # Confirmed coverage includes every requested day.
    PARTIAL = "partial"  # Confirmed coverage includes some requested days.
    OUTSIDE = "outside"  # Confirmed coverage includes none of the requested days.
    UNCONFIRMED = "unconfirmed"  # Nothing confirms coverage for the requested days.


@dataclass(frozen=True)
class CoverageAssessment:
    status: str
    summary: str
    coverage: SourceCoverage
    unconfirmed_days: Optional[str] = None  # Requested days without confirmed coverage, if any.

    def as_dict(self) -> Dict[str, Any]:
        coverage = self.coverage
        confirmed = coverage.confirmed
        return {
            "status": self.status,
            "summary": self.summary,
            "reported_from": _iso(coverage.reported_from),
            "reported_through": _iso(coverage.reported_through),
            "confirmed_from": _iso(coverage.reported_from) if confirmed else None,
            "confirmed_through": _iso(coverage.reported_through) if confirmed else None,
            "last_edit": coverage.last_edit.isoformat() if coverage.last_edit else None,
            "metadata_unavailable": coverage.unavailable_reason,
        }


def _iso(day: Optional[date]) -> Optional[str]:
    return day.isoformat() if day else None


def assess_coverage(coverage: SourceCoverage, window: DateWindow) -> CoverageAssessment:
    """Compare what the source establishes with the requested days and say what is known."""
    requested = window.describe()
    edit_note = (
        f" The feed was last edited {coverage.last_edit:%Y-%m-%d %H:%M} Phoenix time; "
        "an edit time does not establish coverage."
        if coverage.last_edit
        else ""
    )
    if coverage.unavailable_reason:
        return CoverageAssessment(
            CoverageStatus.UNCONFIRMED,
            f"Coverage metadata is unavailable ({coverage.unavailable_reason}), "
            f"so coverage for {requested} is unconfirmed.",
            coverage,
            unconfirmed_days=window.days(),
        )
    if not coverage.confirmed:
        return CoverageAssessment(
            CoverageStatus.UNCONFIRMED,
            _unconfirmed_summary(coverage, window) + edit_note,
            coverage,
            unconfirmed_days=window.days(),
        )

    first, last = coverage.reported_from, coverage.reported_through
    confirmed = f"The source confirms coverage {_span_text(first, last)}"
    if (first and window.last_day < first) or (last and window.first_day > last):
        return CoverageAssessment(
            CoverageStatus.OUTSIDE, f"{confirmed}, so it cannot answer for {requested}.{edit_note}", coverage
        )
    if first and last and first <= window.first_day and window.last_day <= last:
        return CoverageAssessment(CoverageStatus.CONFIRMED, f"{confirmed}, which includes {requested}.{edit_note}", coverage)
    if first and last:
        covered = DateWindow(max(first, window.first_day), min(last, window.last_day))
        uncovered = ", ".join(part.days() for part in _uncovered_parts(window, first, last))
        return CoverageAssessment(
            CoverageStatus.PARTIAL,
            f"{confirmed}: {covered.days()} is covered, but coverage for {uncovered} is unconfirmed, "
            f"so records for those dates may be missing.{edit_note}",
            coverage,
            unconfirmed_days=uncovered,
        )
    # One confirmed bound that does not exclude the window cannot confirm it either.
    return CoverageAssessment(
        CoverageStatus.UNCONFIRMED,
        f"{confirmed}, so coverage for {requested} is unconfirmed.{edit_note}",
        coverage,
        unconfirmed_days=window.days(),
    )


def _unconfirmed_summary(coverage: SourceCoverage, window: DateWindow) -> str:
    requested = window.describe()
    first, last = coverage.reported_from, coverage.reported_through
    if not (first or last):
        return f"The feed does not confirm which dates it covers, so coverage for {requested} is unconfirmed."
    if (first and window.last_day < first) or (last and window.first_day > last):
        relation = "does not include the requested dates"
    elif first and last and first <= window.first_day and window.last_day <= last:
        relation = "includes the requested dates"
    else:
        relation = "may not include every requested date"
    return (
        f"The feed reports a time span {_span_text(first, last)}, which {relation}, but a reported span "
        f"does not confirm coverage, so coverage for {requested} is unconfirmed."
    )


def _span_text(first: Optional[date], last: Optional[date]) -> str:
    if first and last:
        return f"from {first.isoformat()} through {last.isoformat()}"
    if first:
        return f"from {first.isoformat()} with no stated end"
    return f"through {last.isoformat()} with no stated start"


def _uncovered_parts(window: DateWindow, first: date, last: date) -> List[DateWindow]:
    parts = []
    if window.first_day < first:
        parts.append(DateWindow(window.first_day, first - timedelta(days=1)))
    if window.last_day > last:
        parts.append(DateWindow(last + timedelta(days=1), window.last_day))
    return parts
