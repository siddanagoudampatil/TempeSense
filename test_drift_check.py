"""
Offline tests for drift_check.py: the comparison against matching and changed
metadata, how failures are classified, and that the contract matches the tools.
"""

import copy
import json

import pytest
import requests

import drift_check
from drift_check import (
    CONTRACT_PATH,
    LayerGone,
    SourceUnavailable,
    check,
    compare,
    exit_code,
    fetch_metadata,
    format_report,
)
from run_municipal_agent import build_default_tool_registry

CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
OFFENSES = "query_tempe_general_offenses"
PERMITS = "query_tempe_building_permits"
OTHER_LAYERS = len(CONTRACT["layers"]) - 1


def live_like(layer):
    """Metadata that meets the contract exactly, shaped like an ArcGIS layer response."""
    expected = CONTRACT["layers"][layer]
    return {
        "fields": [{"name": name, "type": kind} for name, kind in expected["fields"].items()]
        + [{"name": "Latitude", "type": "esriFieldTypeDouble"}],
        "capabilities": "Query,Extract",
        "supportedQueryFormats": "JSON, geoJSON, PBF",
        "supportsAdvancedQueries": True,
        "advancedQueryCapabilities": {"supportsOrderBy": True},
        "maxRecordCount": 2000,
        "dateFieldsTimeReference": {"timeZone": "UTC"},
    }


def fetch_from(metadata_by_layer):
    by_url = {CONTRACT["layers"][name]["metadata_url"]: value for name, value in metadata_by_layer.items()}

    def fetch(url):
        value = by_url[url]
        if isinstance(value, Exception):
            raise value
        return value

    return fetch


def all_matching():
    return {name: live_like(name) for name in CONTRACT["layers"]}


# ------------------------------------------------------------------------------
# Comparison
# ------------------------------------------------------------------------------
def test_matching_metadata_reports_no_drift():
    reports = check(CONTRACT, fetch_from(all_matching()))
    assert [r.status for r in reports] == ["ok"] * len(CONTRACT["layers"]) and exit_code(reports) == 0
    assert format_report(reports).endswith("No drift.\n")


def test_missing_field_is_actionable_drift():
    metadata = all_matching()
    metadata[OFFENSES]["fields"] = [f for f in metadata[OFFENSES]["fields"] if f["name"] != "OffenseCustom"]
    reports = check(CONTRACT, fetch_from(metadata))
    assert exit_code(reports) == 1
    assert reports[0].differences == [
        "field OffenseCustom (esriFieldTypeString) is missing; queries, sorts or answers that use it will fail"
    ]


def test_changed_field_type_is_drift():
    metadata = all_matching()
    for f in metadata[OFFENSES]["fields"]:
        if f["name"] == "OccurrenceDatetime":
            f["type"] = "esriFieldTypeString"
    differences = check(CONTRACT, fetch_from(metadata))[0].differences
    assert differences == ["field OccurrenceDatetime changed type from esriFieldTypeDate to esriFieldTypeString"]


def test_permits_record_id_or_issue_date_change_is_drift():
    metadata = all_matching()
    metadata[PERMITS]["fields"] = [f for f in metadata[PERMITS]["fields"] if f["name"] != "PermitNum"]
    for f in metadata[PERMITS]["fields"]:
        if f["name"] == "IssuedDateDtm":
            f["type"] = "esriFieldTypeString"
    report = next(r for r in check(CONTRACT, fetch_from(metadata)) if r.layer == PERMITS)
    assert report.status == "drift"
    assert sorted(report.differences) == [
        "field IssuedDateDtm changed type from esriFieldTypeDate to esriFieldTypeString",
        "field PermitNum (esriFieldTypeString) is missing; queries, sorts or answers that use it will fail",
    ]


@pytest.mark.parametrize(
    "change, expected_text",
    [
        ({"capabilities": "Extract"}, "capability Query is no longer offered"),
        ({"supportedQueryFormats": "geoJSON, PBF"}, "query format JSON is no longer supported"),
        ({"supportsAdvancedQueries": False}, "supportsAdvancedQueries is no longer true"),
        ({"advancedQueryCapabilities": {}}, "supportsOrderBy is no longer true"),
        ({"maxRecordCount": 20}, "maxRecordCount is 20, below the 50 records"),
        ({"dateFieldsTimeReference": {"timeZone": "US Mountain Standard Time"}}, "TIMESTAMP date filters would select the wrong hours"),
    ],
)
def test_capability_and_time_zone_changes_are_drift(change, expected_text):
    metadata = {**live_like(OFFENSES), **change}
    differences = compare(CONTRACT["layers"][OFFENSES], metadata)
    assert len(differences) == 1 and expected_text in differences[0]


