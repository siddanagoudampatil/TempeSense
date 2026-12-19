"""
Offline regression tests for MunicipalAgent.run outcomes.

Each test scripts the LLM replies and ArcGIS responses, then checks the
reported outcome, the call counts, and exactly what would have been sent.
"""

import pytest

from offline_fakes import (
    FakeArcGISTransport,
    ScriptedLLM,
    arcgis_error_response,
    features_response,
    http_error_response,
)
from run_municipal_agent import (
    RESTRICTED_LOCATION_FIELDS,
    LLMUnavailableError,
    MunicipalAgent,
    RunBudget,
    RunOutcome,
)

OFFENSES = "query_tempe_general_offenses"
CLOSURES = "query_tempe_street_closures"

VALID_ARGS = {"where": "CharacterArea LIKE '%DT%'", "result_record_count": 2, "order_by_fields": "OBJECTID DESC"}
RELAXED_ARGS = {"where": "PlaceName LIKE '%Paseo%' OR ObfuscatedAddress LIKE '%PASEO%'"}
HALLUCINATED_FIELD = {"where": "City = 'Tempe'"}
RESTRICTED_OUTPUT = {"where": "1=1", "out_fields": "PrimaryKey,Latitude"}
RESTRICTED_SORT = {"where": "1=1", "order_by_fields": "OBJECTID DESC, Longitude ASC"}

OFFENSE_ROW = {"PrimaryKey": "GO-1", "OffenseCustom": "THEFT", "Latitude": 33.42, "Longitude": -111.93}
EMPTY = features_response()


def run_agent(llm_replies, transport_replies, tool=OFFENSES, query="Recent offenses downtown", **budget_limits):
    llm = ScriptedLLM(llm_replies)
    transport = FakeArcGISTransport(transport_replies)
    agent = MunicipalAgent(llm=llm, transport=transport, budget_factory=lambda: RunBudget(**budget_limits))
    result = agent.run(query, explicit_tool_name=tool)
    assert result["llm_calls"] == len(llm.calls)
    assert result["arcgis_requests"] == len(transport.sent)
    return result, llm, transport


def last_feedback(llm):
    return llm.calls[-1][-1]["content"]


# ------------------------------------------------------------------------------
# Success, routing and the result shape
# ------------------------------------------------------------------------------
def test_successful_run_sends_the_validated_request_and_strips_restricted_attributes():
    result, llm, transport = run_agent([VALID_ARGS], [features_response(OFFENSE_ROW)])

    assert result["outcome"] == RunOutcome.SUCCESS
    assert (result["llm_calls"], result["arcgis_requests"]) == (1, 1)
    params = transport.requests[0].params
    assert params["where"] == "CharacterArea LIKE '%DT%'"
    assert params["resultRecordCount"] == "2"
    assert params["returnGeometry"] == "false"
    assert result["records"] == [{"PrimaryKey": "GO-1", "OffenseCustom": "THEFT"}]


def test_result_keeps_existing_keys():
    result, _, _ = run_agent([VALID_ARGS], [features_response(OFFENSE_ROW)])
    assert {"query", "tool", "arguments", "record_count", "records"} <= set(result)
    assert result["tool"] == OFFENSES
    assert result["record_count"] == 1
    assert set(result["arguments"]) == {"where", "out_fields", "result_record_count", "order_by_fields"}


def test_wildcard_projection_never_requests_restricted_fields():
    _, _, transport = run_agent([{"where": "1=1", "out_fields": "*"}], [features_response(OFFENSE_ROW)])
    sent_fields = set(transport.requests[0].params["outFields"].split(","))
    assert not sent_fields & RESTRICTED_LOCATION_FIELDS


def test_llm_routing_counts_against_the_budget():
    result, _, _ = run_agent(
        [{"tool_name": CLOSURES, "reasoning": "road work"}, {"where": "StreetLocation LIKE '%MILL%'"}],
        [features_response({"PermitNumber": "TCP1"})],
        tool=None,
        query="Is Mill Ave closed?",
    )
    assert result["tool"] == CLOSURES
    assert result["llm_calls"] == 2


@pytest.mark.parametrize(
    "routing_reply",
    ["not json", {"tool_name": "made_up_tool"}, LLMUnavailableError("gateway down")],
)
def test_routing_falls_back_to_heuristics(routing_reply):
    result, _, _ = run_agent(
        [routing_reply, {"where": "StreetLocation LIKE '%UNIVERSITY%'"}],
        [features_response({"PermitNumber": "TCP1"})],
        tool=None,
        query="Is University Dr closed for construction?",
    )
    assert result["tool"] == CLOSURES
    assert result["outcome"] == RunOutcome.SUCCESS


def test_routing_without_llm_budget_falls_back_to_heuristics():
    result, llm, _ = run_agent([], [], tool=None, query="Any barricades on Rural Rd?", max_llm_calls=0)
    assert result["tool"] == CLOSURES
    assert llm.calls == []
    assert result["outcome"] == RunOutcome.BUDGET_EXHAUSTED


