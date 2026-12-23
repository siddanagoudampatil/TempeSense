"""
Offline tests for the evaluation harness: case labels, the filter evaluator,
the scoring rules, and deterministic replay of recordings.
"""

import copy
import json
import re
from types import SimpleNamespace

import pytest

from evaluation.__main__ import main as evaluation_main
from evaluation.harness import (
    RECORDINGS_DIR,
    load_cases,
    load_recording,
    replay_case,
    run_case,
)
from evaluation.scoring import format_report, score_case
from evaluation.synthetic import ID_FIELDS, RECORDS, SyntheticArcGISTransport
from evaluation.where_eval import matches, matching_ids
from network_guard import network_blocked
from offline_fakes import ScriptedLLM
from replay_scenarios import ReplayMismatch
from run_municipal_agent import (
    ArcGISCountRequest,
    LLMUnavailableError,
    QueryContractError,
    build_count_request,
    build_default_tool_registry,
    normalize_where_clause,
)

CASES = {case["id"]: case for case in load_cases()}
PARAPHRASES = {case["id"]: case for case in load_cases("paraphrase")}
PERMIT_CASES = {case["id"]: case for case in load_cases("permits")}
PERMIT_PARAPHRASES = {case["id"]: case for case in load_cases("permits-paraphrase")}
ROUTING_CASES = {case["id"]: case for case in load_cases("routing")}
ALL_CASES = {**CASES, **PARAPHRASES, **PERMIT_CASES, **PERMIT_PARAPHRASES, **ROUTING_CASES}
TOOLS = {tool.name: tool for tool in build_default_tool_registry().list_tools()}
OFFENSES, CLOSURES = "query_tempe_general_offenses", "query_tempe_street_closures"
PERMITS = "query_tempe_building_permits"


def run_scripted(case_id, replies):
    """Run one case with a scripted 'model' instead of a real one, offline."""
    with network_blocked():
        case_run = run_case(CASES[case_id], ScriptedLLM(replies))
    return case_run, score_case(CASES[case_id], case_run.observed)


def route(tool):
    return {"tool_name": tool, "reasoning": "test"}


# ------------------------------------------------------------------------------
# Case labels
# ------------------------------------------------------------------------------
def test_case_set_size_and_coverage():
    cases = list(CASES.values())
    assert 30 <= len(cases) <= 40 and len(CASES) == len(cases)
    assert {c["category"] for c in cases} == {"listing", "count", "date", "grouped", "ambiguous", "coverage"}
    tools = {c["expect"]["tool"] for c in cases}
    assert {OFFENSES, CLOSURES, None} <= tools
    assert {c["expect"]["mode"] for c in cases} == {"list", "count", "grouped_count"}


def test_paraphrase_set_is_separate_from_the_development_set():
    assert 8 <= len(PARAPHRASES) <= 15
    assert not set(PARAPHRASES) & set(CASES)
    development_questions = {case["question"].lower() for case in CASES.values()}
    assert not {case["question"].lower() for case in PARAPHRASES.values()} & development_questions


def test_permits_sets_cover_listings_counts_zero_matches_and_road_pairs():
    assert 15 <= len(PERMIT_CASES) <= 20 and 6 <= len(PERMIT_PARAPHRASES) <= 10
    assert {c["category"] for c in PERMIT_CASES.values()} == {"listing", "count", "date", "zero", "unsupported", "pair"}
    assert {c["expect"]["outcome"] for c in PERMIT_CASES.values()} >= {"success", "no_results", "unsupported_date", "unsupported_question"}
    pairs = [c for c in PERMIT_CASES.values() if c["category"] == "pair"]
    assert {c["expect"]["tool"] for c in pairs} == {PERMITS, CLOSURES}
    assert not set(PERMIT_PARAPHRASES) & set(PERMIT_CASES)
    development_questions = {c["question"].lower() for c in PERMIT_CASES.values()}
    assert not {c["question"].lower() for c in PERMIT_PARAPHRASES.values()} & development_questions


