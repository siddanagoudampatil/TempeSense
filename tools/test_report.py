"""Run the TempeSense test suite and write a readable HTML report.

The terminal output of pytest is a wall of dots. This script runs the same tests,
reads pytest's JUnit XML output, and writes one self-contained HTML page with:

- a "city map" of every test, one block per test file, coloured by result
- each test file as an expandable section with readable test names
- search and status filters
- the source code of each test and the full traceback of any failure

Usage (from the repository root):

    python tools/test_report.py                 # run all tests, write reports/test_report.html
    python tools/test_report.py --open          # ...and open the report in a browser
    python tools/test_report.py -- -k planner   # pass extra arguments to pytest after "--"
    python tools/test_report.py --junit results.xml   # render an existing JUnit XML file

Only the Python standard library is used. The exit code is pytest's exit code.
"""

from __future__ import annotations

import argparse
import ast
import html
import json
import platform
import re
import subprocess
import sys
import tempfile
import webbrowser
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "reports" / "test_report.html"

# Plain-English names for each test file. Unknown files fall back to their file name.
AREAS: Dict[str, str] = {
    "test_baseline": "Original baseline",
    "test_extraction_robustness": "Malformed LLM output",
    "test_dates_and_recovery": "Dates and error recovery",
    "test_rolling_windows": "Rolling date windows",
    "test_agent_guards": "Scope gate and query guards",
    "test_planner": "Two-topic planner",
    "test_narrator": "Plain-English answers",
    "test_eval_harness": "Evaluation harness",
    "test_report_tool": "This test report",
}

# Used when a test file has no module docstring.
FALLBACK_DESCRIPTIONS: Dict[str, str] = {
    "test_planner": "Splitting a two-topic question into one sub-question per tool.",
    "test_rolling_windows": "Rolling windows such as last_90_days or next_2_weeks, in Arizona time.",
}

STATUS_RANK = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}


# --------------------------------------------------------------------------- parsing


def split_case_name(name: str) -> tuple[str, Optional[str]]:
    """'test_gate[R04]' -> ('test_gate', 'R04'); 'test_x' -> ('test_x', None)."""
    match = re.match(r"^([^\[]+)(?:\[(.*)\])?$", name, re.S)
    if not match:
        return name, None
    return match.group(1), match.group(2)


def humanize(func_name: str) -> str:
    """'test_gate_never_blocks_a_real_question' -> 'Gate never blocks a real question'.

    Methods keep their class: 'TestPlanner.test_split' -> 'Planner: split'.
    """
    cls, _, name = func_name.rpartition(".")
    if name.startswith("test_"):
        name = name[len("test_"):]
    words = name.replace("_", " ").strip()
    label = words[:1].upper() + words[1:] if words else func_name
    if cls:
        cls = cls.split(".")[-1]
        cls = cls[len("Test"):] if cls.startswith("Test") and len(cls) > 4 else cls
        return f"{cls}: {words or name}"
    return label


def parse_junit(xml_text: str) -> Dict[str, Any]:
    """Read pytest's JUnit XML into a flat list of test cases plus run totals."""
    root = ET.fromstring(xml_text)
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    cases: List[Dict[str, Any]] = []
    duration = 0.0
    timestamp = None
    for suite in suites:
        duration += float(suite.get("time") or 0)
        timestamp = timestamp or suite.get("timestamp")
        for case in suite.iter("testcase"):
            classname = case.get("classname") or ""
            name = case.get("name") or ""
            if classname:
                parts = classname.split(".")
                module = parts[0]
                cls = ".".join(parts[1:])
                func, param = split_case_name(name)
                key = f"{cls}.{func}" if cls else func
            else:  # collection error: pytest puts the file path in the name
                module = Path(name.replace(".", "/")).name if "/" not in name else Path(name).stem
                module = module[:-3] if module.endswith(".py") else module
                func, param, key = "collection", None, "collection"

            status, message, details = "passed", "", ""
            for tag in ("error", "failure", "skipped"):
                node = case.find(tag)
                if node is not None:
                    status = {"error": "error", "failure": "failed", "skipped": "skipped"}[tag]
                    message = node.get("message") or ""
                    details = (node.text or "").strip()
                    break
            output = "\n".join(
                (n.text or "").strip() for n in case.findall("system-out") + case.findall("system-err") if n.text
            ).strip()
            # pytest adds "----- Captured Out -----" headers even when nothing was printed.
            if not re.sub(r"-{3,}\s*Captured \w+\s*-{3,}", "", output).strip():
                output = ""
            cases.append(
                {
                    "module": module,
                    "key": key,
                    "func": func,
                    "param": param,
                    "status": status,
                    "time": float(case.get("time") or 0),
                    "message": message,
                    "details": details,
                    "output": output,
                }
            )
    return {"cases": cases, "duration": duration, "timestamp": timestamp}


