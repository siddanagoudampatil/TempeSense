"""
Scoring rules for one evaluated case, fixed before any model is run.

- Routing: the model's routing reply named the expected tool and the run used
  it. A heuristic fallback after a failed routing call scores as wrong. Not
  applicable when no routing happens (a grouped count is refused first).
- Mode: the run's answer mode (list, count, grouped_count) equals the label.
  Modes come from CLI rules, not the model.
- Filter agreement on synthetic data: a filter agrees when it selects exactly
  the same synthetic records of the expected tool as the gold filter or one of
  its accepted alternatives. This measures agreement on this dataset, not
  equivalence in meaning; counterexample rows keep likely confusions apart. The agent's date predicate is not part of the comparison.
  "Initial" is the filter in the model's first extraction reply, scored wrong
  if the query contract rejects it; "final" is the filter of the first records
  or count request actually sent, after any guardrail correction.
- Outcome: the run's outcome equals the label.
- End-to-end pass: tool, mode, final filter (when labeled), outcome, and every
  labeled detail hold: dates, coverage status, text in the answer or detail,
  the exact count (gold filter plus dates over the synthetic data), and for
  listings, that every returned record matches the gold filter and dates and
  at least one is returned when any exists.
- Ambiguous cases pass if the run meets the label or any one complete
  behavior listed in "also_accept".
"""

from __future__ import annotations

import statistics
from datetime import date
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Set

from evaluation.synthetic import ID_FIELDS, RECORDS
from evaluation.where_eval import matches
from run_municipal_agent import (
    QueryContractError,
    build_count_request,
    build_default_tool_registry,
    parse_json_object,
)
from dates_and_coverage import DateWindow

_TOOLS = {tool.name: tool for tool in build_default_tool_registry().list_tools()}


def score_case(case: Mapping[str, Any], observed: Mapping[str, Any]) -> Dict[str, Any]:
    """Score one run against the case's expected behavior and any accepted alternatives."""
    expectations = [case["expect"], *case.get("also_accept", [])]
    attempts = [_score_against(expect, observed) for expect in expectations]
    best = next((a for a in attempts if a["passed"]), attempts[0])
    return {
        "id": case["id"],
        "category": case["category"],
        "ambiguous": bool(case.get("also_accept")),
        "needs_model": case["expect"]["tool"] is not None or bool(case.get("also_accept")),
        **best,
        "llm_calls": observed["result"]["llm_calls"],
        "arcgis_requests": observed["result"]["arcgis_requests"],
    }


def _score_against(expect: Mapping[str, Any], observed: Mapping[str, Any]) -> Dict[str, Any]:
    result = observed["result"]
    tool_name = expect.get("tool")
    window = _window(result)
    checks: Dict[str, Optional[bool]] = {}

    # No routing happens when a question is refused first, so routing is not scored then.
    routing = None if tool_name is None else observed["routed_by"] == "model" and result["tool"] == tool_name
    checks["tool"] = result["tool"] == tool_name
    checks["mode"] = result["mode"] == expect["mode"]

    initial = final = None
    if "filter" in expect:
        gold = [_ids(tool_name, _validated_filter(tool_name, g)) for g in _gold_filters(expect)]
        initial = _filter_correct(tool_name, observed.get("initial_where"), window, gold)
        final = _filter_correct(tool_name, observed.get("final_where"), window, gold)
        checks["filter"] = final
    checks["outcome"] = result["outcome"] == expect["outcome"]
    if "dates" in expect:
        checks["dates"] = window is not None and [window.first_day.isoformat(), window.last_day.isoformat()] == expect["dates"]
    if "coverage" in expect:
        checks["coverage"] = (result["coverage"] or {}).get("status") == expect["coverage"]
    for key, text_key in (("answer_contains", "answer"), ("detail_contains", "detail")):
        if key in expect:
            text = result.get(text_key) or ""
            checks[key] = all(fragment in text for fragment in expect[key])
    if expect["outcome"] in ("success", "no_results") and "filter" in expect and result["tool"] == tool_name:
        expected_ids = _expected_ids(tool_name, observed.get("final_where"), expect, window, gold)
        if result["mode"] == "count":
            checks["count"] = result["count"] == len(expected_ids)
        elif result["mode"] == "list":
            returned = {row.get(ID_FIELDS[tool_name]) for row in result["records"]}
            checks["records"] = returned <= expected_ids and (bool(returned) or not expected_ids)

    failed = [name for name, ok in checks.items() if ok is False]
    return {
        "passed": not failed,
        "routing": routing,
        "routed_by": observed["routed_by"],
        "mode": checks["mode"],
        "filter_initial": initial,
        "filter_final": final,
        "outcome": checks["outcome"],
        "failed_checks": failed,
        "observed_outcome": result["outcome"],
        "observed_tool": result["tool"],
        "observed_mode": result["mode"],
        "initial_where": observed.get("initial_where"),
        "final_where": observed.get("final_where"),
    }


def _window(result: Mapping[str, Any]) -> Optional[DateWindow]:
    window = result.get("date_window")
    if not window:
        return None
    return DateWindow(date.fromisoformat(window["first_day"]), date.fromisoformat(window["last_day"]), window["phrase"])


def _gold_filters(expect: Mapping[str, Any]) -> List[str]:
    return [expect["filter"], *expect.get("filter_alternatives", [])]


def _validated_filter(tool_name: str, where: Optional[str], window: Optional[DateWindow] = None) -> Optional[str]:
    """The canonical filter as the agent would send it, or None if the query contract rejects it."""
    if where is None:
        return None
    try:
        # With a window, a filter on the tool's date fields is rejected, as the agent does.
        return build_count_request(_TOOLS[tool_name], SimpleNamespace(where=where), window).filter_where
    except QueryContractError:
        return None