def test_unknown_explicit_tool_falls_back_to_routing():
    result, _, _ = run_agent(
        [{"tool_name": OFFENSES}, VALID_ARGS], [features_response(OFFENSE_ROW)], tool="no_such_tool"
    )
    assert result["tool"] == OFFENSES


# ------------------------------------------------------------------------------
# Guardrail correction of the initial extraction
# ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "initial, corrected",
    [
        (HALLUCINATED_FIELD, RESTRICTED_OUTPUT),
        (RESTRICTED_OUTPUT, RESTRICTED_SORT),
        ("not json at all", {"where": "PlaceName = 'x' -- injected"}),
        ({"where": "1=1", "result_record_count": 100}, {"where": "1=1", "result_record_count": 0}),
    ],
)
def test_rejected_initial_and_corrected_queries_are_never_sent(initial, corrected):
    result, llm, transport = run_agent([initial, corrected], [])

    assert result["outcome"] == RunOutcome.QUERY_REJECTED
    assert transport.sent == []
    assert result["llm_calls"] == 2
    assert result["records"] == [] and result["arguments"] is None
    assert "rejected before dispatch" in last_feedback(llm)


def test_corrected_query_is_sent_when_it_passes():
    result, llm, transport = run_agent([HALLUCINATED_FIELD, VALID_ARGS], [features_response(OFFENSE_ROW)])

    assert result["outcome"] == RunOutcome.SUCCESS
    assert len(transport.sent) == 1
    assert transport.requests[0].where == "CharacterArea LIKE '%DT%'"
    assert "'City'" in last_feedback(llm)
    assert "Latitude" not in last_feedback(llm)


# ------------------------------------------------------------------------------
# Repair after a query error reported by ArcGIS
# ------------------------------------------------------------------------------
def test_repair_after_query_error_is_validated_and_sent():
    result, llm, transport = run_agent(
        [VALID_ARGS, {"where": "OffenseCustom LIKE '%THEFT%'"}],
        [arcgis_error_response(400, "Unable to complete operation"), features_response(OFFENSE_ROW)],
    )
    assert result["outcome"] == RunOutcome.SUCCESS
    assert (result["llm_calls"], result["arcgis_requests"]) == (2, 2)
    assert transport.requests[1].where == "OffenseCustom LIKE '%THEFT%'"
    assert "Unable to complete operation" in last_feedback(llm)


@pytest.mark.parametrize("repair", [RESTRICTED_OUTPUT, RESTRICTED_SORT, HALLUCINATED_FIELD])
def test_rejected_repair_is_not_sent(repair):
    result, _, transport = run_agent([VALID_ARGS, repair], [http_error_response(400)])
    assert result["outcome"] == RunOutcome.QUERY_REJECTED
    assert len(transport.sent) == 1


def test_repair_rejected_by_arcgis_ends_as_query_failed():
    result, _, transport = run_agent(
        [VALID_ARGS, VALID_ARGS], [arcgis_error_response(400, "bad"), arcgis_error_response(400, "still bad")]
    )
    assert result["outcome"] == RunOutcome.QUERY_FAILED
    assert len(transport.sent) == 2


# ------------------------------------------------------------------------------
# Upstream failures
# ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "failure",
    [http_error_response(503), http_error_response(500), arcgis_error_response(500, "Internal"), TimeoutError("read timed out")],
)
def test_upstream_failure_stops_after_one_request_without_repair(failure):
    result, llm, transport = run_agent([VALID_ARGS], [failure])

    assert result["outcome"] == RunOutcome.UPSTREAM_ERROR
    assert len(transport.sent) == 1
    assert len(llm.calls) == 1
    assert result["records"] == []


def test_upstream_failure_during_relaxation_ends_the_run():
    result, _, transport = run_agent([VALID_ARGS, RELAXED_ARGS], [EMPTY, http_error_response(502)])
    assert result["outcome"] == RunOutcome.UPSTREAM_ERROR
    assert len(transport.sent) == 2


def test_llm_failure_is_reported():
    result, _, transport = run_agent([LLMUnavailableError("LLM gateway unreachable")], [])
    assert result["outcome"] == RunOutcome.LLM_UNAVAILABLE
    assert transport.sent == []


# ------------------------------------------------------------------------------
# Zero-result relaxation
# ------------------------------------------------------------------------------
def test_relaxation_recovers_records():
    result, llm, transport = run_agent([VALID_ARGS, RELAXED_ARGS], [EMPTY, features_response(OFFENSE_ROW)])

    assert result["outcome"] == RunOutcome.SUCCESS
    assert result["arguments"]["where"] == transport.requests[1].where
    assert "returned 0 records" in last_feedback(llm)