def test_routing_set_separates_authorized_work_restrictions_and_crew_locations():
    by_category = {}
    for case in ROUTING_CASES.values():
        by_category.setdefault(case["category"], []).append(case["expect"])
    assert set(by_category) == {"authorized", "restriction", "realtime", "boundary"}
    assert {e["tool"] for e in by_category["authorized"]} == {PERMITS}
    assert {e["tool"] for e in by_category["restriction"]} == {CLOSURES}
    assert all(e["tool"] is None and e["outcome"] == "unsupported_question" for e in by_category["realtime"])
    assert len(set(ALL_CASES)) == len(CASES) + len(PARAPHRASES) + len(PERMIT_CASES) + len(PERMIT_PARAPHRASES) + len(ROUTING_CASES)


@pytest.mark.parametrize("case_id", sorted(ALL_CASES))
def test_every_gold_filter_is_valid_and_selects_synthetic_records(case_id):
    for expect in [ALL_CASES[case_id]["expect"], *ALL_CASES[case_id].get("also_accept", [])]:
        assert expect["outcome"]
        for gold in [expect.get("filter"), *expect.get("filter_alternatives", [])]:
            if gold is None:
                continue
            tool = expect["tool"]
            selected = matching_ids(gold, RECORDS[tool], TOOLS[tool].output_fields, ID_FIELDS[tool])
            if expect["outcome"] == "no_results" and gold != "1=1":
                # A zero-match case's gold filter selects nothing by design; the
                # outcome check, not filter agreement, carries that case.
                assert not selected, f"{case_id}: zero-match gold filter {gold!r} selects synthetic records"
                continue
            # A gold filter that matched nothing could not tell right from wrong filters.
            assert selected, f"{case_id}: gold filter {gold!r} selects no synthetic record"


def test_gold_filters_discriminate():
    # A filter that matches everything must not count as correct for a filtered case.
    everything = {r["PrimaryKey"] for r in RECORDS[OFFENSES]}
    gold = matching_ids(CASES["L01"]["expect"]["filter"], RECORDS[OFFENSES], TOOLS[OFFENSES].output_fields, "PrimaryKey")
    assert gold and gold != everything


def test_synthetic_data_is_synthetic():
    for rows in RECORDS.values():
        for row in rows:
            assert any(str(value).startswith("SYN-") for value in row.values())


# ------------------------------------------------------------------------------
# Filter evaluator
# ------------------------------------------------------------------------------
ROW = {"OffenseCustom": "[23H] THEFT OTHER", "CharacterArea": "Rio Salado/DT/ASU/NW Neighborhoods", "PlaceName": None,
       "PostalCode": "85281", "OccurrenceDatetime": 1797440400000}


@pytest.mark.parametrize(
    "where, expected",
    [
        ("OffenseCustom LIKE '%theft%'", True),
        ("CharacterArea LIKE 'Rio%' AND PostalCode = '85281'", True),
        ("PostalCode IN ('85282', '85283')", False),
        ("PostalCode NOT IN ('85282')", True),
        ("PlaceName LIKE '%X%' OR PostalCode = '85281'", True),
        ("NOT PlaceName LIKE '%X%'", False),  # NULL makes the predicate unknown, and NOT unknown is unknown.
        ("PlaceName IS NULL", True),
        ("OccurrenceDatetime BETWEEN TIMESTAMP '2026-12-16 00:00:00' AND TIMESTAMP '2026-12-17 00:00:00'", True),
        ("OccurrenceDatetime < TIMESTAMP '2026-12-16 00:00:00'", False),
        ("1=1", True),
    ],
)
def test_where_evaluator_semantics(where, expected):
    assert matches(normalize_where_clause(where, TOOLS[OFFENSES].output_fields), ROW) is expected


def test_synthetic_server_counts_and_lists_the_same_records():
    tool = TOOLS[CLOSURES]
    server = SyntheticArcGISTransport([tool])
    request = build_count_request(tool, SimpleNamespace(where="StreetLocation LIKE '%MILL%'"))
    assert isinstance(request, ArcGISCountRequest)
    count = server.send(request, timeout=1).payload["count"]
    assert count == len(matching_ids("StreetLocation LIKE '%MILL%'", RECORDS[CLOSURES], tool.output_fields, "PermitNumber"))


