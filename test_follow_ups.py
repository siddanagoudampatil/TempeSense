"""
Offline tests for follow-ups that edit the previous answer: dates ("yesterday?"),
offense categories ("only thefts"), model-proposed narrowing, and the count
that follows. Turns go through the web endpoint; a scripted LLM stands in for
the model, and the synthetic ArcGIS server answers from a few records placed
around the Phoenix midnight boundaries, so each test can check both what was
sent and which records came back.
"""

from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient

from intents import COUNT, EDIT, MODEL_EDIT, classify_follow_up
from evaluation.synthetic import SyntheticArcGISTransport, epoch_ms
from network_guard import network_blocked
from offline_fakes import ScriptedLLM
from run_municipal_agent import (
    OFFENSE_CATEGORY_FILTERS,
    ArcGISCountRequest,
    ArcGISMetadataRequest,
    ArcGISQueryRequest,
    GeneralOffensesTool,
    MunicipalAgent,
    build_default_tool_registry,
)
from webapp.app import create_app

OFFENSES = "query_tempe_general_offenses"
CLOSURES = "query_tempe_street_closures"
ASU_AREA = "Rio Salado/DT/ASU/NW Neighborhoods"
ASU = "CharacterArea LIKE '%ASU%'"
THEFT = "OffenseCustom LIKE '%THEFT%'"
# Wednesday 2026-12-16 in Phoenix: yesterday is 2026-12-15, 07:00 UTC to 07:00 UTC.
WEDNESDAY = datetime.fromisoformat("2026-12-16T10:00:00-07:00")
YESTERDAY = (
    "OccurrenceDatetime >= TIMESTAMP '2026-12-15 07:00:00' AND OccurrenceDatetime < TIMESTAMP '2026-12-16 07:00:00'"
)
TODAY = "OccurrenceDatetime >= TIMESTAMP '2026-12-16 07:00:00' AND OccurrenceDatetime < TIMESTAMP '2026-12-17 07:00:00'"


def offense(object_id, key, area, offense_text, phoenix_time, setting="Highway/Road/Alley/Street/Sidewalk"):
    return {
        "OBJECTID": object_id,
        "PrimaryKey": key,
        "CharacterArea": area,
        "OffenseCustom": offense_text,
        "OccurrenceDatetime": epoch_ms(phoenix_time),
        "LocationTranslation": setting,
    }


RECORDS = [
    offense(1, "OFF-1", ASU_AREA, "[23H] THEFT OTHER", "2026-12-15T00:00"),  # Yesterday's first instant.
    offense(2, "OFF-2", ASU_AREA, "[13B] ASSAULT", "2026-12-15T23:59", "Residence/Home"),
    offense(3, "OFF-3", ASU_AREA, "[23F] THEFT FROM MOTOR VEHICLE", "2026-12-15T12:30"),
    offense(4, "OFF-4", ASU_AREA, "[23H] THEFT OTHER", "2026-12-16T00:00"),  # Today's first instant.
    offense(5, "OFF-5", ASU_AREA, "[220] BURGLARY - RESIDENTIAL", "2026-12-14T23:59", "Residence/Home"),
    offense(6, "OFF-6", "Apache", "[23H] THEFT OTHER", "2026-12-15T10:00"),  # Yesterday, but not near ASU.
    offense(7, "OFF-7", ASU_AREA, "[23C] SHOPLIFTING", "2026-12-16T09:00"),
]


class RecordingTransport:
    """The synthetic ArcGIS server, keeping every request it answers."""

    def __init__(self) -> None:
        self._server = SyntheticArcGISTransport(build_default_tool_registry().list_tools(), records={OFFENSES: RECORDS})
        self.requests = []

    def send(self, request, timeout):
        self.requests.append(request)
        return self._server.send(request, timeout)

    def records_requests(self):
        return [r for r in self.requests if not isinstance(r, ArcGISMetadataRequest)]


def make_client(llm_replies):
    llm = ScriptedLLM(llm_replies)
    transport = RecordingTransport()
    agent = MunicipalAgent(
        llm=llm, registry=build_default_tool_registry(), transport=transport, clock=lambda: WEDNESDAY
    )
    return TestClient(create_app(agent)), llm, transport