def test_unavailable_source_is_not_drift():
    metadata = all_matching()
    metadata[OFFENSES] = SourceUnavailable("HTTP 503")
    reports = check(CONTRACT, fetch_from(metadata))
    assert [r.status for r in reports] == ["unavailable"] + ["ok"] * OTHER_LAYERS and exit_code(reports) == 2
    assert "likely temporary; contract not checked" in format_report(reports)


def test_drift_takes_precedence_over_unavailability():
    metadata = all_matching()
    metadata[OFFENSES] = SourceUnavailable("timeout")
    metadata["query_tempe_street_closures"]["maxRecordCount"] = 10
    assert exit_code(check(CONTRACT, fetch_from(metadata))) == 1


def test_gone_layer_is_drift():
    metadata = all_matching()
    metadata[OFFENSES] = LayerGone("ArcGIS error 499: Token Required")
    report = check(CONTRACT, fetch_from(metadata))[0]
    assert report.status == "drift" and "no longer public" in report.differences[0]


def test_contract_is_never_rewritten(tmp_path, monkeypatch):
    path = tmp_path / "contract.json"
    original = json.dumps(CONTRACT)
    path.write_text(original)
    metadata = all_matching()
    metadata[OFFENSES] = SourceUnavailable("down")
    monkeypatch.setattr(drift_check, "fetch_metadata", fetch_from(metadata))
    monkeypatch.setattr(drift_check, "check", lambda contract: check(contract, drift_check.fetch_metadata))
    assert drift_check.main(["--contract", str(path)]) == 2
    assert path.read_text() == original


# ------------------------------------------------------------------------------
# Fetch classification (requests is faked; nothing leaves the process)
# ------------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, status_code, payload=None, json_error=False):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._payload


def fake_get(responses, calls):
    def get(url, **kwargs):
        calls.append(url)
        response = responses[min(len(calls), len(responses)) - 1]
        if isinstance(response, Exception):
            raise response
        return response

    return get


@pytest.mark.parametrize(
    "responses, message",
    [
        ([FakeResponse(503)], "HTTP 503"),
        ([requests.Timeout()], "request failed: Timeout"),
        ([FakeResponse(200, json_error=True)], "response is not JSON"),
        ([FakeResponse(200, {"error": {"code": 500, "message": "Internal error"}})], "ArcGIS error 500"),
        ([FakeResponse(200, {"name": "layer"})], "metadata has no fields list"),
    ],
)
def test_temporary_failures_are_retried_then_reported_unavailable(monkeypatch, responses, message):
    calls = []
    monkeypatch.setattr(drift_check.requests, "get", fake_get(responses, calls))
    monkeypatch.setattr(drift_check.time, "sleep", lambda seconds: None)
    with pytest.raises(SourceUnavailable, match=message):
        fetch_metadata("https://example.invalid/layer/0")
    assert len(calls) == 2


@pytest.mark.parametrize(
    "response",
    [FakeResponse(404), FakeResponse(200, {"error": {"code": 499, "message": "Token Required"}}),
     FakeResponse(200, {"error": {"code": 400, "message": "Invalid URL"}})],
)
def test_missing_or_private_layer_is_reported_as_gone(monkeypatch, response):
    monkeypatch.setattr(drift_check.requests, "get", fake_get([response], []))
    with pytest.raises(LayerGone):
        fetch_metadata("https://example.invalid/layer/0")


def test_recovery_on_retry_returns_metadata(monkeypatch):
    calls = []
    good = FakeResponse(200, live_like(OFFENSES))
    monkeypatch.setattr(drift_check.requests, "get", fake_get([FakeResponse(502), good], calls))
    monkeypatch.setattr(drift_check.time, "sleep", lambda seconds: None)
    assert fetch_metadata("https://example.invalid/layer/0")["maxRecordCount"] == 2000 and len(calls) == 2


# ------------------------------------------------------------------------------
# Contract and code stay in step
# ------------------------------------------------------------------------------
@pytest.mark.parametrize("tool", build_default_tool_registry().list_tools(), ids=lambda t: t.name)
def test_contract_covers_every_field_the_tool_uses(tool):
    expected = CONTRACT["layers"][tool.name]
    used = set(tool.output_fields) | set(tool.sortable_fields) | set(tool.date_filter.fields)
    assert used <= set(expected["fields"])
    assert expected["metadata_url"] == tool.endpoint[: -len("/query")]
    for date_field in tool.date_filter.fields:
        assert expected["fields"][date_field] == "esriFieldTypeDate"


def test_contract_fixture_helper_is_not_mutating_the_contract():
    before = copy.deepcopy(CONTRACT)
    all_matching()
    assert CONTRACT == before
