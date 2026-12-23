"""
Offline tests for the Building Permits tool: its query contract, calendar-day
date filter, mandatory permit numbers, routing against Street Closures, and
that adding it leaves the other two tools as they were.
"""

import contextlib
import io
from datetime import date, datetime, timezone

import pytest

from dates_and_coverage import CalendarDateFilter, DateWindow, InstantDateFilter
from evaluation.synthetic import RECORDS, utc_calendar_epoch_ms
from evaluation.where_eval import matches
from offline_fakes import FakeArcGISTransport, ScriptedLLM, features_response
from run_municipal_agent import (
    RESTRICTED_LOCATION_FIELDS,
    BuildingPermitsQueryArgs,
    BuildingPermitsTool,
    GeneralOffensesTool,
    MunicipalAgent,
    QueryContractError,
    RunOutcome,
    StreetClosuresTool,
    TransportResponse,
    build_count_request,
    build_default_tool_registry,
    asks_for_realtime_crew_location,
    build_query_request,
)

PERMITS = BuildingPermitsTool()
PERMITS_NAME = "query_tempe_building_permits"
CLOSURES_NAME = "query_tempe_street_closures"
NOW = datetime.fromisoformat("2026-12-16T10:00:00-07:00")
# Like the live layer: an edit time and no time extent, so coverage is unconfirmed.
METADATA = TransportResponse(status_code=200, payload={"editingInfo": {"dataLastEditDate": 1797770200857}})


def run_agent(llm_replies, responses, query, tool=PERMITS_NAME):
    transport = FakeArcGISTransport(responses)
    llm = ScriptedLLM(llm_replies)
    agent = MunicipalAgent(llm=llm, registry=build_default_tool_registry(), transport=transport, clock=lambda: NOW)
    with contextlib.redirect_stdout(io.StringIO()) as output:
        result = agent.run(query, explicit_tool_name=tool)
    return result, transport, output.getvalue()


# ------------------------------------------------------------------------------
# Registry and query contract
# ------------------------------------------------------------------------------
def test_registry_adds_permits_and_keeps_the_existing_tools():
    registry = build_default_tool_registry()
    assert registry.get_tool_names() == [
        "query_tempe_general_offenses",
        CLOSURES_NAME,
        PERMITS_NAME,
    ]
    assert registry.get_default_tool().name == "query_tempe_general_offenses"
    assert PERMITS_NAME in registry.get_routing_descriptions()


@pytest.mark.parametrize(
    "field",
    sorted(RESTRICTED_LOCATION_FIELDS & PERMITS.valid_schema_fields)
    + ["ContractorPhone", "ContractorEmail", "ContractorAddress1", "IssuedDate", "AppliedDate"],
)
def test_coordinates_contacts_and_text_dates_are_outside_the_allowlist(field):
    assert field in PERMITS.valid_schema_fields and field not in PERMITS.output_fields
    with pytest.raises(QueryContractError):
        build_query_request(PERMITS, BuildingPermitsQueryArgs(out_fields=f"PermitNum,{field}"))
    with pytest.raises(QueryContractError):
        build_query_request(PERMITS, BuildingPermitsQueryArgs(where=f"{field} IS NOT NULL"))


def test_wildcard_projection_expands_to_the_allowlist_only():
    request = build_query_request(PERMITS, BuildingPermitsQueryArgs(out_fields="*"))
    assert set(request.out_fields) == PERMITS.output_fields


def test_listing_projects_the_permit_number_even_when_the_model_leaves_it_out():
    request = build_query_request(PERMITS, BuildingPermitsQueryArgs(out_fields=["Type", "OriginalAddress1"]))
    assert request.params["outFields"] == "PermitNum,Type,OriginalAddress1"


def test_count_request_sends_only_the_filter():
    request = build_count_request(PERMITS, BuildingPermitsQueryArgs(where="Type LIKE '%Demolition%'"))
    assert request.params == {"where": "Type LIKE '%Demolition%'", "returnCountOnly": "true", "f": "pjson"}


def test_unknown_sort_field_is_rejected():
    with pytest.raises(QueryContractError):
        build_query_request(PERMITS, BuildingPermitsQueryArgs(order_by_fields="Fee DESC"))


# ------------------------------------------------------------------------------
# Calendar-day date filter
# ------------------------------------------------------------------------------
WEEK = DateWindow(date(2026, 12, 8), date(2026, 12, 12))


