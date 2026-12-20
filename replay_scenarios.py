#!/usr/bin/env python3
"""
Deterministic offline replay of ArcGIS scenarios through the real agent workflow.

Each JSON fixture in fixtures/replay/ scripts the LLM replies, lists every
ArcGIS request the agent must send with the response to serve for it, and
states the expected outcome. Running this file replays all scenarios with the
network blocked, prints one summary line per scenario, and exits 1 if any
expectation fails. The output is identical from run to run. Pass --show NAME
to print one scenario's full CLI output instead.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from dates_and_coverage import PHOENIX
from network_guard import network_blocked
from offline_fakes import ScriptedLLM
from run_municipal_agent import ArcGISQueryRequest, MunicipalAgent, TransportResponse, build_default_tool_registry

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "replay"

# Fixtures without "now" still run against a fixed clock, so no replay depends on the real date.
DEFAULT_REPLAY_NOW = datetime(2026, 12, 16, 10, 0, tzinfo=PHOENIX)


class ReplayMismatch(AssertionError):
    """The agent's traffic diverged from the fixture (unexpected or missing request or reply)."""


@dataclass(frozen=True)
class Exchange:
    endpoint: str
    params: Mapping[str, str]
    response: TransportResponse

    def describe(self) -> str:
        return f"{self.endpoint} {json.dumps(dict(self.params), sort_keys=True)}"


class ReplayArcGISTransport:
    """
    Serves fixture responses for exactly the expected requests, with no network fallback.

    A request matches an exchange when the endpoint and the whole parameter set
    are equal. Parameter order does not matter; every value, including where,
    orderByFields and outFields, must match exactly. Identical requests consume
    their exchanges in fixture order, so retries replay their responses in turn.
    """

    def __init__(self, exchanges: List[Exchange]) -> None:
        self._pending = list(exchanges)
        self.sent: List[ArcGISQueryRequest] = []

    def send(self, request: ArcGISQueryRequest, timeout: float) -> TransportResponse:
        self.sent.append(request)
        params = dict(request.params)
        for index, exchange in enumerate(self._pending):
            if exchange.endpoint == request.endpoint and dict(exchange.params) == params:
                del self._pending[index]
                return exchange.response
        expected = "; ".join(exchange.describe() for exchange in self._pending) or "none"
        raise ReplayMismatch(
            f"unexpected ArcGIS request #{len(self.sent)}: {request.endpoint} "
            f"{json.dumps(params, sort_keys=True)}; still expected: {expected}"
        )

    def assert_all_used(self) -> None:
        if self._pending:
            unused = "; ".join(exchange.describe() for exchange in self._pending)
            raise ReplayMismatch(f"{len(self._pending)} expected ArcGIS request(s) never sent: {unused}")


@dataclass(frozen=True)
class ReplayScenario:
    name: str
    description: str
    tool: Optional[str]  # None routes through the scripted LLM like a normal CLI run.
    query: str
    llm_replies: List[Any]
    exchanges: List[Exchange]
    expected: Dict[str, Any]
    now: datetime = DEFAULT_REPLAY_NOW
    # Stands in for a publisher that establishes its time extent as coverage.
    time_extent_confirms_coverage: bool = False


def load_scenario(path: Path) -> ReplayScenario:
    data = json.loads(path.read_text(encoding="utf-8"))
    exchanges = [
        Exchange(
            endpoint=item["request"]["endpoint"],
            params=item["request"]["params"],
            response=TransportResponse(
                status_code=item["response"]["status_code"],
                payload=item["response"].get("payload"),
            ),
        )
        for item in data["exchanges"]
    ]
    return ReplayScenario(
        name=path.stem,
        description=data["description"],
        tool=data.get("tool"),
        query=data["query"],
        llm_replies=data["llm_replies"],
        exchanges=exchanges,
        expected=data["expected"],
        now=datetime.fromisoformat(data["now"]) if "now" in data else DEFAULT_REPLAY_NOW,
        time_extent_confirms_coverage=data.get("time_extent_confirms_coverage", False),
    )


