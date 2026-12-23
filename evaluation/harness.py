"""
Run evaluation cases through the real MunicipalAgent, record what was said and
sent, and replay a recording offline.

A recording holds, per case, every LLM reply and every ArcGIS exchange, so a
replay feeds the same replies to the agent through the M2 replay transport and
needs neither the network nor credentials. Timings are stored separately and
never enter the scored results.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from evaluation.scoring import initial_where
from evaluation.synthetic import SyntheticArcGISTransport
from network_guard import network_blocked
from offline_fakes import ScriptedLLM
from replay_scenarios import Exchange, ReplayArcGISTransport, ReplayMismatch
from run_municipal_agent import (
    ArcGISCountRequest,
    ArcGISQueryRequest,
    ChatModel,
    LLMUnavailableError,
    MunicipalAgent,
    QueryContractError,
    TransportResponse,
    build_default_tool_registry,
    parse_json_object,
)

EVALUATION_DIR = Path(__file__).resolve().parent
# Each development set is used to build and check the harness and tools; each
# paraphrase set is held apart so a real model's results on it are reported
# separately. The permits sets were labeled before the permits tool was tuned.
CASE_SETS = {
    "development": EVALUATION_DIR / "cases.json",
    "paraphrase": EVALUATION_DIR / "paraphrases.json",
    "permits": EVALUATION_DIR / "permits_cases.json",
    "permits-paraphrase": EVALUATION_DIR / "permits_paraphrases.json",
    "routing": EVALUATION_DIR / "routing_cases.json",
}
RECORDINGS_DIR = EVALUATION_DIR / "recordings"
ROUTING_PROMPT_PREFIX = "You are the perception and intent routing engine"


def load_cases(case_set: str = "development") -> List[Dict[str, Any]]:
    document = json.loads(CASE_SETS[case_set].read_text(encoding="utf-8"))
    return [{"now": document["now"], **case} for case in document["cases"]]


def cases_digest(case_set: str = "development") -> str:
    return hashlib.sha256(CASE_SETS[case_set].read_bytes()).hexdigest()[:16]


# ------------------------------------------------------------------------------
# Recording wrappers
# ------------------------------------------------------------------------------
class RecordingChatModel:
    """Passes calls to a ChatModel and records each call's kind and reply (or error)."""

    def __init__(self, model: ChatModel) -> None:
        self._model = model
        self.name = getattr(model, "name", "model")
        self.calls: List[Dict[str, Any]] = []

    def complete(self, messages: List[Dict[str, str]], timeout: float) -> str:
        kind = "route" if messages[0]["content"].startswith(ROUTING_PROMPT_PREFIX) else "extract"
        try:
            reply = self._model.complete(messages, timeout)
        except LLMUnavailableError as error:
            self.calls.append({"kind": kind, "error": str(error)})
            raise
        self.calls.append({"kind": kind, "reply": reply})
        return reply


class RecordingTransport:
    """Passes requests to a transport and records each exchange in the replay format."""

    def __init__(self, transport: Any) -> None:
        self._transport = transport
        self.sent: List[Any] = []
        self.exchanges: List[Dict[str, Any]] = []

    def send(self, request: Any, timeout: float) -> TransportResponse:
        self.sent.append(request)
        response = self._transport.send(request, timeout)
        self.exchanges.append(
            {
                "request": {"endpoint": request.endpoint, "params": dict(request.params)},
                "response": {"status_code": response.status_code, "payload": response.payload},
            }
        )
        return response


class OracleModel:
    """
    Answers from the case labels: the expected tool for routing and the gold
    filter for every extraction. It checks that labels, synthetic data and the
    scorer agree; its results are not a measurement of any model.
    """

    name = "oracle (label-derived replies)"

    def __init__(self, case: Mapping[str, Any]) -> None:
        self._expect = case["expect"]

    def complete(self, messages: List[Dict[str, str]], timeout: float) -> str:
        if messages[0]["content"].startswith(ROUTING_PROMPT_PREFIX):
            return json.dumps({"tool_name": self._expect.get("tool"), "reasoning": "label"})
        return json.dumps({"where": self._expect.get("filter", "1=1")})