class Chat:
    """One session's turns, with network access blocked throughout."""

    def __init__(self, client):
        self.client = client
        self.session_id = None

    def ask(self, question):
        with network_blocked():
            response = self.client.post("/api/chat", json={"question": question, "session_id": self.session_id})
        assert response.status_code == 200
        body = response.json()
        self.session_id = body["session_id"]
        return body


ASU_TURN = [{"tool_name": OFFENSES, "reasoning": "offenses"}, {"where": ASU}]


def asu_chat(extra_llm_replies=()):
    client, llm, transport = make_client([*ASU_TURN, *extra_llm_replies])
    chat = Chat(client)
    first = chat.ask("any offenses near ASU?")
    assert first["outcome"] == "success" and first["filter"] == ASU and first["dates"] is None
    return chat, llm, transport


# ------------------------------------------------------------------------------
# The exact conversation that failed live
# ------------------------------------------------------------------------------
def test_yesterday_reuses_offenses_and_the_asu_filter_with_only_a_new_date_window():
    chat, llm, transport = asu_chat()
    first_listing = transport.records_requests()[0]

    second = chat.ask("yesterday?")

    assert second["kind"] == "answer" and second["follow_up"] is True
    assert second["outcome"] == "success" and second["llm_calls"] == 0
    assert second["source"]["tool"] == OFFENSES and second["filter"] == ASU
    assert second["dates"] == {"phrase": "yesterday", "days": "2026-12-15", "matched_by": "Phoenix time"}
    # OFF-1 is at yesterday's first instant; OFF-4 (today, 00:00), OFF-5 (the day
    # before, 23:59) and OFF-6 (yesterday, not near ASU) do not match.
    assert second["record_ids"] == ["OFF-3", "OFF-2", "OFF-1"]
    assert "yesterday (2026-12-15)" in second["answer"]
    assert any(caveat.startswith("Coverage unconfirmed") for caveat in second["caveats"])

    listing = transport.records_requests()[1]
    assert isinstance(listing, ArcGISQueryRequest)
    assert listing.endpoint == first_listing.endpoint == GeneralOffensesTool.endpoint
    assert listing.filter_where == first_listing.filter_where == ASU
    assert listing.where == f"({ASU}) AND {YESTERDAY}"
    # Only the dates changed: same columns, sort and record limit as turn one.
    assert (listing.out_fields, listing.order_by_fields, listing.result_record_count) == (
        first_listing.out_fields, first_listing.order_by_fields, first_listing.result_record_count
    )
    assert len(llm.calls) == 2  # Turn one's routing and extraction only.


def test_only_thefts_keeps_asu_and_yesterday_and_the_count_follows_with_no_model_call():
    chat, llm, transport = asu_chat()
    chat.ask("yesterday?")

    third = chat.ask("only thefts")
    assert third["outcome"] == "success" and third["llm_calls"] == 0
    assert third["filter"] == f"({ASU}) AND {THEFT}"
    assert third["dates"]["days"] == "2026-12-15"
    assert third["record_ids"] == ["OFF-3", "OFF-1"]
    assert third["follow_up_edit"] == ["only thefts"]
    listing = transport.records_requests()[-1]
    assert listing.where == f"(({ASU}) AND {THEFT}) AND {YESTERDAY}"

    fourth = chat.ask("How many are there?")
    assert fourth["count"] == 2 and fourth["llm_calls"] == 0 and fourth["mode"] == "count"
    count = transport.records_requests()[-1]
    assert isinstance(count, ArcGISCountRequest)
    assert count.endpoint == listing.endpoint and count.where == listing.where
    assert count.params == {"where": listing.where, "returnCountOnly": "true", "f": "pjson"}
    assert len(llm.calls) == 2


def test_a_new_date_replaces_the_previous_window_instead_of_adding_to_it():
    chat, _, transport = asu_chat()
    chat.ask("yesterday?")

    today = chat.ask("what about today?")
    assert today["dates"]["days"] == "2026-12-16"
    assert today["record_ids"] == ["OFF-7", "OFF-4"]  # OFF-4 is at today's first instant.
    assert transport.records_requests()[-1].where == f"({ASU}) AND {TODAY}"
    assert today["follow_up_edit"] == ["dates: yesterday (2026-12-15) -> today (2026-12-16)"]


