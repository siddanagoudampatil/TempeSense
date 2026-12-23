"""
Offline tests for exact counts (returnCountOnly) and for answers rendered only
from the validated request and the ArcGIS response.
"""

from datetime import date

import pytest

from dates_and_coverage import CoverageAssessment, CoverageStatus, DateWindow, SourceCoverage
from offline_fakes import (
    FakeArcGISTransport,
    ScriptedLLM,
    arcgis_error_response,
    features_response,
    http_error_response,
)
from run_municipal_agent import (
    ArcGISCountRequest,
    ArcGISCountResponse,
    ArcGISQueryRequest,
    ArcGISResponse,
    GeneralOffensesQueryArgs,
    GeneralOffensesTool,
    MunicipalAgent,
    QueryContractError,
    RunBudget,
    RunOutcome,
    StreetClosuresQueryArgs,
    StreetClosuresTool,
    TransportResponse,
    build_count_request,
    build_query_request,
    grounded_answer,
    grouped_count_phrase,
    is_count_question,
)

OFFENSES, CLOSURES = GeneralOffensesTool(), StreetClosuresTool()
THEFT = "CharacterArea LIKE '%DT%' AND OffenseCustom LIKE '%THEFT%'"
WEEKEND = DateWindow(date(2026, 12, 19), date(2026, 12, 20), "this weekend")


def count_response(count):
    return TransportResponse(status_code=200, payload={"count": count})


def run_agent(llm_replies, transport_replies, query, tool=OFFENSES.name, **budget_limits):
    llm = ScriptedLLM(llm_replies)
    transport = FakeArcGISTransport(transport_replies)
    agent = MunicipalAgent(llm=llm, transport=transport, budget_factory=lambda: RunBudget(**budget_limits))
    result = agent.run(query, explicit_tool_name=tool)
    assert (result["llm_calls"], result["arcgis_requests"]) == (len(llm.calls), len(transport.sent))
    return result, llm, transport


# ------------------------------------------------------------------------------
# Which questions are counts
# ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "question",
    [
        "How many thefts were reported downtown?",
        "how many street closures are on Mill Ave this weekend",
        "What is the total number of burglaries in 85281?",
        "Count the closures on University Drive",
        "number of offenses at Tempe Marketplace",
        "Give me a count of assaults in the Apache area.",
        "Tally up the drug offenses in South Tempe.",
        "What's the crime total for the Kiwanis area?",
        "What is the total for closures on Mill Ave?",
    ],
)
def test_clear_how_many_questions_are_counts(question):
    assert is_count_question(question)


@pytest.mark.parametrize(
    "question",
    [
        "Show the five most recent thefts downtown",
        "Is University Drive closed this weekend?",
        "Are there a number of closures on Mill Ave?",
        "Show closures on each of these streets: Mill Ave, Rural Rd",
        "List thefts by month",
        "Show me the total closure on University Dr",
        "Is there a total closure of Mill Ave?",
        "Break down the closures on Mill Ave",
        "Show permit numbers by street",
    ],
)
def test_listings_are_neither_counts_nor_grouped_counts(question):
    assert not is_count_question(question)
    assert grouped_count_phrase(question) is None


@pytest.mark.parametrize(
    "question, phrase",
    [
        ("How many closures per street?", "per street"),
        ("How many offenses by month?", "by month"),
        ("Count closures for each street", "for each street"),
        ("How many thefts each day this weekend?", "each day"),
        ("How many offenses grouped by beat?", "grouped by beat"),
        ("How many closures on each street?", "each street"),
        ("How many closures are on each of these streets: Mill Ave, Rural Rd?", "each of"),
        ("Break down theft counts by area.", "Break down"),
        ("Give me the totals for each street", "for each street"),
    ],
)
def test_grouped_count_questions_are_recognized_and_not_counted(question, phrase):
    assert grouped_count_phrase(question) == phrase
    assert not is_count_question(question)


@pytest.mark.parametrize(
    "question, total",
    [
        ("How many closures per street?", "How many closures?"),
        ("How many offenses by month?", "How many offenses?"),
        ("How many closures per street this weekend?", "How many closures this weekend?"),
    ],
)
def test_grouped_counts_are_refused_before_any_request_with_an_explicit_tool(question, total):
    result, llm, transport = run_agent([], [], question, tool=CLOSURES.name)
    assert result["outcome"] == RunOutcome.UNSUPPORTED_QUESTION
    assert result["mode"] == "grouped_count" and result["count"] is None and result["answer"] is None
    assert llm.calls == [] and transport.sent == []
    assert f'Ask for one total instead, such as "{total}", or ask for a listing of the records.' in result["detail"]