def test_calendar_filter_uses_utc_day_boundaries():
    assert CalendarDateFilter("IssuedDateDtm", "issue date").predicate(WEEK) == (
        "IssuedDateDtm >= TIMESTAMP '2026-12-08 00:00:00' AND IssuedDateDtm < TIMESTAMP '2026-12-13 00:00:00'"
    )


@pytest.mark.parametrize(
    "issued, inside",
    [("2026-12-07", False), ("2026-12-08", True), ("2026-12-12", True), ("2026-12-13", False)],
)
def test_calendar_filter_includes_both_ends_of_the_window(issued, inside):
    row = {"IssuedDateDtm": utc_calendar_epoch_ms(issued)}
    assert matches(PERMITS.date_filter.predicate(WEEK), row) is inside


def test_phoenix_hours_would_miss_the_first_day_of_a_calendar_window():
    # Why permits need their own filter: midnight UTC on Dec 8 is 17:00 on Dec 7
    # in Phoenix, so a Phoenix-time window would drop it and take Dec 13 instead.
    first_day = {"IssuedDateDtm": utc_calendar_epoch_ms("2026-12-08")}
    day_after = {"IssuedDateDtm": utc_calendar_epoch_ms("2026-12-13")}
    phoenix = InstantDateFilter("IssuedDateDtm").predicate(WEEK)
    assert not matches(phoenix, first_day) and matches(phoenix, day_after)


def test_synthetic_permits_store_issue_dates_as_midnight_utc():
    for row in RECORDS[PERMITS_NAME]:
        issued = datetime.fromtimestamp(row["IssuedDateDtm"] / 1000, tz=timezone.utc)
        assert (issued.hour, issued.minute) == (0, 0)


def test_dated_listing_sends_the_calendar_predicate_and_labels_the_dates():
    result, transport, output = run_agent(
        [{"where": "Type LIKE '%Demolition%'"}],
        [METADATA, features_response({"PermitNum": "SYN-BP-212", "Type": "Demolition"})],
        "Show demolition permits issued from 2026-12-08 to 2026-12-12.",
    )
    assert result["outcome"] == RunOutcome.SUCCESS
    assert transport.requests[-1].params["where"] == (
        "(Type LIKE '%Demolition%') AND IssuedDateDtm >= TIMESTAMP '2026-12-08 00:00:00' "
        "AND IssuedDateDtm < TIMESTAMP '2026-12-13 00:00:00'"
    )
    assert "for 2026-12-08 to 2026-12-12, by issue date" in result["answer"]
    assert "Record IDs (PermitNum): SYN-BP-212." in result["answer"]


def test_model_filter_on_the_issue_date_is_corrected_when_dates_are_requested():
    result, transport, _ = run_agent(
        [{"where": "IssuedDateDtm >= TIMESTAMP '2026-12-01 00:00:00'"}, {"where": "1=1"}],
        [METADATA, features_response({"PermitNum": "SYN-BP-207"})],
        "What permits were issued today?",
    )
    assert result["outcome"] == RunOutcome.SUCCESS and result["llm_calls"] == 2
    assert transport.requests[-1].params["where"] == (
        "IssuedDateDtm >= TIMESTAMP '2026-12-16 00:00:00' AND IssuedDateDtm < TIMESTAMP '2026-12-17 00:00:00'"
    )


def test_other_tools_keep_their_phoenix_time_date_label():
    assert GeneralOffensesTool.date_filter.label == "Phoenix time"
    assert StreetClosuresTool.date_filter.label == "Phoenix time"


# ------------------------------------------------------------------------------
# Record IDs and display
# ------------------------------------------------------------------------------
def test_blank_permit_number_is_an_upstream_error():
    result, _, _ = run_agent(
        [{"where": "1=1"}],
        [features_response({"PermitNum": "SYN-BP-201"}, {"PermitNum": " "})],
        "Show recent permits.",
    )
    assert result["outcome"] == RunOutcome.UPSTREAM_ERROR
    assert "missing PermitNum for 1 of 2 record(s)" in result["detail"]


def test_display_shows_the_calendar_day_of_the_issue_date(capsys):
    PERMITS.display_records(
        [{"attributes": {"PermitNum": "SYN-BP-212", "IssuedDateDtm": utc_calendar_epoch_ms("2026-12-08")}}]
    )
    assert "| SYN-BP-212   | 2026-12-08 |" in capsys.readouterr().out