def read_test_sources(root: Path) -> Dict[str, Dict[str, Any]]:
    """Docstrings, line numbers and source code of every test function, by module and key."""
    modules: Dict[str, Dict[str, Any]] = {}
    for path in sorted(root.glob("test_*.py")):
        try:
            text = path.read_text(encoding="utf-8")
            tree = ast.parse(text)
        except (OSError, SyntaxError):
            continue
        functions: Dict[str, Dict[str, Any]] = {}

        def add(node: ast.AST, prefix: str = "") -> None:
            key = f"{prefix}{node.name}"  # type: ignore[attr-defined]
            doc = ast.get_docstring(node) or ""  # type: ignore[arg-type]
            functions[key] = {
                "line": node.lineno,  # type: ignore[attr-defined]
                "doc": doc.strip().split("\n\n")[0].replace("\n", " "),
                "source": ast.get_source_segment(text, node) or "",
            }

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                add(node)
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test"):
                        add(item, prefix=f"{node.name}.")
        module_doc = (ast.get_docstring(tree) or "").strip().split("\n\n")[0].replace("\n", " ")
        modules[path.stem] = {"doc": module_doc, "functions": functions}
    return modules


def worst(statuses: List[str]) -> str:
    return max(statuses, key=lambda s: STATUS_RANK.get(s, 0)) if statuses else "passed"


def build_report(parsed: Dict[str, Any], sources: Dict[str, Dict[str, Any]], meta: Dict[str, Any]) -> Dict[str, Any]:
    """Group test cases by file and by test function, in source order."""
    files: Dict[str, Dict[str, Any]] = {}
    for case in parsed["cases"]:
        module = case["module"]
        src = sources.get(module, {"doc": "", "functions": {}})
        entry = files.setdefault(
            module,
            {
                "module": module,
                "file": f"{module}.py",
                "area": AREAS.get(module, humanize(module)),
                "description": src["doc"] or FALLBACK_DESCRIPTIONS.get(module, ""),
                "functions": {},
            },
        )
        info = src["functions"].get(case["key"], {})
        fn = entry["functions"].setdefault(
            case["key"],
            {
                "key": case["key"],
                "label": "Could not load this test file" if case["key"] == "collection" else humanize(case["key"]),
                "doc": info.get("doc", ""),
                "line": info.get("line"),
                "source": info.get("source", ""),
                "cases": [],
            },
        )
        fn["cases"].append(
            {k: case[k] for k in ("param", "status", "time", "message", "details", "output")}
        )

    out_files = []
    totals = {"passed": 0, "failed": 0, "error": 0, "skipped": 0}
    for module in sorted(files):
        entry = files[module]
        functions = sorted(entry["functions"].values(), key=lambda f: (f["line"] is None, f["line"] or 0))
        for fn in functions:
            fn["status"] = worst([c["status"] for c in fn["cases"]])
            fn["time"] = round(sum(c["time"] for c in fn["cases"]), 4)
            for c in fn["cases"]:
                totals[c["status"]] = totals.get(c["status"], 0) + 1
        counts: Dict[str, int] = {}
        for fn in functions:
            for c in fn["cases"]:
                counts[c["status"]] = counts.get(c["status"], 0) + 1
        entry["functions"] = functions
        entry["counts"] = counts
        entry["status"] = worst(list(counts))
        entry["time"] = round(sum(fn["time"] for fn in functions), 4)
        out_files.append(entry)

    total = sum(totals.values())
    return {"meta": {**meta, "total": total, "totals": totals, "duration": parsed["duration"]}, "files": out_files}


