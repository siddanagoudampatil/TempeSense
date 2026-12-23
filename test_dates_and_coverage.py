"""
Offline tests for Phoenix date windows, tool date filters, source coverage,
and how the agent applies them. A fixed clock keeps every test deterministic.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from dates_and_coverage import (
    PHOENIX,
    CoverageStatus,
    DateWindow,
    InstantDateFilter,
    SourceCoverage,
    SpanDateFilter,
    UnsupportedDateError,
    assess_coverage,
    parse_date_window,
    read_source_coverage,
)
from offline_fakes import FakeArcGISTransport, ScriptedLLM, features_response, http_error_response
from run_municipal_agent import (
    GeneralOffensesQueryArgs,
    GeneralOffensesTool,
    MunicipalAgent,
    QueryContractError,
    RunBudget,
    RunOutcome,
    StreetClosuresQueryArgs,
    StreetClosuresTool,
    TransportResponse,
    build_default_tool_registry,
    build_query_request,
    normalize_where_clause,
)

WEDNESDAY = date(2026, 12, 16)
CLOSURES, OFFENSES = StreetClosuresTool(), GeneralOffensesTool()


def epoch_ms(day: date, hour: int = 0) -> int:
    return int(datetime(day.year, day.month, day.day, hour, tzinfo=PHOENIX).timestamp() * 1000)


# ------------------------------------------------------------------------------
# Parsing requested dates
# ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "today, saturday",
    [
        (date(2026, 12, 14), date(2026, 12, 19)),  # Monday
        (date(2026, 12, 18), date(2026, 12, 19)),  # Friday
        (date(2026, 12, 19), date(2026, 12, 19)),  # Saturday: the current weekend
        (date(2026, 12, 20), date(2026, 12, 19)),  # Sunday: still the current weekend
        (date(2026, 12, 21), date(2026, 12, 26)),  # Monday after
    ],
)
def test_this_weekend_is_the_saturday_and_sunday_of_the_current_week(today, saturday):
    window = parse_date_window("Is University Drive closed this weekend?", today)
    assert (window.first_day, window.last_day, window.phrase) == (saturday, saturday + timedelta(days=1), "this weekend")


@pytest.mark.parametrize(
    "question, first, last",
    [
        ("thefts today", WEDNESDAY, WEDNESDAY),
        ("closures from 2026-12-01 to 2026-12-07", date(2026, 12, 1), date(2026, 12, 7)),
        ("closures between 12/1/2026 and 12/7/2026", date(2026, 12, 1), date(2026, 12, 7)),
        ("closures 2026-12-01 through 2026-12-07", date(2026, 12, 1), date(2026, 12, 7)),
        ("closures 2026-12-01 - 2026-12-07", date(2026, 12, 1), date(2026, 12, 7)),
        ("thefts on 2026-12-05", date(2026, 12, 5), date(2026, 12, 5)),
        ("closures from 2026-12-31 to 2027-01-02", date(2026, 12, 31), date(2027, 1, 2)),
    ],
)
def test_supported_date_inputs_are_inclusive(question, first, last):
    window = parse_date_window(question, WEDNESDAY)
    assert (window.first_day, window.last_day) == (first, last)


def test_yesterday_is_the_phoenix_day_before_today():
    window = parse_date_window("Any offenses near ASU yesterday?", WEDNESDAY)
    assert (window.first_day, window.last_day, window.phrase) == (date(2026, 12, 15), date(2026, 12, 15), "yesterday")
    # Phoenix has no DST, so the window is always 07:00 UTC to 07:00 UTC.
    assert window.start_utc == datetime(2026, 12, 15, 7, tzinfo=timezone.utc)
    assert window.end_utc == datetime(2026, 12, 16, 7, tzinfo=timezone.utc)


@pytest.mark.parametrize("question", ["the five most recent offenses", "closures on Mill Ave", "thefts in 85281"])
def test_questions_without_dates_have_no_window(question):
    assert parse_date_window(question, WEDNESDAY) is None


@pytest.mark.parametrize(
    "question, reason",
    [
        ("thefts the day before yesterday", "not a supported date phrase"),
        ("thefts since yesterday", "not a supported date phrase"),
        ("closures tomorrow", "not a supported date phrase"),
        ("closures next weekend", "not a supported date phrase"),
        ("closures over the weekend", "not a supported date phrase"),
        ("thefts last week", "not a supported date phrase"),
        ("closures this month", "not a supported date phrase"),
        ("closures from 2026-12-07 to 2026-12-01", "ends before it starts"),
        ("thefts on 2026-02-30", "not a valid date"),
        ("closures today and this weekend", "one date range at a time"),
        ("closures on Saturday", "not a supported date phrase"),
        ("thefts last Friday", "not a supported date phrase"),
        ("Is Mill Ave closed December 5?", "write it as 2026-12-05"),
        ("Dec 5th thefts", "write it as 2026-12-05"),
        ("thefts on the 5th of December", "write it as 2026-12-05"),
        ("closures December 5, 2027", "write it as 2027-12-05"),
        ("closures Feb 30", "write it as 2026-12-16"),
        ("thefts in 2026", "from 2026-01-01 to 2026-12-31"),
        ("offenses during 2025", "from 2025-01-01 to 2025-12-31"),
        ("closures March 2026", "from 2026-03-01 to 2026-03-31"),
        ("closures in Feb", "from 2026-02-01 to 2026-02-28"),
    ],
)
def test_unsupported_or_ambiguous_dates_are_rejected(question, reason):
    with pytest.raises(UnsupportedDateError, match=reason):
        parse_date_window(question, WEDNESDAY)


@pytest.mark.parametrize(
    "question",
    [
        "Offenses at 1XXX E University Dr",
        "closures at 2026 E Apache Blvd",
        "offenses in 2026 East Apache Blvd",
        "thefts in 85281",
        "permit TCP261099",
        "record TE202367969",
        "top 10 thefts",
        "Mill Ave between 5th St and 6th St",
        "closures on Rural Rd may affect traffic",
    ],
)
def test_street_numbers_zip_codes_and_record_ids_are_not_dates(question):
    assert parse_date_window(question, WEDNESDAY) is None


# ------------------------------------------------------------------------------
# Window boundaries and tool predicates
# ------------------------------------------------------------------------------
def test_window_uses_phoenix_midnights_with_an_exclusive_end():
    window = DateWindow(date(2026, 12, 31), date(2026, 12, 31))
    assert window.start_utc == datetime(2026, 12, 31, 7, tzinfo=timezone.utc)
    assert window.end_utc == datetime(2027, 1, 1, 7, tzinfo=timezone.utc)


def test_phoenix_has_no_daylight_saving_shift():
    summer, winter = DateWindow(date(2026, 7, 1), date(2026, 7, 1)), DateWindow(date(2026, 1, 1), date(2026, 1, 1))
    assert summer.start_utc.hour == winter.start_utc.hour == 7


def test_instant_filter_matches_occurrences_within_the_inclusive_days():
    window = DateWindow(date(2026, 12, 19), date(2026, 12, 20))
    assert InstantDateFilter("OccurrenceDatetime").predicate(window) == (
        "OccurrenceDatetime >= TIMESTAMP '2026-12-19 07:00:00' AND OccurrenceDatetime < TIMESTAMP '2026-12-21 07:00:00'"
    )


def test_span_filter_matches_closures_overlapping_any_requested_day():
    window = DateWindow(date(2026, 12, 19), date(2026, 12, 20))
    assert SpanDateFilter("StartDate", "EndDate").predicate(window) == (
        "StartDate < TIMESTAMP '2026-12-21 07:00:00' AND "
        "(EndDate >= TIMESTAMP '2026-12-19 07:00:00' OR EndDate IS NULL)"
    )


@pytest.mark.parametrize(
    "start_day, end_day, overlaps",
    [
        (date(2026, 12, 15), date(2026, 12, 19), True),  # Ends on Saturday (EndDate inclusive).
        (date(2026, 12, 20), date(2026, 12, 30), True),  # Starts on Sunday.
        (date(2026, 12, 15), date(2026, 12, 18), False),  # Ends Friday.
        (date(2026, 12, 21), date(2026, 12, 22), False),  # Starts Monday.
    ],
)
def test_span_boundaries_for_closures_stored_as_phoenix_midnights(start_day, end_day, overlaps):
    # The layer stores StartDate/EndDate as Phoenix midnight; mirror the predicate's comparisons.
    window = DateWindow(date(2026, 12, 19), date(2026, 12, 20))
    start, end = (DateWindow(day, day).start_utc for day in (start_day, end_day))
    assert (start < window.end_utc and end >= window.start_utc) is overlaps


# ------------------------------------------------------------------------------
# Request boundary with dates
# ------------------------------------------------------------------------------
WEEKEND = DateWindow(date(2026, 12, 19), date(2026, 12, 20), "this weekend")


def test_timestamp_literals_are_part_of_the_validated_grammar():
    where = "occurrencedatetime >= timestamp '2026-12-19 07:00:00'"
    assert normalize_where_clause(where, OFFENSES.output_fields) == (
        "OccurrenceDatetime >= TIMESTAMP '2026-12-19 07:00:00'"
    )


@pytest.mark.parametrize(
    "where",
    [
        "OccurrenceDatetime >= TIMESTAMP '2026-12-19'",
        "OccurrenceDatetime >= TIMESTAMP '2026-13-01 00:00:00'",
        "OccurrenceDatetime >= TIMESTAMP 1797058800000",
        "PlaceName LIKE TIMESTAMP '2026-12-19 07:00:00'",
    ],
)
def test_malformed_timestamps_are_rejected(where):
    with pytest.raises(QueryContractError):
        normalize_where_clause(where, OFFENSES.output_fields)


def test_date_predicate_is_anded_onto_the_filter_and_validated():
    request = build_query_request(
        CLOSURES, StreetClosuresQueryArgs(where="StreetLocation LIKE '%MILL%' OR StreetLocation LIKE '%ASH%'"), WEEKEND
    )
    assert request.filter_where == "StreetLocation LIKE '%MILL%' OR StreetLocation LIKE '%ASH%'"
    assert request.where.startswith("(StreetLocation LIKE '%MILL%' OR StreetLocation LIKE '%ASH%') AND StartDate <")
    assert request.params["where"] == request.where


def test_match_all_filter_sends_only_the_date_predicate():
    request = build_query_request(OFFENSES, GeneralOffensesQueryArgs(where="1=1"), WEEKEND)
    assert request.where == InstantDateFilter("OccurrenceDatetime").predicate(WEEKEND)


@pytest.mark.parametrize("where", ["StartDate > 0", "EndDate IS NULL", "startdate < TIMESTAMP '2030-01-01 00:00:00'"])
def test_llm_filters_may_not_touch_date_fields_when_dates_are_requested(where):
    with pytest.raises(QueryContractError, match="dates are filtered automatically"):
        build_query_request(CLOSURES, StreetClosuresQueryArgs(where=where), WEEKEND)
    build_query_request(CLOSURES, StreetClosuresQueryArgs(where=where))  # Allowed without a window.


def test_tool_without_a_date_field_cannot_take_a_window():
    class UndatedTool(GeneralOffensesTool):
        date_filter = None

    with pytest.raises(QueryContractError, match="no date field"):
        build_query_request(UndatedTool(), GeneralOffensesQueryArgs(), WEEKEND)


# ------------------------------------------------------------------------------
# Reading and assessing coverage
# ------------------------------------------------------------------------------
TIME_ENABLED = {
    "editingInfo": {"dataLastEditDate": epoch_ms(date(2026, 12, 15), 8)},
    "timeInfo": {"timeExtent": [epoch_ms(date(2025, 1, 1)), epoch_ms(date(2026, 12, 12), 23)]},
}


def test_a_generic_time_extent_is_only_a_reported_span():
    coverage = read_source_coverage(TIME_ENABLED)
    assert (coverage.reported_from, coverage.reported_through) == (date(2025, 1, 1), date(2026, 12, 12))
    assert coverage.confirmed is False
    assert coverage.last_edit == datetime(2026, 12, 15, 8, tzinfo=PHOENIX)


def test_a_time_extent_is_confirmed_coverage_only_when_the_tool_says_so():
    assert read_source_coverage(TIME_ENABLED, time_extent_confirms_coverage=True).confirmed is True


@pytest.mark.parametrize(
    "metadata",
    [
        {"editingInfo": {"dataLastEditDate": epoch_ms(date(2026, 12, 15))}},
        {"timeInfo": None},
        {"timeInfo": {"timeExtent": "not a list"}},
        {"timeInfo": {"timeExtent": [None, None]}},
        {"timeInfo": {"timeExtent": [True, "x"]}},
    ],
)
def test_edit_times_and_malformed_extents_never_become_coverage(metadata):
    coverage = read_source_coverage(metadata, time_extent_confirms_coverage=True)
    assert (coverage.reported_from, coverage.reported_through, coverage.confirmed) == (None, None, False)


def coverage(first=None, last=None, confirmed=True, **extra):
    return SourceCoverage(reported_from=first, reported_through=last, confirmed=confirmed, **extra)


@pytest.mark.parametrize(
    "first, last, status",
    [
        (date(2026, 12, 19), date(2026, 12, 20), CoverageStatus.CONFIRMED),  # Exact edges are covered.
        (date(2025, 1, 1), date(2026, 12, 18), CoverageStatus.OUTSIDE),  # Ends the day before.
        (date(2026, 12, 21), date(2027, 1, 1), CoverageStatus.OUTSIDE),  # Starts the day after.
        (date(2025, 1, 1), date(2026, 12, 19), CoverageStatus.PARTIAL),  # Covers Saturday only.
        (date(2026, 12, 20), date(2027, 1, 1), CoverageStatus.PARTIAL),  # Covers Sunday only.
        (date(2025, 1, 1), None, CoverageStatus.UNCONFIRMED),  # No stated end.
        (None, date(2026, 12, 18), CoverageStatus.OUTSIDE),  # A known end alone settles it.
    ],
)
def test_confirmed_coverage_status_at_the_boundaries(first, last, status):
    assert assess_coverage(coverage(first, last), WEEKEND).status == status


@pytest.mark.parametrize(
    "first, last, relation",
    [
        (date(2025, 1, 1), date(2027, 1, 1), "which includes the requested dates"),
        (date(2025, 1, 1), date(2026, 12, 18), "which does not include the requested dates"),
        (date(2025, 1, 1), date(2026, 12, 19), "which may not include every requested date"),
    ],
)
def test_a_reported_span_is_never_more_than_unconfirmed(first, last, relation):
    assessment = assess_coverage(coverage(first, last, confirmed=False), WEEKEND)
    assert assessment.status == CoverageStatus.UNCONFIRMED
    assert relation in assessment.summary
    assert "a reported span does not confirm coverage" in assessment.summary
    assert assessment.unconfirmed_days == "2026-12-19 to 2026-12-20"


def test_partial_coverage_names_the_covered_and_unconfirmed_days():
    assessment = assess_coverage(coverage(date(2025, 1, 1), date(2026, 12, 19)), WEEKEND)
    assert "2026-12-19 is covered, but coverage for 2026-12-20 is unconfirmed" in assessment.summary
    assert assessment.unconfirmed_days == "2026-12-20"


def test_a_recent_edit_does_not_establish_coverage():
    assessment = assess_coverage(
        coverage(confirmed=False, last_edit=datetime(2026, 12, 21, 9, tzinfo=PHOENIX)), WEEKEND
    )
    assert assessment.status == CoverageStatus.UNCONFIRMED
    assert "does not confirm which dates it covers" in assessment.summary
    assert "an edit time does not establish coverage" in assessment.summary


def test_unavailable_metadata_leaves_coverage_unconfirmed():
    assessment = assess_coverage(SourceCoverage(unavailable_reason="ArcGIS returned HTTP 503"), WEEKEND)
    assert assessment.status == CoverageStatus.UNCONFIRMED
    assert "Coverage metadata is unavailable (ArcGIS returned HTTP 503)" in assessment.summary


def test_result_fields_separate_the_reported_span_from_confirmed_coverage():
    reported = assess_coverage(coverage(date(2025, 1, 1), date(2027, 1, 1), confirmed=False), WEEKEND).as_dict()
    confirmed = assess_coverage(coverage(date(2025, 1, 1), date(2027, 1, 1)), WEEKEND).as_dict()
    assert (reported["reported_through"], reported["confirmed_through"]) == ("2027-01-01", None)
    assert (confirmed["reported_through"], confirmed["confirmed_through"]) == ("2027-01-01", "2027-01-01")


# ------------------------------------------------------------------------------
# Agent behavior with dates
# ------------------------------------------------------------------------------
METADATA = TransportResponse(
    status_code=200,
    payload={"timeInfo": {"timeExtent": [epoch_ms(date(2025, 1, 1)), epoch_ms(date(2027, 1, 31))]}},
)


# A generic time extent that ends before the requested weekend.
SPAN_ENDS_BEFORE_WEEKEND = TransportResponse(
    status_code=200,
    payload={"timeInfo": {"timeExtent": [epoch_ms(date(2025, 1, 1)), epoch_ms(date(2026, 12, 12))]}},
)


def run_dated(
    llm_replies,
    transport_replies,
    query,
    now=datetime(2026, 12, 16, 10, tzinfo=PHOENIX),
    confirms_coverage=False,
    **limits,
):
    transport = FakeArcGISTransport(transport_replies)
    registry = build_default_tool_registry()
    for tool in registry.list_tools():
        tool.time_extent_confirms_coverage = confirms_coverage
    agent = MunicipalAgent(
        llm=ScriptedLLM(llm_replies),
        registry=registry,
        transport=transport,
        budget_factory=lambda: RunBudget(**limits),
        clock=lambda: now,
    )
    return agent.run(query, explicit_tool_name="query_tempe_street_closures"), transport


def test_unsupported_date_stops_before_any_request():
    result, transport = run_dated([], [], "Is Mill Ave closed next weekend?")
    assert result["outcome"] == RunOutcome.UNSUPPORTED_DATE
    assert "'next weekend' is not a supported date phrase" in result["detail"]
    assert transport.sent == [] and result["llm_calls"] == 0


@pytest.mark.parametrize(
    "question, example",
    [
        ("Is Mill Ave closed December 5?", "write it as 2026-12-05"),
        ("Closures on Mill in 2026", "from 2026-01-01 to 2026-12-31"),
    ],
)
def test_unsupported_date_formats_send_no_arcgis_request(question, example):
    result, transport = run_dated([], [], question)
    assert result["outcome"] == RunOutcome.UNSUPPORTED_DATE
    assert example in result["detail"]
    assert transport.sent == [] and result["arcgis_requests"] == 0 and result["llm_calls"] == 0


@pytest.mark.parametrize("question", ["Closures at 2026 E Apache Blvd", "Closures on Mill in 85281"])
def test_numeric_questions_still_query_records(question):
    result, transport = run_dated([{"where": "1=1"}], [features_response({"PermitNumber": "SYN-TCP-09"})], question)
    assert result["outcome"] == RunOutcome.SUCCESS and result["date_window"] is None
    assert len(transport.sent) == 1


def test_confirmed_coverage_outside_the_dates_skips_the_records_query():
    result, transport = run_dated(
        [], [SPAN_ENDS_BEFORE_WEEKEND], "Is Mill Ave closed this weekend?", confirms_coverage=True
    )
    assert result["outcome"] == RunOutcome.OUTSIDE_COVERAGE
    assert "cannot answer for this weekend" in result["detail"]
    assert len(transport.sent) == 1 and result["llm_calls"] == 0


def test_a_reported_span_outside_the_dates_still_queries_and_reports_unconfirmed():
    result, transport = run_dated(
        [{"where": "StreetLocation LIKE '%MILL%'"}, {"where": "1=1"}],
        [SPAN_ENDS_BEFORE_WEEKEND, features_response(), features_response()],
        "Is Mill Ave closed this weekend?",
    )
    assert result["outcome"] == RunOutcome.NO_RESULTS
    assert result["coverage"]["status"] == CoverageStatus.UNCONFIRMED
    assert result["detail"].startswith("The feed returned no matching records for this weekend")
    assert "Coverage for 2026-12-19 to 2026-12-20 is unconfirmed" in result["detail"]
    assert "No matching records were found" not in result["detail"]
    assert len(transport.sent) == 3


def test_today_comes_from_the_injected_clock_in_phoenix_time():
    # 03:00 UTC on Dec 17 is still Dec 16 in Phoenix.
    result, transport = run_dated(
        [{"where": "1=1"}],
        [METADATA, features_response({"PermitNumber": "SYN-TCP-09"})],
        "Any closures today?",
        now=datetime(2026, 12, 17, 3, tzinfo=timezone.utc),
    )
    assert result["date_window"] == {"phrase": "today", "first_day": "2026-12-16", "last_day": "2026-12-16"}
    assert "TIMESTAMP '2026-12-17 07:00:00'" in transport.requests[1].where


def test_metadata_request_counts_toward_the_arcgis_budget():
    result, transport = run_dated([{"where": "1=1"}], [METADATA], "Any closures today?", max_arcgis_requests=1)
    assert result["outcome"] == RunOutcome.BUDGET_EXHAUSTED
    assert result["arcgis_requests"] == 1 and len(transport.sent) == 1


def test_relaxation_that_tries_to_change_the_dates_is_rejected_and_the_empty_result_kept():
    result, transport = run_dated(
        [{"where": "StreetLocation LIKE '%MILL%'"}, {"where": "StartDate > 0"}],
        [METADATA, features_response()],
        "Is Mill Ave closed this weekend?",
    )
    assert result["outcome"] == RunOutcome.NO_RESULTS
    assert "dates are filtered automatically" in result["detail"]
    assert len(transport.sent) == 2


def test_undated_questions_make_no_metadata_request():
    result, transport = run_dated([{"where": "1=1"}], [features_response({"PermitNumber": "SYN-TCP-09"})], "Closures on Mill")
    assert result["date_window"] is None and result["coverage"] is None
    assert [r.endpoint.endswith("/query") for r in transport.requests] == [True]


def test_metadata_failure_does_not_stop_the_dated_query():
    result, _ = run_dated(
        [{"where": "1=1"}], [http_error_response(502), features_response({"PermitNumber": "SYN-TCP-09"})], "Closures today"
    )
    assert result["outcome"] == RunOutcome.SUCCESS
    assert result["coverage"]["status"] == CoverageStatus.UNCONFIRMED
    assert result["coverage"]["metadata_unavailable"] == "ArcGIS returned HTTP 502"