def test_grouped_count_suggests_no_total_question_that_would_not_run_as_a_count():
    result, _, _ = run_agent([], [], "Show me crime counts for every neighborhood.", tool=OFFENSES.name)
    assert result["outcome"] == RunOutcome.UNSUPPORTED_QUESTION
    assert "such as" not in result["detail"]
    assert "Ask for one total instead, or ask for a listing of the records." in result["detail"]


@pytest.mark.parametrize(
    "question",
    [
        "How many closures per street?",
        "How many closures on each street?",
        "How many offenses by month?",
        "Break down theft counts by area.",
    ],
)
def test_grouped_counts_are_refused_before_routing(question):
    # No --tool: the scripted LLM has no replies, so a routing call would fail the test.
    result, llm, transport = run_agent([], [], question, tool=None)
    assert result["outcome"] == RunOutcome.UNSUPPORTED_QUESTION
    assert (result["llm_calls"], result["arcgis_requests"]) == (0, 0)
    assert llm.calls == [] and transport.sent == []
    assert result["tool"] is None and result["mode"] == "grouped_count"


@pytest.mark.parametrize(
    "question",
    [
        "How many thefts in total across the Downtown and Riverside neighborhoods?",
        "How many thefts in total across each of these neighborhoods: Downtown, Riverside?",
        "What is the combined number of thefts in every downtown neighborhood?",
        "How many offenses overall in each of the three downtown neighborhoods?",
        "Give me a count of thefts across the Apache and Alameda areas combined.",
        "Tally up all thefts across Apache and Alameda in total.",
    ],
)
def test_explicit_totals_across_neighborhoods_stay_one_count(question):
    assert grouped_count_phrase(question) is None
    assert is_count_question(question)
    result, _, transport = run_agent([{"where": "CharacterArea LIKE '%DT%'"}], [count_response(42)], question)
    assert (result["outcome"], result["mode"], result["count"]) == (RunOutcome.SUCCESS, "count", 42)
    assert isinstance(transport.requests[0], ArcGISCountRequest)


def test_listing_across_named_streets_still_runs():
    result, _, transport = run_agent(
        [{"where": "StreetLocation LIKE '%MILL%' OR StreetLocation LIKE '%RURAL%'"}],
        [features_response({"PermitNumber": "SYN-TCP-1"}, {"PermitNumber": "SYN-TCP-2"})],
        "Show closures on each of these streets: Mill Ave, Rural Rd",
        tool=CLOSURES.name,
    )
    assert (result["outcome"], result["mode"], result["record_count"]) == (RunOutcome.SUCCESS, "list", 2)
    assert isinstance(transport.requests[0], ArcGISQueryRequest)
    assert "Record IDs (PermitNumber): SYN-TCP-1, SYN-TCP-2." in result["answer"]


# ------------------------------------------------------------------------------
# The count request boundary
# ------------------------------------------------------------------------------
def test_count_request_sends_only_the_filter_and_count_flag():
    request = build_count_request(OFFENSES, GeneralOffensesQueryArgs(where=THEFT))
    assert request.params == {"where": THEFT, "returnCountOnly": "true", "f": "pjson"}


def test_count_and_listing_send_the_same_validated_filter_and_dates():
    args = StreetClosuresQueryArgs(where="streetlocation like '%UNIVERSITY%'")
    count = build_count_request(CLOSURES, args, WEEKEND)
    listing = build_query_request(CLOSURES, args, WEEKEND)
    assert count.where == listing.where
    assert "StartDate < TIMESTAMP '2026-12-21 07:00:00'" in count.where


def test_listing_only_arguments_are_not_sent_or_checked_for_counts():
    args = GeneralOffensesQueryArgs.model_construct(
        where=THEFT, out_fields="Latitude", order_by_fields="Longitude DESC", result_record_count=500
    )
    with pytest.raises(QueryContractError):
        build_query_request(OFFENSES, args)
    assert build_count_request(OFFENSES, args).params["where"] == THEFT


def test_count_run_ignores_out_of_range_listing_arguments_from_the_model():
    # The model may still send listing values for a count; they must not cost a correction call.
    reply = {"where": THEFT, "result_record_count": 1000, "out_fields": "Latitude", "order_by_fields": "Longitude DESC"}
    result, llm, transport = run_agent([reply], [count_response(7)], "How many thefts were reported downtown?")
    assert (result["outcome"], result["count"], result["llm_calls"]) == (RunOutcome.SUCCESS, 7, 1)
    assert transport.requests[0].params["where"] == THEFT