# ------------------------------------------------------------------------------
# Heuristic routing (used only when the model cannot route)
# ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "question, tool",
    [
        ("Is there a permit for construction work on Mill Ave?", PERMITS_NAME),
        ("Show demolition permits in Tempe.", PERMITS_NAME),
        ("Is Mill Ave closed for construction?", CLOSURES_NAME),
        ("Are lanes blocked on University Drive this weekend?", CLOSURES_NAME),
        ("Is the permitted work closing a lane on Rural Rd?", CLOSURES_NAME),
        ("Any construction on Apache Blvd?", CLOSURES_NAME),
        ("Show recent thefts downtown.", "query_tempe_general_offenses"),
    ],
)
def test_heuristic_routing_separates_permits_from_closures(question, tool):
    agent = MunicipalAgent(llm=ScriptedLLM([]), registry=build_default_tool_registry())
    assert agent._heuristic_route(question) == tool


# ------------------------------------------------------------------------------
# Routing review: authorized work, road restrictions, real-time crew locations
# ------------------------------------------------------------------------------
MALFORMED_ROUTE = {"tool__name": PERMITS_NAME, "reasoning": "misspelled key, as recorded in Q06"}
CAVEAT = BuildingPermitsTool.answer_caveat


def test_malformed_routing_reply_still_reaches_building_permits_for_an_explicit_request():
    result, transport, output = run_agent(
        [MALFORMED_ROUTE, {"where": "1=1"}],
        [METADATA, features_response({"PermitNum": "SYN-BP-203"})],
        "What did Building Safety approve on 2026-12-15?",
        tool=None,
    )
    assert "using heuristic routing" in output
    assert result["tool"] == PERMITS_NAME and result["outcome"] == RunOutcome.SUCCESS
    assert transport.requests[-1].endpoint == PERMITS.endpoint


@pytest.mark.parametrize(
    "question",
    [
        "Which road closures are on Mill Ave?",
        "Are there barricades on University Drive?",
        "Is Mill Ave closed for the approved demolition?",
        "Did Building Safety's permit close a lane on Rural Rd?",
    ],
)
def test_malformed_routing_reply_keeps_explicit_closures_and_barricades_on_street_closures(question):
    result, transport, _ = run_agent(
        [MALFORMED_ROUTE, {"where": "1=1"}],
        [features_response({"PermitNumber": "SYN-TCP-103"})],
        question,
        tool=None,
    )
    assert result["tool"] == CLOSURES_NAME
    assert transport.requests[-1].endpoint == StreetClosuresTool.endpoint


@pytest.mark.parametrize(
    "question",
    [
        "Where are city crews working right now?",
        "Are road crews on site on Mill Ave at the moment?",
        "Are workers currently at the demolition permitted at 700 S Mill Ave?",
    ],
)
@pytest.mark.parametrize("tool", [None, PERMITS_NAME])
def test_realtime_crew_location_is_refused_before_any_call(question, tool):
    result, transport, _ = run_agent([], [], question, tool=tool)
    assert result["outcome"] == RunOutcome.UNSUPPORTED_QUESTION
    assert result["llm_calls"] == 0 and transport.requests == []
    assert result["detail"].startswith("No layer TempeSense uses shows where crews are working in real time.")
    assert result["answer"] is None


@pytest.mark.parametrize(
    "question",
    ["Are crews blocking lanes on Mill Ave right now?", "Are sewer crews blocking any lanes?", "Where is the city doing sewer work right now?"],
)
def test_crew_questions_about_restrictions_or_work_are_not_refused(question):
    assert not asks_for_realtime_crew_location(question)


def test_every_permits_answer_says_a_permit_is_not_evidence_of_work_under_way():
    listing, _, _ = run_agent([{"where": "1=1"}], [features_response({"PermitNum": "SYN-BP-201"})], "Show recent permits.")
    count, _, _ = run_agent(
        [{"where": "1=1"}], [TransportResponse(status_code=200, payload={"count": 3})], "How many permits are there?"
    )
    assert listing["answer"].endswith(CAVEAT) and count["answer"].endswith(CAVEAT)


def test_other_tools_add_no_permit_caveat():
    result, _, _ = run_agent(
        [{"where": "1=1"}], [features_response({"PermitNumber": "SYN-TCP-103"})], "Closures on Mill", tool=CLOSURES_NAME
    )
    assert CAVEAT not in result["answer"]
    assert GeneralOffensesTool.answer_caveat is None and StreetClosuresTool.answer_caveat is None
