"""Offline tests for the HTML test report (tools/test_report.py)."""

import json
import re
from pathlib import Path

from tools.test_report import (
    build_report,
    humanize,
    main,
    parse_junit,
    read_test_sources,
    render_html,
    split_case_name,
)

SAMPLE_XML = """<?xml version="1.0" encoding="utf-8"?>
<testsuites name="pytest tests"><testsuite name="pytest" errors="0" failures="1" skipped="1" tests="5"
 time="1.250" timestamp="2026-12-05T20:00:00-07:00">
<testcase classname="test_sample" name="test_gate[R04]" time="0.010" />
<testcase classname="test_sample" name="test_gate[R07]" time="0.020"><failure message="expected refuse">E   AssertionError: expected refuse</failure><system-out>-------- Captured Out --------</system-out></testcase>
<testcase classname="test_sample" name="test_plain" time="0.300" />
<testcase classname="test_sample" name="test_later" time="0.001"><skipped type="pytest.skip" message="not ready">skip</skipped></testcase>
<testcase classname="test_sample.TestThing" name="test_method" time="0.002"><system-out>hello from the test</system-out></testcase>
</testsuite></testsuites>"""

SAMPLE_SOURCE = '''"""Sample tests used by the report tests."""
import pytest


def test_plain():
    """A plain test with a docstring."""
    assert True


@pytest.mark.parametrize("q", ["R04", "R07"])
def test_gate(q):
    assert q


def test_later():
    pass


class TestThing:
    def test_method(self):
        assert True
'''


def sample_report(tmp_path: Path):
    (tmp_path / "test_sample.py").write_text(SAMPLE_SOURCE, encoding="utf-8")
    parsed = parse_junit(SAMPLE_XML)
    return build_report(parsed, read_test_sources(tmp_path), {"branch": "Team-Branch", "commit": "abc1234"})


def test_split_case_name_separates_parameters():
    assert split_case_name("test_gate[R04]") == ("test_gate", "R04")
    assert split_case_name("test_x[a-b c]") == ("test_x", "a-b c")
    assert split_case_name("test_plain") == ("test_plain", None)


def test_humanize_turns_function_names_into_labels():
    assert humanize("test_gate_never_blocks_a_real_question") == "Gate never blocks a real question"
    assert humanize("TestThing.test_split_question") == "Thing: split question"


def test_parse_junit_reads_status_messages_and_totals():
    parsed = parse_junit(SAMPLE_XML)
    by_name = {(c["key"], c["param"]): c for c in parsed["cases"]}
    assert parsed["duration"] == 1.25
    assert by_name[("test_gate", "R04")]["status"] == "passed"
    failed = by_name[("test_gate", "R07")]
    assert failed["status"] == "failed"
    assert failed["message"] == "expected refuse"
    assert "AssertionError" in failed["details"]
    assert failed["output"] == ""  # empty "Captured Out" header is dropped
    assert by_name[("test_later", None)]["status"] == "skipped"
    method = by_name[("TestThing.test_method", None)]
    assert method["module"] == "test_sample"
    assert method["output"] == "hello from the test"


def test_parse_junit_reports_collection_errors_as_their_file():
    xml = (
        '<testsuites><testsuite name="pytest" time="0.1">'
        '<testcase classname="" name="test_broken" time="0.0">'
        '<error message="collection failure">ModuleNotFoundError</error></testcase>'
        "</testsuite></testsuites>"
    )
    (case,) = parse_junit(xml)["cases"]
    assert (case["module"], case["key"], case["status"]) == ("test_broken", "collection", "error")


def test_build_report_groups_by_file_and_function_in_source_order(tmp_path):
    report = sample_report(tmp_path)
    assert report["meta"]["total"] == 5
    assert report["meta"]["totals"] == {"passed": 3, "failed": 1, "error": 0, "skipped": 1}
    (file,) = report["files"]
    assert file["description"] == "Sample tests used by the report tests."
    assert file["status"] == "failed"
    keys = [fn["key"] for fn in file["functions"]]
    assert keys == ["test_plain", "test_gate", "test_later", "TestThing.test_method"]
    gate = file["functions"][1]
    assert gate["status"] == "failed"  # worst case wins
    assert [c["param"] for c in gate["cases"]] == ["R04", "R07"]
    plain = file["functions"][0]
    assert plain["doc"] == "A plain test with a docstring."
    assert plain["source"].startswith("def test_plain")


def test_render_html_embeds_data_safely(tmp_path):
    report = sample_report(tmp_path)
    report["files"][0]["functions"][0]["doc"] = "Ends with </script><b>x</b>"
    page = render_html(report)
    assert page.startswith("<!DOCTYPE html>")
    assert "abc1234" in page
    blob = re.search(r'<script id="report-data" type="application/json">(.*?)</script>', page, re.S).group(1)
    assert "</script>" not in blob
    assert json.loads(blob)["files"][0]["functions"][0]["doc"] == "Ends with </script><b>x</b>"


def test_main_renders_an_existing_junit_file(tmp_path, capsys):
    junit = tmp_path / "results.xml"
    junit.write_text(SAMPLE_XML, encoding="utf-8")
    out = tmp_path / "report.html"
    assert main(["--junit", str(junit), "--out", str(out)]) == 0
    assert out.exists() and "TempeSense test report" in out.read_text(encoding="utf-8")
    printed = capsys.readouterr().out
    assert "3 passed, 1 failed, 1 skipped, 5 tests" in printed