def load_scenarios(fixture_dir: Path = FIXTURE_DIR) -> List[ReplayScenario]:
    return [load_scenario(path) for path in sorted(fixture_dir.glob("*.json"))]


@dataclass
class ReplayResult:
    scenario: ReplayScenario
    result: Dict[str, Any]
    output: str
    sent: List[ArcGISQueryRequest]


def replay(scenario: ReplayScenario) -> ReplayResult:
    """Run one scenario through MunicipalAgent.run; raise ReplayMismatch if traffic diverges."""
    llm = ScriptedLLM(scenario.llm_replies)
    transport = ReplayArcGISTransport(scenario.exchanges)
    registry = build_default_tool_registry()
    for tool in registry.list_tools():
        tool.time_extent_confirms_coverage = scenario.time_extent_confirms_coverage
    agent = MunicipalAgent(llm=llm, registry=registry, transport=transport, clock=lambda: scenario.now)
    output = io.StringIO()
    with network_blocked(), contextlib.redirect_stdout(output):
        result = agent.run(scenario.query, explicit_tool_name=scenario.tool)
    transport.assert_all_used()
    if llm.unused_replies:
        raise ReplayMismatch(f"{llm.unused_replies} scripted LLM reply(ies) never requested")
    return ReplayResult(scenario, result, output.getvalue(), transport.sent)


def check_expectations(replayed: ReplayResult) -> List[str]:
    """Compare a replay with its fixture's "expected" block; return the differences."""
    expected, result = replayed.scenario.expected, replayed.result
    problems = []
    for key in ("outcome", "tool", "record_count", "count", "llm_calls", "arcgis_requests", "records"):
        if key in expected and result[key] != expected[key]:
            problems.append(f"{key}: expected {expected[key]!r}, got {result[key]!r}")
    if "coverage_status" in expected:
        actual = (result["coverage"] or {}).get("status")
        if actual != expected["coverage_status"]:
            problems.append(f"coverage status: expected {expected['coverage_status']!r}, got {actual!r}")
    if "broadened_from_where" in expected:
        actual = (result["broadened_from"] or {}).get("where")
        if actual != expected["broadened_from_where"]:
            problems.append(f"broadened_from where: expected {expected['broadened_from_where']!r}, got {actual!r}")
    for fragment in expected.get("detail_contains", []):
        if fragment not in result["detail"]:
            problems.append(f"detail is missing {fragment!r}: {result['detail']!r}")
    for fragment in expected.get("output_contains", []):
        if fragment not in replayed.output:
            problems.append(f"CLI output is missing {fragment!r}")
    return problems


def _requests_digest(sent: List[ArcGISQueryRequest]) -> str:
    serialized = json.dumps([[r.endpoint, r.params] for r in sent], sort_keys=True)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:12]


def show(name: str) -> int:
    matches = [scenario for scenario in load_scenarios() if scenario.name == name]
    if not matches:
        print(f"No replay scenario named {name!r} in {FIXTURE_DIR}", file=sys.stderr)
        return 2
    print(replay(matches[0]).output, end="")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Replay the offline ArcGIS scenarios.")
    parser.add_argument("--show", metavar="NAME", help="print one scenario's full CLI output")
    args = parser.parse_args()
    if args.show:
        return show(args.show)

    scenarios = load_scenarios()
    failures = 0
    for scenario in scenarios:
        try:
            replayed = replay(scenario)
            problems = check_expectations(replayed)
        except AssertionError as divergence:  # ReplayMismatch, or ScriptExhausted from the scripted LLM.
            replayed, problems = None, [f"{type(divergence).__name__}: {divergence}"]
        status = "FAIL" if problems else "PASS"
        failures += bool(problems)
        if replayed is None:
            print(f"{status} {scenario.name}")
        else:
            r = replayed.result
            print(
                f"{status} {scenario.name}: outcome={r['outcome']} tool={r['tool']} "
                f"llm_calls={r['llm_calls']} arcgis_requests={r['arcgis_requests']} "
                f"records={r['record_count']} requests_sha256={_requests_digest(replayed.sent)}"
            )
        for problem in problems:
            print(f"    {problem}")
    print(f"{failures} of {len(scenarios)} replay scenario(s) failed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