def test_a_date_and_a_category_in_one_follow_up():
    chat, _, transport = asu_chat()
    reply = chat.ask("just thefts yesterday")
    assert reply["record_ids"] == ["OFF-3", "OFF-1"] and reply["llm_calls"] == 0
    assert transport.records_requests()[-1].where == f"(({ASU}) AND {THEFT}) AND {YESTERDAY}"


def test_how_many_with_a_date_counts_the_previous_query_for_that_day():
    chat, _, transport = asu_chat()
    reply = chat.ask("How many yesterday?")
    assert reply["mode"] == "count" and reply["count"] == 3 and reply["llm_calls"] == 0
    assert transport.records_requests()[-1].where == f"({ASU}) AND {YESTERDAY}"


@pytest.mark.parametrize("follow_up", ["yesterday?", "What about yesterday?", "how about yesterday", "and yesterday?", "Show me yesterday's"])
def test_date_follow_up_paraphrases(follow_up):
    chat, _, transport = asu_chat()
    reply = chat.ask(follow_up)
    assert reply["follow_up"] is True and reply["record_ids"] == ["OFF-3", "OFF-2", "OFF-1"]
    assert transport.records_requests()[-1].where == f"({ASU}) AND {YESTERDAY}"


@pytest.mark.parametrize("follow_up", ["only thefts", "Just the thefts please", "thefts only", "OK, only theft?"])
def test_category_follow_up_paraphrases(follow_up):
    chat, _, transport = asu_chat()
    chat.ask("yesterday?")
    reply = chat.ask(follow_up)
    assert reply["follow_up"] is True and reply["record_ids"] == ["OFF-3", "OFF-1"]
    assert transport.records_requests()[-1].filter_where == f"({ASU}) AND {THEFT}"


def test_specific_categories_are_not_read_as_every_theft():
    chat, _, transport = asu_chat()
    reply = chat.ask("only car break-ins")
    assert reply["record_ids"] == ["OFF-3"]
    assert transport.records_requests()[-1].filter_where == (
        f"({ASU}) AND (OffenseCustom LIKE '%FROM MOTOR VEHICLE%' OR OffenseCustom LIKE '%FROM VEHICLE%')"
    )


# ------------------------------------------------------------------------------
# Clarifications: nothing is sent and the last valid context stays
# ------------------------------------------------------------------------------
@pytest.mark.parametrize("follow_up", ["yesterday?", "only thefts", "How many are there?"])
def test_follow_up_without_context_asks_for_clarification(follow_up):
    client, llm, transport = make_client([])
    reply = Chat(client).ask(follow_up)
    assert reply["kind"] == "clarification" and reply["follow_up"] is True
    assert "no earlier answer" in reply["message"]
    assert transport.requests == [] and llm.calls == []


def test_follow_up_after_broader_results_asks_for_clarification():
    client, llm, transport = make_client(
        [
            {"tool_name": OFFENSES, "reasoning": "offenses"},
            {"where": f"{ASU} AND OffenseCustom LIKE '%ROBBERY%'"},
            {"where": ASU},  # The zero-result relaxation.
        ]
    )
    chat = Chat(client)
    first = chat.ask("any robberies near ASU?")
    assert first["outcome"] == "success" and any("broader results" in c for c in first["caveats"])
    sent = len(transport.requests)

    for follow_up in ("yesterday?", "only thefts"):
        reply = chat.ask(follow_up)
        assert reply["kind"] == "clarification" and "broader results" in reply["message"]
    assert len(transport.requests) == sent and len(llm.calls) == 3


def test_category_for_another_dataset_is_refused_and_the_context_kept():
    client, llm, transport = make_client(
        [{"tool_name": CLOSURES, "reasoning": "closures"}, {"where": "StreetLocation LIKE '%UNIVERSITY%'"}]
    )
    chat = Chat(client)
    chat.ask("Show closures on University Drive this weekend.")
    sent = len(transport.requests)

    reply = chat.ask("only thefts")
    assert reply["kind"] == "clarification"
    assert "General Offenses" in reply["message"] and "Street Closures" in reply["message"]
    assert len(transport.requests) == sent

    count = chat.ask("How many are there?")
    assert count["source"]["tool"] == CLOSURES and count["filter"] == "StreetLocation LIKE '%UNIVERSITY%'"
    assert count["dates"]["phrase"] == "this weekend" and len(llm.calls) == 2


