"""
Entry point: python -m evaluation {run,replay,intents}

  run --model oracle   Run every case with label-derived replies (no key needed)
                       and write evaluation/recordings/oracle[-paraphrase].json.
  run --model env      Run every case with the model configured in OPENAI_API_KEY,
                       OPENAI_BASE_URL and OPENAI_MODEL, within --max-llm-calls,
                       and write a recording for later replay.
  --set paraphrase     Use the separate paraphrase set instead of the
                       development cases; its results are reported apart.
  replay [PATH ...]    Re-score recordings offline (network blocked, no key) and
                       check the scores match the recorded ones. Defaults to
                       every file in evaluation/recordings/.
  intents --model none Run the chat interpretation cases (intent_cases.json) as
                       chat turns on synthetic data with rules only, offline.
  intents --model env  The same with the configured model deciding what the
                       rules leave open.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import statistics
import sys
from datetime import date
from pathlib import Path
from typing import List

from evaluation.harness import (
    CASE_SETS,
    RECORDINGS_DIR,
    OracleModel,
    build_recording,
    cases_digest,
    load_cases,
    load_recording,
    replay_case,
    run_case,
    save_recording,
)
from evaluation.scoring import format_report, score_case
from network_guard import network_blocked
from replay_scenarios import ReplayMismatch
from run_municipal_agent import MunicipalAgent, RunBudget

ORACLE_LABEL = "oracle: replies derived from the case labels (a harness check, not a model measurement)"


def main(argv: List[str] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluation", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run the cases and write a recording")
    run.add_argument("--model", choices=["oracle", "env"], required=True)
    run.add_argument("--set", dest="case_set", choices=sorted(CASE_SETS), default="development")
    run.add_argument("--max-llm-calls", type=int, default=200, help="stop before a case could exceed this total")
    run.add_argument("--ids", help="comma-separated case ids to run (default: all)")
    run.add_argument("--output", type=Path, help="recording path (default: evaluation/recordings/<name>.json)")
    replay = commands.add_parser("replay", help="re-score recordings offline and check them")
    replay.add_argument("recordings", nargs="*", type=Path)
    replay.add_argument("--show", metavar="CASE_ID", help="print one case's full CLI output from the first recording with it")
    intents = commands.add_parser("intents", help="run the chat interpretation cases")
    intents.add_argument("--model", choices=["none", "env"], required=True)
    intents.add_argument("--output", type=Path, help="write per-case results as JSON")
    args = parser.parse_args(argv)
    if args.command == "intents":
        return _intents(args)
    return _run(args) if args.command == "run" else _replay(args)


def _intents(args: argparse.Namespace) -> int:
    import json

    from evaluation.intent_eval import NoModel, format_intent_report, load_intent_cases, run_case

    if args.model == "env":
        if not os.getenv("OPENAI_API_KEY", "").strip():
            print("No model key is configured (OPENAI_API_KEY).", file=sys.stderr)
            return 2
        llm, model_name = MunicipalAgent._llm_from_environment(), os.getenv("OPENAI_MODEL", "default model")
    else:
        llm, model_name = NoModel(), NoModel.name
    results = []
    for case in load_intent_cases():
        # The CLI trace of each turn goes nowhere; the report below is the output.
        with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink):
            if args.model == "none":
                with network_blocked():
                    results.append(run_case(case, llm))
            else:
                results.append(run_case(case, llm))
    print(format_intent_report(results, model_name))
    if args.output:
        args.output.write_text(json.dumps({"model": model_name, "results": results}, indent=2) + "\n", encoding="utf-8")
    return 0


def _run(args: argparse.Namespace) -> int:
    cases = load_cases(args.case_set)
    suffix = "" if args.case_set == "development" else f"-{args.case_set}"
    if args.ids:
        wanted = set(args.ids.split(","))
        cases = [case for case in cases if case["id"] in wanted]

    if args.model == "env":
        if not os.getenv("OPENAI_API_KEY", "").strip():
            print("No model key is configured (OPENAI_API_KEY); real-model metrics stay pending.", file=sys.stderr)
            return 2
        model = MunicipalAgent._llm_from_environment()
        model_name = os.getenv("OPENAI_MODEL", "default model")
        label = f"model {model_name}, {args.case_set} set, recorded {date.today().isoformat()}"
        output = args.output or RECORDINGS_DIR / f"model-{_slug(model_name)}{suffix}-{date.today().isoformat()}.json"
    else:
        label = f"{ORACLE_LABEL}, {args.case_set} set"
        model_name, output = "oracle", args.output or RECORDINGS_DIR / f"oracle{suffix}.json"

    runs, scores, skipped, calls_used = [], [], [], 0
    for case in cases:
        # Stop before a case could push the total past the cap; one run uses at most
        # RunBudget().max_llm_calls calls.
        if calls_used + RunBudget().max_llm_calls > args.max_llm_calls:
            skipped.append(case["id"])
            continue
        if args.model == "oracle":
            with network_blocked():
                case_run = run_case(case, OracleModel(case))
        else:
            case_run = run_case(case, model)
        calls_used += len(case_run.calls)
        runs.append(case_run)
        scores.append(score_case(case, case_run.observed))

    recording = build_recording(label, args.case_set, model_name, runs, scores, timed=args.model == "env")
    save_recording(recording, output)
    print(format_report(label, scores), end="")
    _print_timings(recording.get("timings_s", {}))
    if skipped:
        print(f"Not run (LLM call cap {args.max_llm_calls} reached): {', '.join(skipped)}")
    print(f"Recording written to {output}")
    return 0


def _replay(args: argparse.Namespace) -> int:
    paths = args.recordings or sorted(RECORDINGS_DIR.glob("*.json"))
    status = 0
    for path in paths:
        recording = load_recording(path)
        if args.show and args.show not in recording["runs"]:
            continue
        case_set = recording["case_set"]
        cases = {case["id"]: case for case in load_cases(case_set)}
        if recording["cases_sha256"] != cases_digest(case_set):
            print(f"{path.name}: recorded against a different {case_set} case file; re-record it.")
            status = 1
            continue
        try:
            runs = [replay_case(cases[case_id], recorded) for case_id, recorded in recording["runs"].items()]
        except ReplayMismatch as mismatch:
            print(f"{path.name}: replay diverged from the recording: {mismatch}")
            status = 1
            continue
        if args.show:
            print(next(run.output for run in runs if run.case_id == args.show), end="")
            return 0
        scores = [score_case(cases[run.case_id], run.observed) for run in runs]
        print(format_report(recording["label"], scores), end="")
        if scores != recording["scores"]:
            changed = [s["id"] for s, r in zip(scores, recording["scores"]) if s != r]
            print(f"MISMATCH: re-scored results differ from the recording for {', '.join(changed) or 'the case list'}")
            status = 1
        else:
            print(f"Replay matches the recorded scores ({path.name}).")
        print()
    return status


def _print_timings(timings: dict) -> None:
    if not timings:
        return
    values = sorted(timings.values())
    print(
        f"Latency per case (wall clock, not part of the scored results): median {statistics.median(values):.2f}s, "
        f"max {values[-1]:.2f}s, total {sum(values):.1f}s"
    )


def _slug(text: str) -> str:
    return "".join(c if c.isalnum() else "-" for c in text.lower()).strip("-")


if __name__ == "__main__":
    sys.exit(main())
