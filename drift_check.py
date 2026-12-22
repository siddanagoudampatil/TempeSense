#!/usr/bin/env python3
"""
Live-data drift check: compare each public ArcGIS layer's metadata with the
stored contract (contracts/arcgis_layers.json).

It checks the field names and types TempeSense uses, the query capabilities it
relies on (Query, JSON, ordering, the record limit) and the UTC date reference
its TIMESTAMP filters assume. It reads metadata only and never rewrites the
contract.

Exit codes: 0 no drift; 1 drift a maintainer must act on; 2 a layer was
temporarily unavailable (5xx, timeout, network error, malformed body) and no
drift was found elsewhere.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

import requests

CONTRACT_PATH = Path(__file__).resolve().parent / "contracts" / "arcgis_layers.json"
USER_AGENT = "TempeSense-drift-check"
# ArcGIS error codes that mean the layer is gone, moved or no longer public:
# a maintainer must act, so these are drift rather than a temporary outage.
ACTIONABLE_ERROR_CODES = {400, 403, 404, 498, 499}

Fetch = Callable[[str], Mapping[str, Any]]


class SourceUnavailable(RuntimeError):
    """The layer could not be read for a reason that is likely temporary."""


class LayerGone(RuntimeError):
    """The service answered that the layer does not exist or is not public."""


@dataclass
class LayerReport:
    layer: str
    status: str  # "ok", "drift" or "unavailable"
    differences: List[str] = field(default_factory=list)
    error: Optional[str] = None


def fetch_metadata(url: str, attempts: int = 2, timeout: float = 20.0) -> Mapping[str, Any]:
    """Read a layer's metadata JSON, retrying once on temporary failures."""
    last_error = "no attempt made"
    for attempt in range(attempts):
        if attempt:
            time.sleep(5)
        try:
            response = requests.get(url, params={"f": "json"}, timeout=timeout, headers={"User-Agent": USER_AGENT})
        except requests.RequestException as error:
            last_error = f"request failed: {type(error).__name__}"
            continue
        if response.status_code in ACTIONABLE_ERROR_CODES:
            raise LayerGone(f"HTTP {response.status_code}")
        if response.status_code != 200:
            last_error = f"HTTP {response.status_code}"
            continue
        try:
            payload = response.json()
        except ValueError:
            last_error = "response is not JSON"
            continue
        if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
            code = payload["error"].get("code")
            message = payload["error"].get("message", "no message")
            if code in ACTIONABLE_ERROR_CODES:
                raise LayerGone(f"ArcGIS error {code}: {message}")
            last_error = f"ArcGIS error {code}: {message}"
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("fields"), list):
            last_error = "metadata has no fields list"
            continue
        return payload
    raise SourceUnavailable(last_error)


def compare(expected: Mapping[str, Any], metadata: Mapping[str, Any]) -> List[str]:
    """List each way the live metadata no longer meets the contract, phrased so it can be acted on."""
    differences = []
    live_types = {f.get("name"): f.get("type") for f in metadata.get("fields", []) if isinstance(f, dict)}
    for name, expected_type in expected["fields"].items():
        if name not in live_types:
            differences.append(f"field {name} ({expected_type}) is missing; queries, sorts or answers that use it will fail")
        elif live_types[name] != expected_type:
            differences.append(f"field {name} changed type from {expected_type} to {live_types[name]}")

    capabilities = {c.strip() for c in str(metadata.get("capabilities", "")).split(",")}
    for capability in expected["capabilities"]:
        if capability not in capabilities:
            differences.append(f"capability {capability} is no longer offered (capabilities: {metadata.get('capabilities')!r})")
    formats = {f.strip().upper() for f in str(metadata.get("supportedQueryFormats", "")).split(",")}
    for query_format in expected["query_formats"]:
        if query_format.upper() not in formats:
            differences.append(f"query format {query_format} is no longer supported")
    if expected["supports_advanced_queries"] and metadata.get("supportsAdvancedQueries") is not True:
        differences.append("supportsAdvancedQueries is no longer true; orderByFields may be ignored")
    advanced = metadata.get("advancedQueryCapabilities") or {}
    if expected["supports_order_by"] and advanced.get("supportsOrderBy") is not True:
        differences.append("advancedQueryCapabilities.supportsOrderBy is no longer true; sorting may be ignored")
    max_records = metadata.get("maxRecordCount")
    if not isinstance(max_records, int) or max_records < expected["min_max_record_count"]:
        differences.append(
            f"maxRecordCount is {max_records!r}, below the {expected['min_max_record_count']} records a listing may request"
        )
    time_zone = (metadata.get("dateFieldsTimeReference") or {}).get("timeZone")
    if time_zone != expected["date_time_zone"]:
        differences.append(
            f"date fields now use time zone {time_zone!r}, not {expected['date_time_zone']}; "
            "TIMESTAMP date filters would select the wrong hours"
        )
    return differences


def check(contract: Mapping[str, Any], fetch: Fetch = fetch_metadata) -> List[LayerReport]:
    reports = []
    for layer, expected in contract["layers"].items():
        try:
            metadata = fetch(expected["metadata_url"])
        except LayerGone as gone:
            reports.append(LayerReport(layer, "drift", [f"the layer is gone, moved or no longer public ({gone})"]))
            continue
        except SourceUnavailable as unavailable:
            reports.append(LayerReport(layer, "unavailable", error=str(unavailable)))
            continue
        differences = compare(expected, metadata)
        reports.append(LayerReport(layer, "drift" if differences else "ok", differences))
    return reports


def exit_code(reports: List[LayerReport]) -> int:
    if any(report.status == "drift" for report in reports):
        return 1
    return 2 if any(report.status == "unavailable" for report in reports) else 0


def format_report(reports: List[LayerReport]) -> str:
    lines = []
    for report in reports:
        if report.status == "ok":
            lines.append(f"OK          {report.layer}: matches the stored contract")
        elif report.status == "unavailable":
            lines.append(f"UNAVAILABLE {report.layer}: {report.error} (likely temporary; contract not checked)")
        else:
            lines.append(f"DRIFT       {report.layer}:")
            lines.extend(f"  - {difference}" for difference in report.differences)
    verdict = {0: "No drift.", 1: "Drift found: review it, then update the tools and the contract together.",
               2: "No drift found, but a layer was unavailable; the next run will check it again."}
    lines.append(verdict[exit_code(reports)])
    return "\n".join(lines) + "\n"


def candidate_contract(contract: Mapping[str, Any], fetch: Fetch = fetch_metadata) -> Dict[str, Any]:
    """The stored contract with field types taken from the live layers, for a maintainer to review."""
    updated = json.loads(json.dumps(contract))
    for expected in updated["layers"].values():
        live = {f["name"]: f["type"] for f in fetch(expected["metadata_url"])["fields"]}
        expected["fields"] = {name: live.get(name, "MISSING") for name in expected["fields"]}
    return updated


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--contract", type=Path, default=CONTRACT_PATH)
    parser.add_argument("--print-contract", action="store_true", help="print a candidate contract; never writes it")
    args = parser.parse_args(argv)
    contract = json.loads(args.contract.read_text(encoding="utf-8"))
    if args.print_contract:
        print(json.dumps(candidate_contract(contract), indent=2))
        return 0

    reports = check(contract)
    text = format_report(reports)
    print(text, end="")
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write("## ArcGIS drift check\n\n```\n" + text + "```\n")
    return exit_code(reports)


if __name__ == "__main__":
    sys.exit(main())
