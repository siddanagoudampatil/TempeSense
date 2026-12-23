"""
The interpretation step's evaluation: evaluation/intent_cases.json run as chat
turns through conversation.answer_turn.

Each case starts from its labeled previous answer (none, an ASU offenses
listing, or a University Drive closures listing for this weekend) and is
scored on intent, outcome (reply, answer or clarify) and, for data questions,
the source reached. Queries go to the synthetic ArcGIS server, so nothing
touches the live layers. With no model, the rules decide what they can and
every case that needs the model ends as a clarification; with the configured
model, the whole turn runs as in the live chat.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

from conversation import Session, answer_turn
from dates_and_coverage import DateWindow
from evaluation.harness import EVALUATION_DIR
from evaluation.synthetic import SyntheticArcGISTransport
from run_municipal_agent import (
    AnswerMode,
    LLMUnavailableError,
    MunicipalAgent,
    QueryContext,
    build_default_tool_registry,
)
from webapp.demo import DEMO_NOW

CASES_PATH = EVALUATION_DIR / "intent_cases.json"
OUTCOMES = {"reply": "reply", "clarification": "clarify", "answer": "answer"}
CONTEXTS: Dict[str, Optional[QueryContext]] = {
    "none": None,
    "asu": QueryContext(
        "query_tempe_general_offenses", "CharacterArea LIKE '%ASU%'", None, mode=AnswerMode.LIST,
        out_fields="PrimaryKey,OffenseCustom,CharacterArea,OccurrenceDatetime",
        order_by_fields="OBJECTID DESC", result_record_count=5,
    ),
    "closures": QueryContext(
        "query_tempe_street_closures", "StreetLocation LIKE '%UNIVERSITY%'",
        DateWindow(date(2026, 12, 19), date(2026, 12, 20), "this weekend"), mode=AnswerMode.LIST,
        out_fields="PermitNumber,StreetLocation,StartDate,EndDate", order_by_fields="OBJECTID DESC", result_record_count=5,
    ),
}


class NoModel:
    """Stands in for a missing model: every call fails, so only the rules decide."""

    name = "none (rules only)"

    def complete(self, messages, timeout):
        raise LLMUnavailableError("no model configured for this run")


class _CountingTransport:
    def __init__(self) -> None:
        self._server = SyntheticArcGISTransport(build_default_tool_registry().list_tools())
        self.requests: List[Any] = []

    def send(self, request, timeout):
        self.requests.append(request)
        return self._server.send(request, timeout)


def load_intent_cases(path: Path = CASES_PATH) -> List[Dict[str, Any]]:
    return json.loads(path.read_text(encoding="utf-8"))["cases"]


def run_case(case: Dict[str, Any], llm: Any) -> Dict[str, Any]:
    """One case as one chat turn; returns what happened and whether it matches the labels."""
    transport = _CountingTransport()
    agent = MunicipalAgent(llm=llm, registry=build_default_tool_registry(), transport=transport, clock=lambda: DEMO_NOW)
    session = Session(CONTEXTS[case["context"]])
    turn = answer_turn(agent, session, case["question"])
    result = turn.get("result") or {}
    observed = {
        "intent": turn["intent"],
        "outcome": OUTCOMES[turn["kind"]],
        "dataset": result.get("tool"),
    }
    expected = case["expect"]
    checks = {key: observed[key] == value for key, value in expected.items()}
    endpoints = agent.registry.registered_urls()
    return {
        "id": case["id"],
        "question": case["question"],
        "expected": expected,
        "observed": observed,
        "interpreted_by": turn["interpreted_by"],
        "llm_calls": turn["interpretation_llm_calls"] + result.get("llm_calls", turn.get("llm_calls", 0)),
        "arcgis_requests": len(transport.requests),
        "only_registered_endpoints": all(request.endpoint in endpoints for request in transport.requests),
        "passed": all(checks.values()),
        "message": turn.get("message"),
        "query_outcome": result.get("outcome"),
        "filter": result.get("filter"),
    }


def format_intent_report(results: List[Dict[str, Any]], model_name: str) -> str:
    lines = [f"Interpretation evaluation ({model_name}): {sum(r['passed'] for r in results)}/{len(results)} passed"]
    by_intent: Dict[str, List[Dict[str, Any]]] = {}
    for result in results:
        by_intent.setdefault(result["expected"]["intent"], []).append(result)
    for intent, group in by_intent.items():
        lines.append(f"  {intent}: {sum(r['passed'] for r in group)}/{len(group)}")
    by_rules = [r for r in results if r["interpreted_by"] == "rules"]
    lines.append(f"  decided by rules: {len(by_rules)}/{len(results)}, {sum(r['passed'] for r in by_rules)} of them passed")
    lines.append(f"  LLM calls: {sum(r['llm_calls'] for r in results)}; ArcGIS requests: {sum(r['arcgis_requests'] for r in results)}")
    lines.append(f"  every request went to a registered layer: {all(r['only_registered_endpoints'] for r in results)}")
    lines.append("")
    for r in results:
        mark = "PASS" if r["passed"] else "FAIL"
        lines.append(
            f"  {mark} {r['id']} [{r['interpreted_by']}] {r['question']!r}: expected {r['expected']}, got "
            f"{ {k: r['observed'][k] for k in r['expected']} } (LLM {r['llm_calls']}, ArcGIS {r['arcgis_requests']})"
        )
        if not r["passed"]:
            detail = r["filter"] if r["observed"]["outcome"] == "answer" else (r["message"] or "")[:140]
            lines.append(f"       {detail}")
    return "\n".join(lines)
