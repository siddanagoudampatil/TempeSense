"""Plain-English answers with citations, built only from the records the agent retrieved.

narrate(result, now, tool=None) -> {"text", "record_ids", "source", "ungrounded"}

There is no LLM in this module. Every record id, date and count in the text is copied from the
returned records or the resolved date window, so the answer cannot state something the City's
data did not say. check_grounding() re-verifies that, which also lets a future LLM-written
summary be checked the same way.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set

from date_windows import AZ_TZ, resolve_date_window

ID_FIELDS = {"query_tempe_general_offenses": "PrimaryKey", "query_tempe_street_closures": "PermitNumber"}
MAX_LISTED = 10

_MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
_DATE_TEXT = re.compile(rf"\b(?:{_MONTHS}) \d{{1,2}}, \d{{4}}\b")
_ID_TEXT = re.compile(r"\b[A-Z]{2,5}\d{5,}\b")
_COUNT_TEXT = re.compile(r"\bI found (\d+)\b")


# ---------------------------------------------------------------- formatting helpers
def _dt(ms: Any) -> Optional[datetime]:
    if ms in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(int(ms) / 1000, AZ_TZ)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def fmt_date(d: datetime) -> str:
    return f"{d.strftime('%b')} {d.day}, {d.year}"


def fmt_datetime(d: datetime) -> str:
    hour = d.hour % 12 or 12
    return f"{fmt_date(d)} at {hour}:{d.minute:02d} {'AM' if d.hour < 12 else 'PM'}"


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _sentence_case(text: str) -> str:
    text = text.lower()
    return text[:1].upper() + text[1:]


def clean_offense(label: Any) -> str:
    """'[23H] THEFT OF BICYCLE   ' -> 'Theft of bicycle'."""
    text = re.sub(r"^\s*\[[^\]]*\]\s*", "", _clean(label))
    return _sentence_case(text) if text else "Offense (type not given)"


def _title_street(text: str) -> str:
    text = " ".join(w if re.fullmatch(r"[NSEW]", w) else w.capitalize() for w in text.split())
    return re.sub(r"(\d)(St|Nd|Rd|Th)\b", lambda m: m.group(1) + m.group(2).lower(), text)


def clean_address(address: Any) -> str:
    """'7XX E APACHE BLVD' -> 'the 700 block of E Apache Blvd'. Unmasked text is only title-cased."""
    text = _clean(address)
    if not text:
        return ""
    match = re.match(r"^(\d+)(X+)\s+(.*)$", text, re.IGNORECASE)
    if match:
        block = int(match.group(1)) * 10 ** len(match.group(2))
        return f"the {block} block of {_title_street(match.group(3))}"
    return _title_street(text)


def describe_window(spec: Optional[str], now: datetime) -> Optional[str]:
    """Phrase for a date_range ("on Nov 13, 2026" / "from Oct 1, 2026 to Oct 31, 2026"), or None."""
    if not spec:
        return None
    try:
        start, end = resolve_date_window(spec, now)
    except ValueError:
        return None
    last = end - timedelta(days=1) if end - start >= timedelta(days=1) else start
    first_s, last_s = fmt_date(start), fmt_date(last)
    return f"on {first_s}" if first_s == last_s else f"from {first_s} to {last_s}"


# ---------------------------------------------------------------- record lines
def _offense_line(n: int, rec: Dict[str, Any], dates: Set[str]) -> str:
    when = _dt(rec.get("OccurrenceDatetime"))
    if when:
        dates.add(fmt_date(when))
    parts = [clean_offense(rec.get("OffenseCustom")), fmt_datetime(when) if when else "date not given"]
    where = clean_address(rec.get("ObfuscatedAddress"))
    place = _clean(rec.get("PlaceName"))
    if where:
        parts.append(f"in {where}")
    if place:
        parts.append(f"at {_title_street(place)}")
    area = _clean(rec.get("CharacterArea"))
    if area:
        parts.append(f"({area} area)")
    return f"{n}. {_clean(rec.get('PrimaryKey'))}: " + ", ".join(parts[:2]) + (" " + " ".join(parts[2:]) if parts[2:] else "")


def _closure_line(n: int, rec: Dict[str, Any], dates: Set[str]) -> str:
    start, end = _dt(rec.get("StartDate")), _dt(rec.get("EndDate"))
    for d in (start, end):
        if d:
            dates.add(fmt_date(d))
    street = _title_street(_clean(rec.get("StreetLocation"))) or "street not given"
    kind = _clean(rec.get("RestrictionType")) or "Restriction"
    line = f"{n}. {_clean(rec.get('PermitNumber'))}: {kind} on {street}"
    frm, to = _clean(rec.get("LocationFrom")), _clean(rec.get("LocationTo"))
    if frm and to:
        line += f" between {_title_street(frm)} and {_title_street(to)}"
    if start and end:
        line += f", {fmt_date(start)} to {fmt_date(end)}"
    elif start:
        line += f", starting {fmt_date(start)}"
    work = _clean(rec.get("WorkType"))
    if work:
        line += f" ({_sentence_case(work)})"
    return line


# ---------------------------------------------------------------- the answer
def narrate(result: Dict[str, Any], now: datetime, tool: Any = None) -> Dict[str, Any]:
    """Build the plain-English answer for one agent result."""
    status = result.get("status")
    if status in ("refused", "out_of_scope"):
        return _answer(result.get("message", ""), [], None, [])
    if result.get("error"):
        return _answer(
            "I couldn't complete that request, so I have no records to report. "
            f"What went wrong: {result['error']}", [], None, [])

    tool_name = result.get("tool")
    id_field = ID_FIELDS.get(tool_name)
    records: List[Dict[str, Any]] = result.get("records") or []
    args = result.get("arguments") or {}
    is_offense = tool_name == "query_tempe_general_offenses"
    noun = "offense" if is_offense else "permit"
    dataset = getattr(tool, "display_name", None) or ("General Offenses" if is_offense else "Street Closures")
    dataset = re.sub(r"^City of Tempe\s+", "", dataset)
    endpoint = getattr(tool, "endpoint", None)
    window = describe_window(args.get("date_range"), now)
    dates: Set[str] = set()
    for edge in re.findall(_DATE_TEXT, window or ""):
        dates.add(edge)

    lines: List[str] = []
    if result.get("relaxed"):
        lines.append("Heads up: nothing matched your exact question, so I broadened the search. "
                     "These results match the broader search, not exactly what you asked.")
    if not records:
        lines.append(f"I found 0 {noun} records in the City of Tempe {dataset} data"
                     + (f" {'active ' if not is_offense else ''}{window}" if window else "") + " matching that search.")
        lines.append("That means the City's dataset has no matching record, not necessarily that nothing happened. "
                     "Try a wider time period or a different street or area.")
        return _finish(lines, [], dates, endpoint, dataset, result, now)

    plural = noun if len(records) == 1 else noun + "s"
    lines.append(f"I found {len(records)} {plural}" + (f" {'active ' if not is_offense else ''}{window}" if window else "")
                 + f" in the City of Tempe {dataset} data.")
    if is_offense and len(records) > 1:
        counts = Counter(clean_offense(r.get("OffenseCustom")) for r in records)
        if len(counts) > 1:
            lines.append("By type: " + "; ".join(f"{c} {label.lower()}" for label, c in counts.most_common()) + ".")
    limit = args.get("result_record_count")
    if isinstance(limit, int) and len(records) >= limit:
        lines.append(f"This search was limited to {limit} records, so there may be more that are not shown.")

    line_fn = _offense_line if is_offense else _closure_line
    lines.append("")
    for i, rec in enumerate(records[:MAX_LISTED], 1):
        lines.append(line_fn(i, rec, dates))
    for rec in records[MAX_LISTED:]:  # dates of unlisted records are still part of the returned data
        _ = line_fn(0, rec, dates)
    if len(records) > MAX_LISTED:
        lines.append(f"...and {len(records) - MAX_LISTED} more in the returned records.")
    if is_offense:
        lines.append("")
        lines.append("Addresses are masked by the City to the block level, so exact house numbers are not available. "
                     "Times are Arizona time.")
    ids = [_clean(r.get(id_field)) for r in records if id_field and r.get(id_field)]
    return _finish(lines, ids, dates, endpoint, dataset, result, now)


def _finish(lines, ids, dates, endpoint, dataset, result, now) -> Dict[str, Any]:
    lines.append("")
    source = f"Source: City of Tempe Open Data, {dataset}" + (f" ({endpoint.rsplit('/query', 1)[0]})" if endpoint else "") + "."
    lines.append(source)
    text = "\n".join(lines).strip()
    problems = check_grounding(
    text,
    set(ids),
    dates,
    len(result.get("records") or []),
    records=result.get("records") or [],
)
    return _answer(text, ids, source, problems)


def _answer(text: str, ids: List[str], source: Optional[str], problems: List[str]) -> Dict[str, Any]:
    return {"text": text, "record_ids": ids, "source": source, "ungrounded": problems}


# ---------------------------------------------------------------- grounding check
def check_grounding(
    text: str,
    record_ids: Set[str],
    allowed_dates: Set[str],
    record_count: int,
    records: Optional[List[Dict[str, Any]]] = None,
) -> List[str]:
    """Return factual claims in text that are unsupported by retrieved records."""

    problems: List[str] = []

    # Existing checks: IDs, dates, and record count.
    for token in set(_ID_TEXT.findall(text)):
        if token not in record_ids:
            problems.append(f"record id {token} is not in the returned records")

    for date in set(_DATE_TEXT.findall(text)):
        if date not in allowed_dates:
            problems.append(
                f"date {date} is not in the returned records or the search window"
            )

    for match in _COUNT_TEXT.findall(text):
        if int(match) != record_count:
            problems.append(
                f"count {match} does not match the {record_count} records returned"
            )

    if not records:
        return problems

    # Collect supported textual values from the retrieved records.
    supported_streets = {
        _title_street(_clean(value))
        for rec in records
        for field in ("StreetLocation", "LocationFrom", "LocationTo")
        if (value := rec.get(field))
    }

    supported_work = {
        _sentence_case(_clean(rec.get("WorkType")))
        for rec in records
        if rec.get("WorkType")
    }

    supported_offenses = {
        clean_offense(rec.get("OffenseCustom"))
        for rec in records
        if rec.get("OffenseCustom")
    }

    # Check street/location claims.
    street_pattern = re.compile(
        r"\b(?:on|between|and)\s+"
        r"([A-Z][A-Za-z0-9 ]*?(?:Ave|Blvd|Dr|St|Rd|Ln|Pkwy|Way))\b",
        re.IGNORECASE,
    )
    for match in street_pattern.finditer(text):
        claim = _title_street(match.group(1).strip())
        if claim not in supported_streets:
            problems.append(
                f"location claim '{claim}' is not supported by the returned records"
            )

        # Check common work-type claims.
    work_pattern = re.compile(
        r"\bfor\s+([A-Za-z][A-Za-z ]+?)(?:\s+work)?[.,]",
        re.IGNORECASE,
    )
    for match in work_pattern.finditer(text):
        claim = _sentence_case(match.group(1).strip())
        if claim not in supported_work:
            problems.append(
                f"work type claim '{claim}' is not supported by the returned records"
            )

            # Check explicit offense-type claims.
    offense_pattern = re.compile(
        r"\breports?\s+(?:an?|the)\s+([^.,]+)",
        re.IGNORECASE,
    )
    for match in offense_pattern.finditer(text):
        claim = _sentence_case(match.group(1).strip())
        if claim not in supported_offenses:
            problems.append(
                f"offense claim '{claim}' is not supported by the returned records"
            )

    return problems