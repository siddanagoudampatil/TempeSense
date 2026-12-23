"""
Offline replay tests: fixture scenarios through the real agent, the replay
transport's matching rules, fixture hygiene, and the network guard.
"""

import json
import os
import re
import socket

import pytest

from network_guard import NetworkBlockedError, network_blocked
from replay_scenarios import (
    FIXTURE_DIR,
    Exchange,
    ReplayArcGISTransport,
    ReplayMismatch,
    ReplayScenario,
    check_expectations,
    load_scenarios,
    replay,
)
from run_municipal_agent import (
    GeneralOffensesQueryArgs,
    GeneralOffensesTool,
    TransportResponse,
    build_default_tool_registry,
    build_query_request,
)

SCENARIOS = load_scenarios()
OFFENSES = GeneralOffensesTool()
OK = TransportResponse(status_code=200, payload={"features": []})


# ------------------------------------------------------------------------------
# Fixture scenarios
# ------------------------------------------------------------------------------
@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s.name for s in SCENARIOS])
def test_scenario_replays_with_expected_requests_and_outcome(scenario):
    replayed = replay(scenario)
    assert check_expectations(replayed) == []


def test_fixtures_cover_every_tool_and_the_required_outcomes():
    results = [replay(scenario).result for scenario in SCENARIOS]
    assert {r["tool"] for r in results} == set(build_default_tool_registry().get_tool_names())
    assert any(r["outcome"] == "success" and r["broadened_from"] is None for r in results)
    assert any(r["outcome"] == "success" and r["broadened_from"] is not None for r in results)
    assert any(r["outcome"] == "upstream_error" for r in results)
    assert any(r["outcome"] == "outside_coverage" for r in results)
    assert {r["coverage"]["status"] for r in results if r["coverage"]} == {"confirmed", "partial", "outside", "unconfirmed"}
    counts = [r for r in results if r["mode"] == "count"]
    assert {r["count"] for r in counts if r["outcome"] == "success"} >= {0}
    assert any(r["count"] > 50 for r in counts if r["count"] is not None)
    assert any(r["count"] is None and r["outcome"] == "upstream_error" for r in counts)


def test_listing_answer_labels_displayed_rows_and_cites_their_ids():
    replayed = replay(next(s for s in SCENARIOS if s.name == "offenses_success"))
    answer = replayed.result["answer"]
    assert answer.startswith("Displaying 2 record(s) from City of Tempe General Offenses (Open Data)")
    assert "Record IDs (PrimaryKey): SYN-OFF-0001, SYN-OFF-0002." in answer
    assert [r["PrimaryKey"] for r in replayed.result["records"]] == ["SYN-OFF-0001", "SYN-OFF-0002"]
    assert "[ANSWER]\n  " + answer in replayed.output


def test_replay_results_are_identical_across_runs():
    def snapshot():
        return [(replay(s).result, [r.params for r in replay(s).sent]) for s in SCENARIOS]

    assert snapshot() == snapshot()


# Fixtures must stay synthetic: no credentials, headers, prompts or live records.
FORBIDDEN_IN_FIXTURES = re.compile(
    r"authorization|bearer|api[_-]?key|openai|\bsk-[a-z0-9]|AIza|AQ\.[A-Za-z0-9_-]{8}|you are an? ",
    re.IGNORECASE,
)


RECORD_ID_FIELDS = {tool.record_id_field for tool in build_default_tool_registry().list_tools()}


@pytest.mark.parametrize("path", sorted(FIXTURE_DIR.glob("*.json")), ids=lambda p: p.name)
def test_fixture_is_synthetic_and_free_of_secrets(path):
    text = path.read_text(encoding="utf-8")
    assert not FORBIDDEN_IN_FIXTURES.search(text)
    data = json.loads(text)
    assert set(data) - {"now", "time_extent_confirms_coverage"} == {"description", "tool", "query", "llm_replies", "exchanges", "expected"}
    for exchange in data["exchanges"]:
        assert set(exchange["request"]) == {"endpoint", "params"}
        for feature in (exchange["response"].get("payload") or {}).get("features", []):
            # A fixture may drop the ID on purpose to test that it is required.
            record_ids = [feature["attributes"][f] for f in RECORD_ID_FIELDS if f in feature["attributes"]]
            assert all(i.startswith("SYN-") for i in record_ids), "fixture records must use synthetic SYN- identifiers"