def test_count_run_still_corrects_an_invalid_where_clause():
    replies = [{"where": "Latitude > 33", "result_record_count": 1000}, {"where": THEFT}]
    result, _, transport = run_agent(replies, [count_response(3)], "How many thefts were reported downtown?")
    assert (result["outcome"], result["count"], result["llm_calls"]) == (RunOutcome.SUCCESS, 3, 2)
    assert len(transport.requests) == 1


@pytest.mark.parametrize("where", ["Latitude > 33", "City = 'Tempe'", "1=1; DROP TABLE x"])
def test_count_filters_pass_the_same_validation(where):
    with pytest.raises(QueryContractError):
        build_count_request(OFFENSES, GeneralOffensesQueryArgs(where=where))


def test_count_filters_may_not_touch_date_fields_when_dates_are_requested():
    with pytest.raises(QueryContractError, match="dates are filtered automatically"):
        build_count_request(CLOSURES, StreetClosuresQueryArgs(where="EndDate IS NULL"), WEEKEND)


# ------------------------------------------------------------------------------
# Count runs
# ------------------------------------------------------------------------------
def test_count_run_reports_the_source_count_and_lists_nothing():
    result, _, transport = run_agent([{"where": THEFT}], [count_response(137)], "How many thefts downtown?")
    assert (result["outcome"], result["mode"], result["count"]) == (RunOutcome.SUCCESS, "count", 137)
    assert (result["record_count"], result["records"]) == (0, [])
    assert isinstance(transport.requests[0], ArcGISCountRequest)
    assert result["arguments"] == {"where": THEFT, "return_count_only": True}


def test_listing_results_keep_their_keys_and_have_no_count():
    result, _, transport = run_agent(
        [{"where": THEFT}], [features_response({"PrimaryKey": "SYN-1"})], "Show recent thefts downtown"
    )
    assert result["mode"] == "list" and result["count"] is None and result["record_count"] == 1
    assert isinstance(transport.requests[0], ArcGISQueryRequest)
    assert set(result) >= {
        "query", "tool", "arguments", "record_count", "records", "outcome", "detail",
        "llm_calls", "arcgis_requests", "broadened_from", "date_window", "coverage",
    }


def test_zero_is_a_valid_count_and_is_never_broadened():
    result, llm, transport = run_agent([{"where": THEFT}], [count_response(0)], "How many thefts downtown?")
    assert (result["outcome"], result["count"]) == (RunOutcome.SUCCESS, 0)
    assert len(llm.calls) == 1 and len(transport.sent) == 1


@pytest.mark.parametrize(
    "payload",
    [{}, {"count": None}, {"count": "137"}, {"count": 13.7}, {"count": -1}, {"count": True}, {"features": []}],
)
def test_missing_or_malformed_counts_are_upstream_errors_not_zero(payload):
    result, llm, _ = run_agent(
        [{"where": THEFT}], [TransportResponse(status_code=200, payload=payload)], "How many thefts downtown?"
    )
    assert result["outcome"] == RunOutcome.UPSTREAM_ERROR
    assert result["count"] is None and "no valid 'count'" in result["detail"]
    assert len(llm.calls) == 1


def test_rejected_count_query_is_repaired_once_through_the_same_boundary():
    result, llm, transport = run_agent(
        [{"where": THEFT}, {"where": "OffenseCustom LIKE '%THEFT%'"}],
        [arcgis_error_response(400, "Invalid query"), count_response(9)],
        "How many thefts downtown?",
    )
    assert (result["outcome"], result["count"]) == (RunOutcome.SUCCESS, 9)
    assert all(isinstance(request, ArcGISCountRequest) for request in transport.requests)
    assert "Invalid query" in llm.calls[1][-1]["content"]


def test_count_server_failure_stops_without_repair():
    result, llm, transport = run_agent([{"where": THEFT}], [http_error_response(503)], "How many thefts downtown?")
    assert result["outcome"] == RunOutcome.UPSTREAM_ERROR
    assert len(llm.calls) == 1 and len(transport.sent) == 1


def test_counts_share_the_run_budget():
    result, _, transport = run_agent([{"where": THEFT}], [], "How many thefts downtown?", max_arcgis_requests=0)
    assert result["outcome"] == RunOutcome.BUDGET_EXHAUSTED and transport.sent == []


def test_count_extraction_prompt_says_only_the_filter_is_used():
    _, llm, _ = run_agent([{"where": THEFT}], [count_response(3)], "How many thefts downtown?")
    assert "Only the where clause is used" in llm.calls[0][0]["content"]


