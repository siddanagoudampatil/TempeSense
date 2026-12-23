"""
Offline tests for the chat UI's web endpoints and its one follow-up workflow.
A scripted LLM and a fake ArcGIS transport stand in for the model and the
network, so each test can inspect exactly what would have been sent.
"""

from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from conversation import SessionStore
from intents import is_count_follow_up
from network_guard import network_blocked
from offline_fakes import FakeArcGISTransport, ScriptedLLM, features_response
from run_municipal_agent import (
    ArcGISCountRequest,
    ArcGISMetadataRequest,
    ArcGISQueryRequest,
    MunicipalAgent,
    TransportResponse,
    build_default_tool_registry,
)
from webapp.app import create_app
from webapp.demo import DemoCatalog, build_demo_agent

CLOSURES = "query_tempe_street_closures"
PERMITS = "query_tempe_building_permits"
UNIVERSITY = "StreetLocation LIKE '%UNIVERSITY%'"
METADATA = TransportResponse(status_code=200, payload={"editingInfo": {"dataLastEditDate": 1797770200857}})
WEDNESDAY = datetime.fromisoformat("2026-12-16T10:00:00-07:00")
LISTING_ONLY_PARAMS = {"outFields", "orderByFields", "resultRecordCount", "returnGeometry"}


class Clock:
    """A clock the test can move between turns."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def make_client(llm_replies, transport_replies, store=None, clock=None):
    llm = ScriptedLLM(llm_replies)
    transport = FakeArcGISTransport(transport_replies)
    agent = MunicipalAgent(
        llm=llm, registry=build_default_tool_registry(), transport=transport, clock=clock or Clock(WEDNESDAY)
    )
    return TestClient(create_app(agent, store=store)), llm, transport


def ask(client, question, session_id=None):
    response = client.post("/api/chat", json={"question": question, "session_id": session_id})
    assert response.status_code == 200
    return response.json()


def records_requests(transport):
    """Listing and count requests, leaving out the coverage metadata requests."""
    return [r for r in transport.requests if not isinstance(r, ArcGISMetadataRequest)]


# ------------------------------------------------------------------------------
# The two-turn workflow
# ------------------------------------------------------------------------------
def test_count_follow_up_reuses_the_layer_filter_and_dates_without_a_model_call():
    clock = Clock(WEDNESDAY)
    client, llm, transport = make_client(
        [{"tool_name": CLOSURES, "reasoning": "closures"}, {"where": UNIVERSITY}],
        [
            METADATA,
            features_response({"PermitNumber": "SYN-TCP-101"}, {"PermitNumber": "SYN-TCP-102"}),
            METADATA,
            TransportResponse(status_code=200, payload={"count": 2}),
        ],
        clock=clock,
    )
    first = ask(client, "Show closures on University Drive this weekend.")
    assert first["kind"] == "answer" and first["outcome"] == "success"
    assert first["record_ids"] == ["SYN-TCP-101", "SYN-TCP-102"]
    assert first["dates"] == {"phrase": "this weekend", "days": "2026-12-19 to 2026-12-20", "matched_by": "Phoenix time"}

    # The clock moves past the weekend; the follow-up must keep the resolved dates.
    clock.now = WEDNESDAY + timedelta(days=7)
    second = ask(client, "How many are there?", first["session_id"])

    assert second["follow_up"] is True and second["outcome"] == "success" and second["count"] == 2
    assert second["llm_calls"] == 0 and len(llm.calls) == 2
    listing, count = records_requests(transport)
    assert isinstance(listing, ArcGISQueryRequest) and isinstance(count, ArcGISCountRequest)
    assert count.endpoint == listing.endpoint
    assert count.filter_where == listing.filter_where == UNIVERSITY
    assert count.params["where"] == listing.params["where"]
    assert "2026-12-21 07:00:00" in count.params["where"]  # Still this weekend's predicate.
    assert count.params["returnCountOnly"] == "true"
    assert not LISTING_ONLY_PARAMS & set(count.params)
    assert second["dates"]["days"] == "2026-12-19 to 2026-12-20"
    assert "reports 2 matching records" in second["answer"]


@pytest.mark.parametrize(
    "question, follow_up",
    [
        ("How many are there?", True),
        ("how many?", True),
        ("And how many of them?", True),
        ("Count them.", True),
        ("What's the total?", True),
        ("How many closures are on Mill Ave?", False),
        ("How many permits were issued today?", False),
        ("Show closures on Mill Ave.", False),
    ],
)
def test_only_a_count_that_names_no_subject_is_a_follow_up(question, follow_up):
    assert is_count_follow_up(question) is follow_up


# ------------------------------------------------------------------------------
# Clarification instead of a guessed count
# ------------------------------------------------------------------------------
def test_follow_up_without_context_asks_which_records_to_count():
    client, llm, transport = make_client([], [])
    reply = ask(client, "How many are there?")
    assert reply["kind"] == "clarification" and "Which records should I count?" in reply["message"]
    assert llm.calls == [] and transport.requests == []


def test_follow_up_after_broader_results_asks_before_counting():
    client, llm, transport = make_client(
        [
            {"tool_name": CLOSURES, "reasoning": "closures"},
            {"where": f"{UNIVERSITY} AND WorkType LIKE '%Sewer%'"},
            {"where": UNIVERSITY},
        ],
        [METADATA, features_response(), features_response({"PermitNumber": "SYN-TCP-101"})],
    )
    first = ask(client, "Is University Drive closed for sewer work this weekend?")
    assert first["outcome"] == "success" and first["caveats"][0].startswith("The original query returned no records.")
    sent_before = len(transport.requests)

    second = ask(client, "How many are there?", first["session_id"])
    assert second["kind"] == "clarification" and "showed broader results" in second["message"]
    assert len(transport.requests) == sent_before and len(llm.calls) == 3


def test_follow_up_after_an_empty_answer_counts_the_original_query():
    client, llm, transport = make_client(
        [
            {"tool_name": CLOSURES, "reasoning": "closures"},
            {"where": f"{UNIVERSITY} AND RestrictionType LIKE '%Closure%'"},
            {"where": UNIVERSITY},
        ],
        [METADATA, features_response(), features_response(), METADATA, TransportResponse(status_code=200, payload={"count": 0})],
    )
    first = ask(client, "Show closures on University Drive this weekend.")
    assert first["outcome"] == "no_results"
    second = ask(client, "How many are there?", first["session_id"])

    assert second["follow_up"] is True and second["count"] == 0 and len(llm.calls) == 3
    original, _, count = records_requests(transport)
    assert count.filter_where == original.filter_where == f"{UNIVERSITY} AND RestrictionType LIKE '%Closure%'"
    assert count.params["where"] == original.params["where"]


def test_follow_up_after_a_question_without_an_answer_asks_for_clarification():
    client, _, transport = make_client([], [])
    first = ask(client, "Where are city crews working right now?")
    assert first["outcome"] == "unsupported_question"
    second = ask(client, "How many are there?", first["session_id"])
    assert second["kind"] == "clarification" and transport.requests == []


# ------------------------------------------------------------------------------
# Sessions
# ------------------------------------------------------------------------------
def test_sessions_are_isolated():
    client, _, transport = make_client(
        [{"tool_name": CLOSURES, "reasoning": "closures"}, {"where": UNIVERSITY}],
        [METADATA, features_response({"PermitNumber": "SYN-TCP-101"})],
    )
    first = ask(client, "Show closures on University Drive this weekend.")
    other = ask(client, "How many are there?")  # No session ID: a new session.
    assert other["session_id"] != first["session_id"]
    assert other["kind"] == "clarification" and len(transport.requests) == 2


def test_reset_clears_the_context():
    client, _, transport = make_client(
        [{"tool_name": CLOSURES, "reasoning": "closures"}, {"where": UNIVERSITY}],
        [METADATA, features_response({"PermitNumber": "SYN-TCP-101"})],
    )
    first = ask(client, "Show closures on University Drive this weekend.")
    assert client.post("/api/reset", json={"session_id": first["session_id"]}).json()["reset"] is True
    reply = ask(client, "How many are there?", first["session_id"])
    assert reply["kind"] == "clarification" and len(transport.requests) == 2


def test_a_new_question_switches_datasets_and_the_follow_up_counts_the_new_one():
    client, llm, transport = make_client(
        [
            {"tool_name": CLOSURES, "reasoning": "closures"},
            {"where": UNIVERSITY},
            {"tool_name": PERMITS, "reasoning": "permits"},
            {"where": "OriginalAddress1 LIKE '%MILL%' AND Type LIKE '%Demolition%'"},
        ],
        [
            METADATA,
            features_response({"PermitNumber": "SYN-TCP-101"}),
            features_response({"PermitNum": "SYN-BP-202", "Type": "Demolition"}),
            TransportResponse(status_code=200, payload={"count": 1}),
        ],
    )
    first = ask(client, "Show closures on University Drive this weekend.")
    second = ask(client, "What demolition permits were issued on Mill Ave?", first["session_id"])
    assert second["source"]["tool"] == PERMITS and second["dates"] is None
    assert second["record_ids"] == ["SYN-BP-202"]
    third = ask(client, "How many are there?", first["session_id"])

    assert third["follow_up"] is True and third["count"] == 1 and len(llm.calls) == 4
    _, permits_listing, permits_count = records_requests(transport)
    assert permits_count.endpoint == permits_listing.endpoint != records_requests(transport)[0].endpoint
    assert permits_count.params == {
        "where": "OriginalAddress1 LIKE '%MILL%' AND Type LIKE '%Demolition%'",
        "returnCountOnly": "true",
        "f": "pjson",
    }
    assert third["dates"] is None  # The permits question named no dates, so none carry over.


def test_session_store_is_bounded_and_drops_the_least_recently_used():
    store = SessionStore(max_sessions=2)
    first, _ = store.get_or_create(None)
    second, _ = store.get_or_create(None)
    store.get_or_create(first)  # Touch the first, so the second is least recently used.
    store.get_or_create(None)
    assert len(store) == 2
    assert store.get_or_create(first)[0] == first
    assert store.get_or_create(second)[0] != second


# ------------------------------------------------------------------------------
# Credentials and input limits
# ------------------------------------------------------------------------------
def test_info_and_answers_carry_no_credentials(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "obl_0123456789abcdef-test-only")
    client, _, _ = make_client([], [])
    info = client.get("/api/info").json()
    assert info["mode"] == "live" and "obl_" not in str(info)
    assert "obl_" not in str(ask(client, "How many are there?"))


def test_empty_and_overlong_questions_are_rejected():
    client, _, _ = make_client([], [])
    assert client.post("/api/chat", json={"question": ""}).status_code == 422
    assert client.post("/api/chat", json={"question": "x" * 501}).status_code == 422


def test_index_page_is_served():
    client, _, _ = make_client([], [])
    page = client.get("/")
    assert page.status_code == 200 and "Reset conversation" in page.text


# ------------------------------------------------------------------------------
# Credential-free demo mode
# ------------------------------------------------------------------------------
@pytest.fixture
def demo_client():
    catalog = DemoCatalog.load()
    return TestClient(create_app(build_demo_agent(catalog), demo=catalog))


def test_demo_runs_the_two_turn_example_offline(demo_client):
    with network_blocked():
        first = ask(demo_client, "Show closures on University Drive this weekend.")
        second = ask(demo_client, "How many are there?", first["session_id"])
    assert demo_client.get("/api/info").json()["mode"] == "demo"
    assert first["record_ids"] == ["SYN-TCP-102", "SYN-TCP-101"]
    assert first["dates"]["days"] == "2026-12-19 to 2026-12-20"
    assert second["count"] == 2 and second["llm_calls"] == 0 and second["filter"] == UNIVERSITY


def test_rows_show_phoenix_times_for_closures_and_calendar_days_for_permits(demo_client):
    with network_blocked():
        closures = ask(demo_client, "Show closures on University Drive this weekend.")
        permits = ask(demo_client, "What demolition permits were issued on Mill Ave?")
    closure = next(r for r in closures["rows"] if r["PermitNumber"] == "SYN-TCP-101")
    assert (closure["StartDate"], closure["EndDate"]) == ("2026-12-18 00:00 MST", "2026-12-21 00:00 MST")
    assert permits["rows"][0]["IssuedDateDtm"] == "2026-12-09"
    assert isinstance(permits["records"][0]["IssuedDateDtm"], int)  # The raw values are kept as returned.


def test_demo_shows_broader_results_and_the_permit_caveat(demo_client):
    with network_blocked():
        broader = ask(demo_client, "Is University Drive closed for sewer work this weekend?")
        clarification = ask(demo_client, "How many are there?", broader["session_id"])
        permits = ask(demo_client, "What demolition permits were issued on Mill Ave?")
    assert broader["caveats"] and "broader results" in broader["caveats"][0]
    assert clarification["kind"] == "clarification"
    assert permits["record_ids"] == ["SYN-BP-202"]
    assert "does not show whether work is under way" in permits["answer"]


def test_demo_refuses_unknown_questions_without_running_the_agent(demo_client):
    with network_blocked():
        unknown = ask(demo_client, "Show me something no label covers.")
        unlabeled = ask(demo_client, "Show thefts on Rural Road.")
        refusal = ask(demo_client, "Where are city crews working right now?")
    # Wording only a model could read gets the scope; a Tempe question without an example, the examples.
    assert unknown["kind"] == "reply" and unknown["message"].startswith("TempeSense answers only from")
    assert unlabeled["kind"] == "clarification" and unlabeled["message"].startswith("Demo mode answers only")
    assert refusal["outcome"] == "unsupported_question" and refusal["llm_calls"] == 0