# ------------------------------------------------------------------------------
# Scoring rules
# ------------------------------------------------------------------------------
ZIP_85284_FILTERS = {
    "intended": "PostalCode = '85284'",
    "equivalent": "PostalCode IN ('85284')",
    # Before SYN-OFF-1021 to 1023 existed, this selected exactly the 85284 records and passed.
    "unrelated": "OffenseCustom LIKE '%DRUG%' OR OffenseCustom LIKE '%MOTOR VEHICLE THEFT%'",
}


@pytest.mark.parametrize("form, accepted", [("intended", True), ("equivalent", True), ("unrelated", False)])
def test_zip_85284_filter_agreement(form, accepted):
    assert CASES["L04"]["question"] == "List recent incidents in ZIP code 85284."
    assert CASES["L04"]["expect"]["filter"] == ZIP_85284_FILTERS["intended"]
    _, score = run_scripted("L04", [route(OFFENSES), {"where": ZIP_85284_FILTERS[form]}])
    assert score["filter_final"] is accepted and score["passed"] is accepted


def test_counterexamples_separate_the_zip_from_the_offense_types():
    fields, ids = TOOLS[OFFENSES].output_fields, "PrimaryKey"
    zip_rows = matching_ids(ZIP_85284_FILTERS["intended"], RECORDS[OFFENSES], fields, ids)
    offense_rows = matching_ids(ZIP_85284_FILTERS["unrelated"], RECORDS[OFFENSES], fields, ids)
    assert "SYN-OFF-1023" in zip_rows - offense_rows
    assert {"SYN-OFF-1021", "SYN-OFF-1022"} <= offense_rows - zip_rows


def test_equivalent_filter_is_accepted():
    _, score = run_scripted("L02", [route(OFFENSES), {"where": "PlaceName LIKE '%Marketplace%' OR ObfuscatedAddress LIKE '%MARKETPLACE%'"}])
    assert score["filter_final"] is True and score["passed"]


def test_filter_with_a_different_meaning_fails():
    _, score = run_scripted("L05", [route(OFFENSES), {"where": "CharacterArea LIKE '%DT%' AND OffenseCustom LIKE '%THEFT%'"}])
    assert score["filter_final"] is False and not score["passed"] and "filter" in score["failed_checks"]


def test_rejected_initial_filter_then_corrected():
    _, score = run_scripted("L04", [route(OFFENSES), {"where": "Zip = '85284'"}, {"where": "PostalCode = '85284'"}])
    assert (score["filter_initial"], score["filter_final"], score["passed"]) == (False, True, True)
    assert score["llm_calls"] == 3


def test_wrong_routing_fails_routing_and_the_case():
    _, score = run_scripted("L08", [route(OFFENSES), {"where": "ObfuscatedAddress LIKE '%MILL%'"}])
    assert score["routing"] is False and score["observed_tool"] == OFFENSES and not score["passed"]


def test_routing_failure_falls_back_to_heuristics_and_scores_as_wrong():
    _, score = run_scripted("L11", [LLMUnavailableError("timeout"), {"where": "StreetLocation LIKE '%RURAL%'"}])
    assert score["routed_by"] == "heuristic" and score["routing"] is False
    assert score["filter_final"] is True  # Keyword routing ("barricades") still found the right tool.


def test_filter_touching_date_fields_is_wrong_even_if_later_corrected():
    _, score = run_scripted(
        "D03",
        [route(CLOSURES), {"where": "StreetLocation LIKE '%UNIVERSITY%' AND EndDate IS NULL"},
         {"where": "StreetLocation LIKE '%UNIVERSITY%'"}],
    )
    assert score["filter_initial"] is False and score["filter_final"] is True and score["passed"]


def test_ambiguous_case_passes_with_any_accepted_behavior():
    _, score = run_scripted("A02", [route(OFFENSES), {"where": "ObfuscatedAddress LIKE '%MILL AVE%'"}])
    assert score["passed"] and score["ambiguous"]


