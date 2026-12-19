#!/usr/bin/env python3
"""
Offline demo of TempeSense run outcomes.

Runs the real agent against a scripted LLM and a fake ArcGIS transport, so the
results are identical on every run and nothing touches the network. Prints the
outcome plus LLM and ArcGIS call counts for each scenario. Pass --verbose to
also show each run's full agent log.
"""

from __future__ import annotations

import argparse
import contextlib
import io
from dataclasses import dataclass
from typing import Any, Dict, List

from offline_fakes import (
    FakeArcGISTransport,
    ScriptedLLM,
    features_response,
    http_error_response,
)
from run_municipal_agent import MunicipalAgent

OFFENSES_TOOL = "query_tempe_general_offenses"


@dataclass
class Scenario:
    title: str
    llm_replies: List[Any]
    arcgis_replies: List[Any]


SCENARIOS = [
    Scenario(
        title="Successful run",
        llm_replies=[{"where": "CharacterArea LIKE '%DT%'", "result_record_count": 2}],
        arcgis_replies=[
            features_response(
                {"PrimaryKey": "GO-101", "OffenseCustom": "THEFT", "ObfuscatedAddress": "4XX S MILL AVE", "Latitude": 33.42},
                {"PrimaryKey": "GO-102", "OffenseCustom": "BURGLARY", "ObfuscatedAddress": "6XX S ASH AVE", "Latitude": 33.43},
            )
        ],
    ),
    Scenario(
        title="Rejected query",
        llm_replies=[
            {"where": "City = 'Tempe'"},
            {"where": "1=1", "out_fields": "PrimaryKey,Latitude,Longitude"},
        ],
        arcgis_replies=[],
    ),
    Scenario(
        title="Upstream failure (HTTP 503)",
        llm_replies=[{"where": "CharacterArea LIKE '%DT%'"}],
        arcgis_replies=[http_error_response(503)],
    ),
]


def run_scenario(scenario: Scenario, verbose: bool) -> Dict[str, Any]:
    agent = MunicipalAgent(
        llm=ScriptedLLM(scenario.llm_replies),
        transport=FakeArcGISTransport(scenario.arcgis_replies),
    )
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        result = agent.run("Recent offenses downtown", explicit_tool_name=OFFENSES_TOOL)
    if verbose:
        print(log.getvalue())
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--verbose", action="store_true", help="Show each run's full agent log.")
    args = parser.parse_args()

    rows = []
    for scenario in SCENARIOS:
        result = run_scenario(scenario, args.verbose)
        rows.append((scenario.title, result))

    print(f"{'Scenario':<28} | {'Outcome':<15} | {'LLM calls':>9} | {'ArcGIS requests':>15} | {'Records':>7}")
    print(f"{'-' * 28}-+-{'-' * 15}-+-{'-' * 9}-+-{'-' * 15}-+-{'-' * 7}")
    for title, result in rows:
        print(
            f"{title:<28} | {result['outcome']:<15} | {result['llm_calls']:>9} | "
            f"{result['arcgis_requests']:>15} | {result['record_count']:>7}"
        )
    print()
    for title, result in rows:
        print(f"{title}: {result['detail']}")


if __name__ == "__main__":
    main()