def _ids(tool_name: str, clause: Optional[str]) -> Optional[Set[str]]:
    if clause is None:
        return None
    return {r[ID_FIELDS[tool_name]] for r in RECORDS[tool_name] if matches(clause, r)}


def _filter_correct(
    tool_name: str, where: Optional[str], window: Optional[DateWindow], gold: List[Optional[Set[str]]]
) -> bool:
    # The comparison leaves out the date predicate: the agent adds it, not the model.
    selected = _ids(tool_name, _validated_filter(tool_name, where, window))
    return selected is not None and selected in gold


def _expected_ids(
    tool_name: str,
    final_where: Optional[str],
    expect: Mapping[str, Any],
    window: Optional[DateWindow],
    gold: List[Optional[Set[str]]],
) -> Set[str]:
    """Records the answer should draw from: the accepted gold filter the run matched, plus the dates."""
    golds = _gold_filters(expect)
    selected = _ids(tool_name, _validated_filter(tool_name, final_where, window))
    chosen = golds[gold.index(selected)] if selected in gold else golds[0]
    request = build_count_request(_TOOLS[tool_name], SimpleNamespace(where=chosen), window)
    return _ids(tool_name, request.where) or set()


def initial_where(calls: List[Mapping[str, Any]]) -> Optional[str]:
    """The where clause of the model's first extraction reply, or None if it gave none."""
    for call in calls:
        if call["kind"] == "extract":
            try:
                where = parse_json_object(call.get("reply") or "").get("where")
            except QueryContractError:
                return None
            return where if isinstance(where, str) else None
    return None


# ------------------------------------------------------------------------------
# Summary
# ------------------------------------------------------------------------------
def summarize(scores: List[Mapping[str, Any]]) -> Dict[str, Any]:
    def ratio(key: str, rows: List[Mapping[str, Any]]) -> List[int]:
        applicable = [row for row in rows if row[key] is not None]
        return [sum(1 for row in applicable if row[key]), len(applicable)]

    model_rows = [s for s in scores if s["needs_model"]]
    no_model_rows = [s for s in scores if not s["needs_model"]]
    clear_rows = [s for s in scores if not s["ambiguous"]]
    ambiguous_rows = [s for s in scores if s["ambiguous"]]
    calls = [s["llm_calls"] for s in scores]
    return {
        "cases": len(scores),
        "routing": ratio("routing", scores),
        "routing_fallbacks": sum(1 for s in scores if s["routed_by"] == "heuristic"),
        "mode": ratio("mode", scores),
        "filter_initial": ratio("filter_initial", scores),
        "filter_final": ratio("filter_final", scores),
        "outcome": ratio("outcome", scores),
        "passed": ratio("passed", scores),
        "passed_clear": ratio("passed", clear_rows),
        "passed_ambiguous": ratio("passed", ambiguous_rows),
        "passed_needing_model": ratio("passed", model_rows),
        "passed_without_model": ratio("passed", no_model_rows),
        "llm_calls_total": sum(calls),
        "llm_calls_mean": round(statistics.mean(calls), 2) if calls else 0,
        "arcgis_requests_total": sum(s["arcgis_requests"] for s in scores),
    }


def format_report(label: str, scores: List[Mapping[str, Any]], max_failures: int = 10) -> str:
    """The deterministic report: no timings, so two runs of the same recording print the same text."""
    summary = summarize(scores)

    def line(name: str, pair: List[int], note: str = "") -> str:
        percent = f"{100 * pair[0] / pair[1]:.0f}%" if pair[1] else "n/a"
        return f"  {name:<28}{pair[0]:>3}/{pair[1]:<3} {percent:>5}{note}"

    lines = [
        f"TempeSense evaluation: {label}",
        f"  Cases: {summary['cases']} (need the model: {summary['passed_needing_model'][1]}; "
        f"handled by CLI rules alone: {summary['passed_without_model'][1]})",
        line("Routing (model)", summary["routing"], f"  heuristic fallbacks: {summary['routing_fallbacks']}"),
        line("Mode (CLI rules)", summary["mode"]),
        line("Filter agreement, initial", summary["filter_initial"]),
        line("Filter agreement, final", summary["filter_final"]),
        line("Outcome", summary["outcome"]),
        line("End-to-end pass", summary["passed"]),
        line("  clear cases", summary["passed_clear"]),
        line("  ambiguous cases", summary["passed_ambiguous"], "  (any accepted behavior)"),
        line("  needing the model", summary["passed_needing_model"]),
        line("  without a model", summary["passed_without_model"]),
        f"  LLM calls: {summary['llm_calls_total']} total, {summary['llm_calls_mean']} per case; "
        f"ArcGIS requests: {summary['arcgis_requests_total']}",
        "",
        "Per case:",
    ]
    for s in scores:
        mark = "PASS" if s["passed"] else "FAIL"
        lines.append(
            f"  {mark} {s['id']:<4} {s['category']:<10} outcome={s['observed_outcome']:<20} "
            f"mode={s['observed_mode']:<13} llm={s['llm_calls']} arcgis={s['arcgis_requests']}"
            + (f"  failed: {', '.join(s['failed_checks'])}" if s["failed_checks"] else "")
        )
    failures = [s for s in scores if not s["passed"]][:max_failures]
    if failures:
        lines += ["", "Representative failures:"]
        for s in failures:
            lines.append(
                f"  {s['id']}: failed {', '.join(s['failed_checks'])}; tool={s['observed_tool']} "
                f"mode={s['observed_mode']} outcome={s['observed_outcome']} final_where={s['final_where']!r}"
            )
    return "\n".join(lines) + "\n"