def test_relaxed_records_are_labeled_as_broader_results(capsys):
    result, _, _ = run_agent([VALID_ARGS, RELAXED_ARGS], [EMPTY, features_response(OFFENSE_ROW)])
    output = capsys.readouterr().out

    original_where = "CharacterArea LIKE '%DT%'"
    broader_where = "PlaceName LIKE '%Paseo%' OR ObfuscatedAddress LIKE '%PASEO%'"
    assert "The original query returned no records" in output
    assert f"Changed where: {original_where} -> {broader_where}" in output
    assert "[STEP 4: BROADER RESULTS — THE ORIGINAL QUERY RETURNED NO RECORDS]" in output
    assert "[STEP 4: RETRIEVED MUNICIPAL RECORDS]" not in output
    assert result["detail"].startswith("The original query returned no records.")
    assert result["broadened_from"]["where"] == original_where


@pytest.mark.parametrize("relaxed", [RESTRICTED_OUTPUT, RESTRICTED_SORT, HALLUCINATED_FIELD, "garbled"])
def test_rejected_relaxation_preserves_the_original_empty_result(relaxed):
    result, _, transport = run_agent([VALID_ARGS, relaxed], [EMPTY])

    assert result["outcome"] == RunOutcome.NO_RESULTS
    assert len(transport.sent) == 1
    assert result["arguments"]["where"] == "CharacterArea LIKE '%DT%'"
    assert result["records"] == []


def test_relaxation_without_llm_budget_preserves_the_original_empty_result():
    result, llm, transport = run_agent([VALID_ARGS], [EMPTY], max_llm_calls=1)
    assert result["outcome"] == RunOutcome.NO_RESULTS
    assert "budget" in result["detail"]
    assert (len(llm.calls), len(transport.sent)) == (1, 1)


def test_relaxation_without_arcgis_budget_preserves_the_original_empty_result():
    result, llm, transport = run_agent([VALID_ARGS, RELAXED_ARGS], [EMPTY], max_arcgis_requests=1)
    assert result["outcome"] == RunOutcome.NO_RESULTS
    assert result["arguments"]["where"] == "CharacterArea LIKE '%DT%'"
    assert (len(llm.calls), len(transport.sent)) == (2, 1)


def test_relaxation_that_also_finds_nothing_keeps_the_original_arguments():
    result, _, _ = run_agent([VALID_ARGS, RELAXED_ARGS], [EMPTY, EMPTY])
    assert result["outcome"] == RunOutcome.NO_RESULTS
    assert result["arguments"]["where"] == "CharacterArea LIKE '%DT%'"


# ------------------------------------------------------------------------------
# Budget exhaustion and deadline
# ------------------------------------------------------------------------------
def test_llm_budget_exhaustion_stops_guardrail_correction():
    result, llm, transport = run_agent([HALLUCINATED_FIELD], [], max_llm_calls=1)
    assert result["outcome"] == RunOutcome.BUDGET_EXHAUSTED
    assert (len(llm.calls), len(transport.sent)) == (1, 0)


def test_arcgis_budget_exhaustion_stops_repair():
    result, llm, transport = run_agent([VALID_ARGS, VALID_ARGS], [http_error_response(400)], max_arcgis_requests=1)
    assert result["outcome"] == RunOutcome.BUDGET_EXHAUSTED
    assert (len(llm.calls), len(transport.sent)) == (2, 1)


class ClockedLLM(ScriptedLLM):
    """Scripted LLM whose calls each take a fixed number of fake seconds."""

    def __init__(self, replies, clock, seconds_per_call):
        super().__init__(replies)
        self._clock = clock
        self._seconds_per_call = seconds_per_call

    def complete(self, messages, timeout):
        self._clock.now += self._seconds_per_call
        return super().complete(messages, timeout)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_outbound_timeouts_are_capped_by_the_deadline():
    clock = FakeClock()
    llm = ClockedLLM([VALID_ARGS], clock, seconds_per_call=12)
    transport = FakeArcGISTransport([features_response(OFFENSE_ROW)])
    agent = MunicipalAgent(
        llm=llm, transport=transport, budget_factory=lambda: RunBudget(deadline_seconds=20, clock=clock)
    )
    result = agent.run("Recent offenses downtown", explicit_tool_name=OFFENSES)

    assert result["outcome"] == RunOutcome.SUCCESS
    assert llm.timeouts == [20]
    assert transport.sent[0][1] == 8


def test_deadline_reached_before_dispatch_sends_nothing():
    clock = FakeClock()
    llm = ClockedLLM([VALID_ARGS], clock, seconds_per_call=30)
    transport = FakeArcGISTransport([])
    agent = MunicipalAgent(
        llm=llm, transport=transport, budget_factory=lambda: RunBudget(deadline_seconds=20, clock=clock)
    )
    result = agent.run("Recent offenses downtown", explicit_tool_name=OFFENSES)

    assert result["outcome"] == RunOutcome.BUDGET_EXHAUSTED
    assert "deadline" in result["detail"]
    assert transport.sent == []