# ------------------------------------------------------------------------------
# Replay transport matching
# ------------------------------------------------------------------------------
def offenses_request(**overrides):
    return build_query_request(OFFENSES, GeneralOffensesQueryArgs(**overrides))


def exchange_for(request, response=OK, **param_overrides):
    params = {**request.params, **param_overrides}
    return Exchange(endpoint=request.endpoint, params=params, response=response)


def test_parameter_order_is_ignored():
    request = offenses_request(where="PlaceName LIKE '%x%'")
    reordered = dict(reversed(list(request.params.items())))
    transport = ReplayArcGISTransport([Exchange(request.endpoint, reordered, OK)])
    assert transport.send(request, timeout=1) is OK
    transport.assert_all_used()


@pytest.mark.parametrize(
    "param, recorded_value",
    [
        ("where", "PlaceName LIKE '%y%'"),
        ("orderByFields", "OccurrenceYear DESC"),
        ("outFields", "OffenseCustom,PrimaryKey"),
        ("resultRecordCount", "6"),
    ],
)
def test_filter_sort_projection_and_count_values_are_significant(param, recorded_value):
    request = offenses_request(where="PlaceName LIKE '%x%'", out_fields="PrimaryKey,OffenseCustom")
    transport = ReplayArcGISTransport([exchange_for(request, **{param: recorded_value})])
    with pytest.raises(ReplayMismatch, match="unexpected ArcGIS request #1"):
        transport.send(request, timeout=1)


def test_endpoint_is_significant():
    request = offenses_request()
    other = Exchange("https://example.invalid/query", request.params, OK)
    with pytest.raises(ReplayMismatch):
        ReplayArcGISTransport([other]).send(request, timeout=1)


def test_identical_requests_receive_successive_responses_in_order():
    request = offenses_request()
    first = TransportResponse(status_code=200, payload={"error": {"code": 400, "message": "retry"}})
    second = TransportResponse(status_code=200, payload={"features": []})
    transport = ReplayArcGISTransport([exchange_for(request, first), exchange_for(request, second)])

    assert transport.send(request, timeout=1) is first
    assert transport.send(request, timeout=1) is second
    with pytest.raises(ReplayMismatch, match="still expected: none"):
        transport.send(request, timeout=1)


def test_unused_expected_response_is_reported():
    transport = ReplayArcGISTransport([exchange_for(offenses_request())])
    with pytest.raises(ReplayMismatch, match="never sent"):
        transport.assert_all_used()


def scenario_with(llm_replies, exchanges):
    return ReplayScenario(
        name="inline",
        description="inline",
        tool="query_tempe_general_offenses",
        query="q",
        llm_replies=llm_replies,
        exchanges=exchanges,
        expected={},
    )


def test_unexpected_request_fails_the_run_instead_of_reporting_an_upstream_error():
    recorded = exchange_for(offenses_request(where="PlaceName LIKE '%x%'"))
    with pytest.raises(ReplayMismatch, match="PlaceName LIKE '%y%'"):
        replay(scenario_with([{"where": "PlaceName LIKE '%y%'"}], [recorded]))


def test_unused_llm_reply_is_reported():
    request = offenses_request(where="PlaceName LIKE '%x%'")
    ok = TransportResponse(status_code=200, payload={"features": [{"attributes": {"PrimaryKey": "SYN-1"}}]})
    with pytest.raises(ReplayMismatch, match="LLM reply"):
        replay(scenario_with([{"where": "PlaceName LIKE '%x%'"}, {"where": "1=1"}], [exchange_for(request, ok)]))


# ------------------------------------------------------------------------------
# Network guard
# ------------------------------------------------------------------------------
def test_guard_blocks_dns_and_outbound_connections():
    with network_blocked():
        with pytest.raises(NetworkBlockedError):
            socket.getaddrinfo("services.arcgis.com", 443)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            with pytest.raises(NetworkBlockedError):
                sock.connect(("203.0.113.1", 443))  # TEST-NET-3, never routable.


def test_guard_allows_loopback_and_restores_on_exit():
    getaddrinfo_before = socket.getaddrinfo
    with network_blocked():
        assert socket.getaddrinfo("localhost", 80)
    assert socket.getaddrinfo is getaddrinfo_before


@pytest.mark.skipif(os.getenv("TEMPESENSE_BLOCK_NETWORK") != "1", reason="only when the suite runs network-blocked")
def test_suite_wide_guard_is_active():
    with pytest.raises(NetworkBlockedError):
        socket.getaddrinfo("services.arcgis.com", 443)