# ------------------------------------------------------------------------------
# Running and replaying cases
# ------------------------------------------------------------------------------
@dataclass
class CaseRun:
    case_id: str
    calls: List[Dict[str, Any]]
    exchanges: List[Dict[str, Any]]
    observed: Dict[str, Any]
    output: str
    latency_s: Optional[float] = None


def _agent(case: Mapping[str, Any], llm: Any, transport: Any) -> MunicipalAgent:
    registry = build_default_tool_registry()
    for tool in registry.list_tools():
        tool.time_extent_confirms_coverage = bool(case.get("confirms_coverage"))
    now = datetime.fromisoformat(case["now"])
    return MunicipalAgent(registry=registry, llm=llm, transport=transport, clock=lambda: now)


def run_case(case: Mapping[str, Any], model: ChatModel) -> CaseRun:
    """Run one case against the synthetic server with the given model, recording everything."""
    llm = RecordingChatModel(model)
    tools = build_default_tool_registry().list_tools()
    transport = RecordingTransport(SyntheticArcGISTransport(tools, case.get("metadata")))
    output = io.StringIO()
    started = time.perf_counter()
    with contextlib.redirect_stdout(output):
        result = _agent(case, llm, transport).run(case["question"])
    latency = time.perf_counter() - started
    return CaseRun(
        case["id"], llm.calls, transport.exchanges, observe(result, llm.calls, transport.sent), output.getvalue(), latency
    )


def replay_case(case: Mapping[str, Any], recorded: Mapping[str, Any]) -> CaseRun:
    """Feed a case's recorded replies and ArcGIS responses back through the agent, offline."""
    replies = [
        LLMUnavailableError(call["error"]) if "error" in call else call["reply"] for call in recorded["calls"]
    ]
    scripted = ScriptedLLM(replies)
    llm = RecordingChatModel(scripted)
    exchanges = [
        Exchange(
            endpoint=item["request"]["endpoint"],
            params=item["request"]["params"],
            response=TransportResponse(item["response"]["status_code"], item["response"]["payload"]),
        )
        for item in recorded["exchanges"]
    ]
    transport = ReplayArcGISTransport(exchanges)
    output = io.StringIO()
    with network_blocked(), contextlib.redirect_stdout(output):
        result = _agent(case, llm, transport).run(case["question"])
    transport.assert_all_used()
    if scripted.unused_replies:
        raise ReplayMismatch(f"{case['id']}: {scripted.unused_replies} recorded LLM reply(ies) never requested")
    return CaseRun(case["id"], llm.calls, recorded["exchanges"], observe(result, llm.calls, transport.sent), output.getvalue())


def observe(result: Dict[str, Any], calls: List[Mapping[str, Any]], sent: List[Any]) -> Dict[str, Any]:
    """What the scorer needs from one run."""
    records_requests = [r for r in sent if isinstance(r, (ArcGISQueryRequest, ArcGISCountRequest))]
    return {
        "result": result,
        "routed_by": _routed_by(result, calls),
        "initial_where": initial_where(list(calls)),
        "final_where": records_requests[0].filter_where if records_requests else None,
    }


def _routed_by(result: Mapping[str, Any], calls: List[Mapping[str, Any]]) -> str:
    route_calls = [call for call in calls if call["kind"] == "route"]
    if not route_calls:
        return "none"
    try:
        chosen = parse_json_object(route_calls[0].get("reply") or "").get("tool_name")
    except QueryContractError:
        chosen = None
    return "model" if chosen is not None and chosen == result["tool"] else "heuristic"


# ------------------------------------------------------------------------------
# Recordings
# ------------------------------------------------------------------------------
def build_recording(
    label: str, case_set: str, model_name: str, runs: List[CaseRun], scores: List[Dict[str, Any]], timed: bool
) -> Dict[str, Any]:
    recording = {
        "label": label,
        "case_set": case_set,
        "model": model_name,
        "cases_sha256": cases_digest(case_set),
        "runs": {run.case_id: {"calls": run.calls, "exchanges": run.exchanges} for run in runs},
        "scores": scores,
    }
    if timed:
        # Wall-clock timings of a real model: reported, never compared or used in scoring.
        recording["timings_s"] = {run.case_id: round(run.latency_s, 3) for run in runs}
    return recording


def save_recording(recording: Mapping[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(recording, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def load_recording(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))