def test_a_second_category_on_the_same_field_is_ambiguous():
    chat, _, transport = asu_chat()
    chat.ask("only thefts")
    sent = len(transport.requests)

    reply = chat.ask("only burglaries")
    assert reply["kind"] == "clarification" and "already limited by OffenseCustom" in reply["message"]
    assert len(transport.requests) == sent
    assert chat.ask("yesterday?")["filter"] == f"({ASU}) AND {THEFT}"  # The theft context stayed.


def test_an_unsupported_date_keeps_the_context():
    chat, _, transport = asu_chat()
    sent = len(transport.requests)
    reply = chat.ask("what about last week?")
    assert reply["kind"] == "clarification" and "'last week' is not a supported date phrase" in reply["message"]
    assert len(transport.requests) == sent
    assert chat.ask("yesterday?")["record_ids"] == ["OFF-3", "OFF-2", "OFF-1"]


# ------------------------------------------------------------------------------
# Model-proposed narrowing: one LLM call, validated before dispatch
# ------------------------------------------------------------------------------
def test_model_narrowing_is_validated_and_applied():
    chat, llm, transport = asu_chat([{"action": "narrow", "where": "LocationTranslation LIKE '%Residence%'"}])
    chat.ask("yesterday?")
    reply = chat.ask("only the ones at homes")
    assert reply["outcome"] == "success" and reply["llm_calls"] == 1
    assert reply["record_ids"] == ["OFF-2"]
    assert transport.records_requests()[-1].filter_where == f"({ASU}) AND LocationTranslation LIKE '%Residence%'"
    assert "FOLLOW-UP EDIT" in llm.calls[-1][0]["content"] and ASU in llm.calls[-1][0]["content"]


@pytest.mark.parametrize(
    "reply, reason",
    [
        ({"action": "narrow", "where": "Latitude > 33"}, "cannot apply to"),  # A restricted field.
        ({"action": "narrow", "where": "OccurrenceDatetime > TIMESTAMP '2026-12-01 00:00:00'"}, "Dates are set"),
        ({"action": "narrow", "where": "CharacterArea LIKE '%Apache%'"}, "already limited by CharacterArea"),
        ({"action": "unclear"}, "does not clearly narrow"),
        ("not json", "could not be interpreted"),
    ],
)
def test_rejected_model_narrowing_sends_nothing_and_keeps_the_context(reply, reason):
    chat, _, transport = asu_chat([reply])
    sent = len(transport.requests)
    answer = chat.ask("only the ones near the stadium")
    assert answer["kind"] == "clarification" and reason in answer["message"]
    assert len(transport.requests) == sent
    assert chat.ask("yesterday?")["filter"] == ASU


# ------------------------------------------------------------------------------
# What counts as a follow-up
# ------------------------------------------------------------------------------
WEDNESDAY_DATE = date(2026, 12, 16)


@pytest.mark.parametrize(
    "message, kind",
    [
        ("yesterday?", EDIT),
        ("what about this weekend?", EDIT),
        ("And for 2026-12-14?", EDIT),
        ("only thefts", EDIT),
        ("shoplifting only", EDIT),
        ("How many yesterday?", EDIT),
        ("How many are there?", COUNT),
        ("only the ones at apartments", MODEL_EDIT),
        ("just those near Mill Ave", MODEL_EDIT),
        # New questions name their own subject.
        ("Any offenses near ASU yesterday?", None),
        ("How many thefts?", None),
        ("thefts yesterday?", None),
        ("Show closures on University Drive this weekend.", None),
        ("How many closures are on Mill Ave?", None),
        ("ok", None),
    ],
)
def test_classify_follow_up(message, kind):
    follow_up = classify_follow_up(message, WEDNESDAY_DATE, OFFENSE_CATEGORY_FILTERS)
    assert (follow_up.kind if follow_up else None) == kind


def test_category_conditions_follow_the_offense_prompt_rules():
    for category in OFFENSE_CATEGORY_FILTERS:
        for pattern in category.condition.replace("(", " ").split("'")[1::2]:
            assert pattern in GeneralOffensesTool.system_prompt, category.label