# --------------------------------------------------------------------------- running


def git_info(root: Path) -> Dict[str, str]:
    def git(*args: str) -> str:
        try:
            return subprocess.run(
                ["git", *args], cwd=root, capture_output=True, text=True, timeout=10
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    return {
        "branch": "" if branch == "HEAD" else branch,
        "commit": git("rev-parse", "--short", "HEAD"),
        "dirty": bool(git("status", "--porcelain", "--untracked-files=no")),
    }


def run_pytest(extra_args: List[str], junit_path: Path) -> int:
    cmd = [
        sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
        f"--junitxml={junit_path}", "-o", "junit_logging=all", *extra_args,
    ]
    print("Running:", " ".join(cmd[1:]), flush=True)
    return subprocess.run(cmd, cwd=ROOT).returncode


def print_summary(report: Dict[str, Any], out_path: Path) -> None:
    meta = report["meta"]
    width = max((len(f["area"]) for f in report["files"]), default=10)
    print()
    print(f"{'Area'.ljust(width)}  {'File'.ljust(32)}  Result")
    for f in report["files"]:
        c = f["counts"]
        n = sum(c.values())
        bad = c.get("failed", 0) + c.get("error", 0)
        result = f"{c.get('passed', 0)}/{n} passed" + (f", {bad} FAILED" if bad else "")
        print(f"{f['area'].ljust(width)}  {f['file'].ljust(32)}  {result}")
    t = meta["totals"]
    print(
        f"\nTotal: {t.get('passed', 0)} passed, {t.get('failed', 0) + t.get('error', 0)} failed, "
        f"{t.get('skipped', 0)} skipped, {meta['total']} tests in {meta['duration']:.1f}s"
    )
    print(f"Report: {out_path}")


# --------------------------------------------------------------------------- HTML


def render_html(report: Dict[str, Any]) -> str:
    data = json.dumps(report, ensure_ascii=False).replace("</", "<\\/")
    title = html.escape(f"TempeSense test report ({report['meta'].get('commit') or 'local'})")
    return PAGE.replace("__TITLE__", title).replace("__DATA__", data)


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Public+Sans:ital,wght@0,400;0,600;0,750;1,400&display=swap" rel="stylesheet">
<style>
:root {
  --ground: #f4f6f3;
  --surface: #ffffff;
  --ink: #17242a;
  --muted: #5a6a6f;
  --line: #d5ddd9;
  --pass: #2f7a57;
  --pass-soft: #d9ecdf;
  --fail: #b42318;
  --fail-soft: #f8dcd8;
  --skip: #946812;
  --skip-soft: #f3e6c6;
  --lake: #1e6091;
  --code-bg: #eef2ef;
  color-scheme: light;
}
@media (prefers-color-scheme: dark) {
  :root {
    --ground: #11191c;
    --surface: #172227;
    --ink: #e4ebe8;
    --muted: #93a4a8;
    --line: #2c3b40;
    --pass: #5dbb8a;
    --pass-soft: #1f3b2e;
    --fail: #f07167;
    --fail-soft: #47221f;
    --skip: #d9a441;
    --skip-soft: #3f3218;
    --lake: #74b3e2;
    --code-bg: #0e1518;
    color-scheme: dark;
  }
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body {
  margin: 0;
  background: var(--ground);
  color: var(--ink);
  font: 400 16px/1.55 "Public Sans", system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
}
.wrap { max-width: 1080px; margin: 0 auto; padding: 40px 24px 80px; }
a { color: var(--lake); }
:focus-visible { outline: 3px solid var(--lake); outline-offset: 2px; border-radius: 3px; }

/* Headline */
.project { margin: 0 0 6px; color: var(--muted); font-size: 15px; }
h1 {
  margin: 0;
  font-weight: 750;
  font-size: clamp(34px, 6vw, 56px);
  line-height: 1.05;
  letter-spacing: -0.02em;
}
h1 .count { font-variant-numeric: tabular-nums; }
.verdict-pass h1 { color: var(--pass); }
.verdict-fail h1 { color: var(--fail); }
.runinfo { margin: 14px 0 0; color: var(--muted); max-width: 70ch; }
.runinfo strong { color: var(--ink); font-weight: 600; }

/* City map: one block per file, one square per test */
.map { margin: 36px 0 12px; display: flex; flex-wrap: wrap; gap: 22px 26px; align-items: flex-end; }
.block { display: flex; flex-direction: column; gap: 8px; max-width: 100%; }
.cells {
  display: grid;
  grid-template-columns: repeat(var(--cols), 12px);
  gap: 3px;
  padding: 7px;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 4px;
}
.cell { width: 12px; height: 12px; border-radius: 2px; background: var(--pass); cursor: pointer; padding: 0; border: 0; }
.cell.failed, .cell.error { background: var(--fail); }
.cell.skipped { background: var(--skip); }
.cell.dim { opacity: 0.18; }
.block-label {
  background: none; border: 0; padding: 0; text-align: left; cursor: pointer;
  font: inherit; font-size: 14px; color: var(--ink); line-height: 1.3;
}
.block-label span { display: block; color: var(--muted); font-size: 13px; }
.block-label:hover { color: var(--lake); }
.legend { display: flex; gap: 18px; flex-wrap: wrap; color: var(--muted); font-size: 14px; margin: 0 0 40px; }
.legend i { display: inline-block; width: 11px; height: 11px; border-radius: 2px; margin-right: 6px; vertical-align: -1px; }

/* Controls */
.controls {
  position: sticky; top: 0; z-index: 5;
  display: flex; flex-wrap: wrap; gap: 12px; align-items: center;
  padding: 14px 0; margin-bottom: 8px;
  background: var(--ground);
  border-bottom: 1px solid var(--line);
}
.search {
  flex: 1 1 260px; min-width: 0;
  font: inherit; color: var(--ink);
  padding: 9px 12px; border: 1px solid var(--line); border-radius: 6px; background: var(--surface);
}
.filters { display: flex; gap: 6px; flex-wrap: wrap; }
.filter {
  font: inherit; font-size: 14px; cursor: pointer;
  padding: 7px 12px; border-radius: 6px; border: 1px solid var(--line);
  background: var(--surface); color: var(--ink);
}
.filter[aria-pressed="true"] { background: var(--ink); color: var(--ground); border-color: var(--ink); }
.filter .n { font-variant-numeric: tabular-nums; opacity: 0.75; margin-left: 4px; }
.toggle-all { font: inherit; font-size: 14px; background: none; border: 0; color: var(--lake); cursor: pointer; padding: 7px 4px; }

/* Files */
details.file { border-left: 4px solid var(--pass); background: var(--surface); margin: 14px 0; border-radius: 0 6px 6px 0; }
details.file.failed, details.file.error { border-left-color: var(--fail); }
details.file > summary {
  list-style: none; cursor: pointer;
  display: grid; grid-template-columns: 1fr auto; gap: 4px 16px; align-items: center;
  padding: 16px 20px;
}
details.file > summary::-webkit-details-marker { display: none; }
.file-title { font-size: 19px; font-weight: 600; line-height: 1.3; }
.file-title code { font-size: 14px; font-weight: 400; color: var(--muted); margin-left: 8px; }
.file-desc { grid-column: 1 / -1; color: var(--muted); font-size: 15px; max-width: 75ch; }
.file-count { font-size: 15px; font-variant-numeric: tabular-nums; white-space: nowrap; }
.file-count.bad { color: var(--fail); font-weight: 600; }
.bar { grid-column: 1 / -1; height: 6px; border-radius: 3px; background: var(--pass-soft); overflow: hidden; display: flex; }
.bar b { display: block; height: 100%; }
.bar .p { background: var(--pass); }
.bar .f { background: var(--fail); }
.bar .s { background: var(--skip); }
.functions { padding: 0 20px 14px; }

/* Test functions */
details.fn { border-top: 1px solid var(--line); }
details.fn > summary {
  list-style: none; cursor: pointer;
  display: flex; gap: 12px; align-items: baseline;
  padding: 10px 0;
}
details.fn > summary::-webkit-details-marker { display: none; }
.dot { flex: none; width: 10px; height: 10px; border-radius: 50%; background: var(--pass); transform: translateY(1px); }
.dot.failed, .dot.error { background: var(--fail); }
.dot.skipped { background: var(--skip); }
.fn-label { flex: 1; min-width: 0; }
.fn-meta { color: var(--muted); font-size: 14px; white-space: nowrap; font-variant-numeric: tabular-nums; }
.fn-body { padding: 2px 0 16px 22px; }
.fn-doc { margin: 0 0 10px; max-width: 75ch; }
.fn-name { color: var(--muted); font-size: 14px; margin: 0 0 10px; }
.fn-name code { font-size: 13px; overflow-wrap: anywhere; }
.file-title code { overflow-wrap: anywhere; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin: 0 0 12px; padding: 0; list-style: none; }
.chip { font-size: 13px; padding: 2px 9px; border-radius: 999px; background: var(--pass-soft); color: var(--ink); max-width: 100%; overflow-wrap: anywhere; }
.chip.failed, .chip.error { background: var(--fail-soft); }
.chip.skipped { background: var(--skip-soft); }
.problem { margin: 0 0 14px; }
.problem h4 { margin: 0 0 6px; font-size: 15px; color: var(--fail); }
.problem.skipped h4 { color: var(--skip); }
.problem p { margin: 0 0 8px; overflow-wrap: anywhere; }
pre {
  margin: 0; padding: 12px 14px; overflow-x: auto;
  background: var(--code-bg); border-radius: 6px;
  font: 13px/1.5 ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace;
  white-space: pre;
}
details.source > summary { cursor: pointer; color: var(--lake); font-size: 14px; margin: 4px 0 8px; width: max-content; }
code { font-family: ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace; }

.empty { padding: 40px 0; color: var(--muted); }
.empty button { font: inherit; color: var(--lake); background: none; border: 0; cursor: pointer; text-decoration: underline; padding: 0; }
.flash { animation: flash 1.4s ease-out; }
@keyframes flash { from { box-shadow: 0 0 0 3px var(--lake); } to { box-shadow: 0 0 0 3px transparent; } }
@media (prefers-reduced-motion: reduce) { .flash { animation: none; outline: 3px solid var(--lake); } html { scroll-behavior: auto; } }
@media (max-width: 600px) {
  .wrap { padding: 28px 16px 60px; }
  details.file > summary { padding: 14px; }
  .functions { padding: 0 14px 12px; }
  .fn-meta { display: none; }
  .file-title code { display: block; margin: 2px 0 0; }
}
</style>
</head>
<body>
<div class="wrap" id="app"></div>
<script id="report-data" type="application/json">__DATA__</script>
<script>
(function () {
  const report = JSON.parse(document.getElementById("report-data").textContent);
  const meta = report.meta;
  const app = document.getElementById("app");
  const bad = (s) => s === "failed" || s === "error";
  const state = { query: "", status: "all" };

  const el = (tag, attrs = {}, ...kids) => {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) if (kid !== null && kid !== undefined) node.append(kid);
    return node;
  };
  const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
  const secs = (t) => (t < 0.01 ? "<0.01 s" : `${t.toFixed(2)} s`);

  // Headline
  const nBad = (meta.totals.failed || 0) + (meta.totals.error || 0);
  const nSkip = meta.totals.skipped || 0;
  const head = el("header", { class: nBad ? "verdict-fail" : "verdict-pass" });
  head.append(el("p", { class: "project", text: "TempeSense test report" }));
  head.append(
    nBad
      ? el("h1", {}, el("span", { class: "count", text: String(nBad) }), ` of ${meta.total} tests fail.`)
      : el("h1", {}, "All ", el("span", { class: "count", text: String(meta.total) }), " tests pass.")
  );
  let when = "";
  if (meta.timestamp) {
    const d = new Date(meta.timestamp);
    if (!isNaN(d)) when = d.toLocaleString(undefined, { dateStyle: "long", timeStyle: "short" });
  }
  const info = el("p", { class: "runinfo" },
    `Ran ${plural(meta.total, "test", "tests")} from ${plural(report.files.length, "file", "files")} in ${meta.duration.toFixed(1)} seconds`,
    meta.branch ? [" on ", el("strong", { text: meta.branch })] : "",
    meta.commit ? [" at commit ", el("strong", { text: meta.commit }), meta.dirty ? " plus local changes" : ""] : "",
    when ? `, ${when}.` : ".",
    nSkip ? ` ${plural(nSkip, "test was", "tests were")} skipped.` : "",
    meta.python ? ` Python ${meta.python}.` : ""
  );
  head.append(info);
  app.append(head);

  // City map
  const map = el("section", { class: "map", "aria-label": "Every test, grouped by file" });
  const cellIndex = [];
  report.files.forEach((file) => {
    const n = file.functions.reduce((a, fn) => a + fn.cases.length, 0);
    const cols = Math.max(4, Math.min(24, Math.ceil(Math.sqrt(n * 2.2))));
    const cells = el("div", { class: "cells", style: `--cols:${cols}`, "aria-hidden": "true" });
    file.functions.forEach((fn) => fn.cases.forEach((c) => {
      const cell = el("button", {
        class: `cell ${c.status}`, tabindex: "-1",
        title: `${fn.label}${c.param ? " [" + c.param + "]" : ""}: ${c.status}`,
        onclick: () => reveal(file.module, fn.key),
      });
      cellIndex.push({ cell, file, fn, c });
      cells.append(cell);
    }));
    const counts = file.counts;
    const fileBad = (counts.failed || 0) + (counts.error || 0);
    map.append(el("div", { class: "block" }, cells,
      el("button", { class: "block-label", onclick: () => reveal(file.module) },
        file.area,
        el("span", { text: fileBad ? `${fileBad} of ${n} failing` : plural(n, "test", "tests") }))));
  });
  app.append(map);
  app.append(el("p", { class: "legend" },
    el("span", {}, el("i", { style: "background:var(--pass)" }), "Passed"),
    el("span", {}, el("i", { style: "background:var(--fail)" }), "Failed"),
    el("span", {}, el("i", { style: "background:var(--skip)" }), "Skipped"),
    el("span", { text: "Each square is one test. Click one to jump to it." })));

  // Controls
  const counts = { all: meta.total, failed: nBad, passed: meta.totals.passed || 0, skipped: nSkip };
  const search = el("input", {
    class: "search", type: "search", placeholder: "Search tests, for example: refuse, weekend, R11",
    "aria-label": "Search tests",
    oninput: (e) => { state.query = e.target.value.trim().toLowerCase(); render(); },
  });
  const filterButtons = {};
  const filters = el("div", { class: "filters", role: "group", "aria-label": "Show tests by result" });
  [["all", "All"], ["failed", "Failed"], ["passed", "Passed"], ["skipped", "Skipped"]].forEach(([key, label]) => {
    const b = el("button", {
      class: "filter", "aria-pressed": String(key === "all"),
      onclick: () => { state.status = key; Object.entries(filterButtons).forEach(([k, btn]) => btn.setAttribute("aria-pressed", String(k === key))); render(); },
    }, label, el("span", { class: "n", text: String(counts[key]) }));
    filterButtons[key] = b;
    filters.append(b);
  });
  let expanded = false;
  const toggleAll = el("button", {
    class: "toggle-all",
    onclick: () => {
      expanded = !expanded;
      document.querySelectorAll("details.file").forEach((d) => (d.open = expanded));
      toggleAll.textContent = expanded ? "Collapse all" : "Expand all";
    },
  }, "Expand all");
  app.append(el("div", { class: "controls" }, search, filters, toggleAll));

  const list = el("section", { "aria-label": "Test files" });
  app.append(list);

  // Matching
  const caseMatchesStatus = (c) => state.status === "all" || (state.status === "failed" ? bad(c.status) : c.status === state.status);
  const fnText = (file, fn) => [fn.label, fn.key, fn.doc, file.area, file.module, ...fn.cases.map((c) => c.param || "")].join(" ").toLowerCase();
  const fnVisible = (file, fn) => fn.cases.some(caseMatchesStatus) && (!state.query || fnText(file, fn).includes(state.query));

  function renderFunction(file, fn) {
    const nCases = fn.cases.length;
    const failing = fn.cases.filter((c) => bad(c.status));
    const metaText = nCases > 1
      ? (failing.length ? `${failing.length} of ${nCases} cases failing` : `${nCases} cases`)
      : secs(fn.time);
    const d = el("details", { class: "fn", "data-fn": fn.key, open: bad(fn.status) || null },
      el("summary", {},
        el("span", { class: `dot ${fn.status}`, "aria-label": fn.status }),
        el("span", { class: "fn-label", text: fn.label }),
        el("span", { class: "fn-meta", text: metaText })));
    const body = el("div", { class: "fn-body" });
    if (fn.doc) body.append(el("p", { class: "fn-doc", text: fn.doc }));
    body.append(el("p", { class: "fn-name" }, el("code", { text: fn.key }),
      fn.line ? ` in ${file.file}, line ${fn.line}` : ` in ${file.file}`));
    if (nCases > 1) {
      body.append(el("ul", { class: "chips", "aria-label": "Cases" },
        fn.cases.map((c) => el("li", { class: `chip ${c.status}`, title: c.status, text: c.param || "(no id)" }))));
    }
    fn.cases.filter((c) => c.status !== "passed").forEach((c) => {
      const what = c.status === "skipped" ? "Skipped" : c.status === "error" ? "Error" : "Failed";
      const p = el("div", { class: `problem ${c.status}` },
        el("h4", { text: c.param ? `${what}: ${c.param}` : what }));
      if (c.message) p.append(el("p", { text: c.message }));
      if (c.details) p.append(el("pre", { text: c.details }));
      if (c.output && bad(c.status)) p.append(el("p", { text: "Captured output:" }), el("pre", { text: c.output }));
      body.append(p);
    });
    if (fn.source) {
      body.append(el("details", { class: "source" }, el("summary", { text: "Show test code" }), el("pre", {}, el("code", { text: fn.source }))));
    }
    d.append(body);
    return d;
  }

  function render() {
    list.replaceChildren();
    let shown = 0;
    report.files.forEach((file) => {
      const fns = file.functions.filter((fn) => fnVisible(file, fn));
      if (!fns.length) return;
      shown += fns.length;
      const c = file.counts;
      const n = Object.values(c).reduce((a, b) => a + b, 0);
      const fileBad = (c.failed || 0) + (c.error || 0);
      const pct = (k) => `${(100 * k) / n}%`;
      const d = el("details", {
        class: `file ${file.status}`, id: `file-${file.module}`, "data-module": file.module,
        open: fileBad > 0 || !!state.query || state.status !== "all" || expanded || null,
      },
        el("summary", {},
          el("span", { class: "file-title" }, file.area, el("code", { text: file.file })),
          el("span", { class: `file-count ${fileBad ? "bad" : ""}`, text: fileBad ? `${fileBad} of ${n} failing` : `${n} passed` }),
          file.description ? el("span", { class: "file-desc", text: file.description }) : null,
          el("span", { class: "bar", "aria-hidden": "true" },
            el("b", { class: "p", style: `width:${pct(c.passed || 0)}` }),
            el("b", { class: "f", style: `width:${pct(fileBad)}` }),
            el("b", { class: "s", style: `width:${pct(c.skipped || 0)}` }))),
        el("div", { class: "functions" }, fns.map((fn) => renderFunction(file, fn))));
      list.append(d);
    });
    if (!shown) {
      list.append(el("p", { class: "empty" },
        state.query ? `No tests match “${state.query}”. ` : "No tests have this result. ",
        el("button", { onclick: () => { state.query = ""; search.value = ""; filterButtons.all.click(); } }, "Show all tests")));
    }
    cellIndex.forEach(({ cell, file, fn }) => cell.classList.toggle("dim", !fnVisible(file, fn)));
  }

  function reveal(module, fnKey) {
    if (!document.querySelector(`[data-module="${CSS.escape(module)}"]`) || (fnKey && !document.querySelector(`[data-module="${CSS.escape(module)}"] [data-fn="${CSS.escape(fnKey)}"]`))) {
      state.query = ""; search.value = ""; state.status = "all";
      Object.entries(filterButtons).forEach(([k, b]) => b.setAttribute("aria-pressed", String(k === "all")));
      render();
    }
    const fileEl = document.querySelector(`[data-module="${CSS.escape(module)}"]`);
    if (!fileEl) return;
    fileEl.open = true;
    let target = fileEl;
    if (fnKey) {
      const fnEl = fileEl.querySelector(`[data-fn="${CSS.escape(fnKey)}"]`);
      if (fnEl) { fnEl.open = true; target = fnEl; }
    }
    const smooth = !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    target.scrollIntoView({ behavior: smooth ? "smooth" : "auto", block: "center" });
    target.classList.remove("flash"); void target.offsetWidth; target.classList.add("flash");
    target.querySelector("summary").focus({ preventScroll: true });
  }

  render();
})();
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- CLI


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    extra: List[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, extra = argv[:i], argv[i + 1:]

    parser = argparse.ArgumentParser(description="Run the test suite and write a readable HTML report.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="where to write the report (default: reports/test_report.html)")
    parser.add_argument("--junit", type=Path, help="render this JUnit XML file instead of running pytest")
    parser.add_argument("--open", action="store_true", help="open the report in a browser when done")
    args = parser.parse_args(argv)

    exit_code = 0
    if args.junit:
        xml_text = args.junit.read_text(encoding="utf-8")
    else:
        with tempfile.TemporaryDirectory() as tmp:
            junit_path = Path(tmp) / "junit.xml"
            exit_code = run_pytest(extra, junit_path)
            if not junit_path.exists():
                print("pytest did not produce results; no report written.", file=sys.stderr)
                return exit_code or 1
            xml_text = junit_path.read_text(encoding="utf-8")

    parsed = parse_junit(xml_text)
    meta = {**git_info(ROOT), "timestamp": parsed["timestamp"] or datetime.now().isoformat(), "python": platform.python_version()}
    report = build_report(parsed, read_test_sources(ROOT), meta)

    out = args.out if args.out.is_absolute() else Path.cwd() / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_html(report), encoding="utf-8")
    print_summary(report, out)
    if args.open:
        webbrowser.open(out.resolve().as_uri())
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