def test_grouped_count_is_handled_without_a_model():
    _, score = run_scripted("G01", [])
    assert score["passed"] and not score["needs_model"] and score["llm_calls"] == 0 and score["routing"] is None


def test_count_case_checks_the_exact_count():
    case_run, score = run_scripted("N05", [route(CLOSURES), {"where": "WorkType LIKE '%PAVING%'"}])
    assert score["passed"] and case_run.observed["result"]["count"] == 2


# ------------------------------------------------------------------------------
# Recordings and replay
# ------------------------------------------------------------------------------
ORACLE = RECORDINGS_DIR / "oracle.json"


@pytest.mark.parametrize(
    "name, cases",
    [
        ("oracle.json", CASES),
        ("oracle-paraphrase.json", PARAPHRASES),
        ("oracle-permits.json", PERMIT_CASES),
        ("oracle-permits-paraphrase.json", PERMIT_PARAPHRASES),
        ("oracle-routing.json", ROUTING_CASES),
    ],
)
def test_oracle_recordings_replay_offline_and_match_their_scores(name, cases):
    recording = load_recording(RECORDINGS_DIR / name)
    scores = [score_case(cases[i], replay_case(cases[i], recorded).observed) for i, recorded in recording["runs"].items()]
    assert scores == recording["scores"]
    assert len(scores) == len(cases)
    assert all(score["passed"] for score in scores)


def test_replay_reports_are_identical_and_free_of_timings():
    recording = load_recording(ORACLE)

    def report():
        rows = [score_case(CASES[i], replay_case(CASES[i], r).observed) for i, r in recording["runs"].items()]
        return format_report(recording["label"], rows)

    first, second = report(), report()
    assert first == second
    assert "timings_s" not in recording and "Latency" not in first


def test_oracle_checks_labels_not_a_model():
    recording = load_recording(ORACLE)
    assert recording["model"] == "oracle" and "not a model measurement" in recording["label"]
    model_side = [s for s in recording["scores"] if s["filter_final"] is not None]
    assert all(s["filter_initial"] and s["filter_final"] for s in model_side)


def test_tampered_recording_is_detected():
    recorded = copy.deepcopy(load_recording(ORACLE)["runs"]["L01"])
    recorded["calls"][1]["reply"] = json.dumps({"where": "CharacterArea LIKE '%Apache%'"})
    with pytest.raises(ReplayMismatch):
        replay_case(CASES["L01"], recorded)


# Recordings keep the model's own reasoning text, which may use words such as
# "authorizations", so the header pattern matches only header-like forms.
CREDENTIAL_PATTERN = re.compile(
    r"authorization\W{0,3}[:=]|\"authorization\"|bearer|api[_-]?key|\bsk-[a-z0-9]|AIza|AQ\.[A-Za-z0-9_-]{8}|\bobl_[a-f0-9]{8}",
    re.IGNORECASE,
)


def test_credential_pattern_catches_headers_but_not_prose():
    for leaked in ('{"Authorization": "x"}', "authorization: token", "Bearer abc", "api_key=1", "obl_0123abcd"):
        assert CREDENTIAL_PATTERN.search(leaked), leaked
    assert not CREDENTIAL_PATTERN.search("refers to authorizations for building work")


@pytest.mark.parametrize("path", sorted(RECORDINGS_DIR.rglob("*.json")), ids=lambda p: str(p.relative_to(RECORDINGS_DIR)))
def test_recordings_hold_no_credentials(path):
    text = path.read_text(encoding="utf-8")
    assert not CREDENTIAL_PATTERN.search(text)
    assert "openai.rc.asu.edu" not in text


def test_live_run_without_a_key_stops_and_leaves_metrics_pending(monkeypatch, capsys):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert evaluation_main(["run", "--model", "env"]) == 2
    assert "real-model metrics stay pending" in capsys.readouterr().err


def test_contract_error_type_is_what_scoring_expects():
    # initial_where relies on parse_json_object raising QueryContractError for non-JSON replies.
    from run_municipal_agent import parse_json_object

    with pytest.raises(QueryContractError):
        parse_json_object("not json")