# ------------------------------------------------------------------------------
# Grounded answers
# ------------------------------------------------------------------------------
def listing(rows, record_count=5, out_fields=None, tool=CLOSURES, where="StreetLocation LIKE '%MILL%'"):
    args = StreetClosuresQueryArgs(where=where, result_record_count=record_count)
    if out_fields is not None:
        args = args.model_copy(update={"out_fields": out_fields})
    request = build_query_request(tool, args)
    return ArcGISResponse(request=request, status_code=200, features=[{"attributes": row} for row in rows])


def test_listing_answer_labels_the_displayed_rows_and_cites_returned_ids():
    answer = grounded_answer(CLOSURES, listing([{"PermitNumber": "SYN-TCP-1"}, {"PermitNumber": "SYN-TCP-2"}]))
    assert "Displaying 2 record(s) from City of Tempe Active Street Closures & Barricades" in answer
    assert "matching the filter StreetLocation LIKE '%MILL%'" in answer
    assert "Record IDs (PermitNumber): SYN-TCP-1, SYN-TCP-2." in answer
    assert "reached its limit" not in answer


def test_listing_at_its_limit_says_the_total_may_be_higher():
    answer = grounded_answer(CLOSURES, listing([{"PermitNumber": "SYN-TCP-1"}], record_count=1))
    assert "reached its limit of 1 record(s), so the source may hold more matching records" in answer
    assert answer.endswith('ask "how many" for the source\'s total.')


def test_missing_ids_are_reported_not_invented():
    answer = grounded_answer(CLOSURES, listing([{"PermitNumber": "SYN-TCP-1"}, {"PermitNumber": None}, {}]))
    assert "Record IDs (PermitNumber): SYN-TCP-1." in answer
    assert "2 displayed record(s) have no PermitNumber in the response." in answer
    assert "N/A" not in answer


def test_no_ids_are_cited_when_no_row_has_one():
    answer = grounded_answer(CLOSURES, listing([{"PermitNumber": ""}, {"StreetLocation": "MILL AVE"}]))
    assert "Record IDs (" not in answer
    assert "2 displayed record(s) have no PermitNumber in the response." in answer


def test_ids_are_cited_even_when_the_projection_left_them_out():
    # The query boundary adds the record ID to every listing projection.
    response = listing([{"PermitNumber": "SYN-TCP-1", "StreetLocation": "MILL AVE"}], out_fields="StreetLocation")
    assert response.request.out_fields == ("PermitNumber", "StreetLocation")
    assert "Record IDs (PermitNumber): SYN-TCP-1." in grounded_answer(CLOSURES, response)


def test_broader_listing_answer_names_both_filters():
    original = build_query_request(CLOSURES, StreetClosuresQueryArgs(where="StreetLocation LIKE '%MILL AVE%'"))
    answer = grounded_answer(CLOSURES, listing([{"PermitNumber": "SYN-TCP-1"}]), broadened_from=original)
    assert answer.startswith("Broader results: no records matched the filter StreetLocation LIKE '%MILL AVE%';")
    assert "match the filter StreetLocation LIKE '%MILL%'" in answer


def assessment(status, unconfirmed_days=None):
    return CoverageAssessment(status, "summary", SourceCoverage(), unconfirmed_days=unconfirmed_days)


def count_answer(count, window=None, coverage=None, where="1=1"):
    request = build_count_request(CLOSURES, StreetClosuresQueryArgs(where=where), window)
    return grounded_answer(CLOSURES, ArcGISCountResponse(request, 200, count), coverage)


def test_count_answer_states_count_source_filter_and_dates_only():
    assert count_answer(4, WEEKEND, assessment(CoverageStatus.CONFIRMED), "StreetLocation LIKE '%MILL%'") == (
        "City of Tempe Active Street Closures & Barricades reports 4 matching records. "
        "Filter: StreetLocation LIKE '%MILL%'. Dates: this weekend (2026-12-19 to 2026-12-20), Phoenix time."
    )


def test_count_answer_without_filter_or_dates():
    assert count_answer(1) == (
        "City of Tempe Active Street Closures & Barricades reports 1 matching record. Filter: none (all records)."
    )


@pytest.mark.parametrize(
    "coverage, caveat",
    [
        (assessment(CoverageStatus.PARTIAL, "2026-12-20"), "Coverage for 2026-12-20 is unconfirmed"),
        (
            assessment(CoverageStatus.UNCONFIRMED, "2026-12-19 to 2026-12-20"),
            "Coverage for 2026-12-19 to 2026-12-20 is unconfirmed",
        ),
    ],
)
def test_count_answer_adds_a_caveat_only_for_unconfirmed_days(coverage, caveat):
    assert count_answer(4, WEEKEND, coverage).endswith(f"{caveat}, so the total may be incomplete.")
