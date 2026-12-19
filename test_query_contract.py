"""
Offline tests for the ArcGIS query contract: the request-building boundary,
response handling, and the per-run budget. No network access is needed.
"""

import pytest

from offline_fakes import (
    FakeArcGISTransport,
    arcgis_error_response,
    features_response,
    http_error_response,
)
from run_municipal_agent import (
    RESTRICTED_LOCATION_FIELDS,
    ArcGISClient,
    ArcGISQueryError,
    BudgetExhausted,
    GeneralOffensesQueryArgs,
    GeneralOffensesTool,
    QueryContractError,
    RunBudget,
    StreetClosuresQueryArgs,
    StreetClosuresTool,
    TransportResponse,
    UpstreamError,
    build_default_tool_registry,
    build_query_request,
    normalize_order_by,
    normalize_out_fields,
    normalize_where_clause,
)

OFFENSES = GeneralOffensesTool()
CLOSURES = StreetClosuresTool()


def offenses_args(**overrides):
    return GeneralOffensesQueryArgs(**overrides)


def problems_of(callable_, *args):
    with pytest.raises(QueryContractError) as raised:
        callable_(*args)
    return raised.value.problems


# ------------------------------------------------------------------------------
# WHERE clause grammar
# ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "where, expected",
    [
        ("1=1", "1 = 1"),
        ("characterarea LIKE '%ASU%'", "CharacterArea LIKE '%ASU%'"),
        (
            "(PlaceName LIKE '%Paseo%' OR ObfuscatedAddress LIKE '%Paseo%') and OffenseCustom like '%THEFT%'",
            "(PlaceName LIKE '%Paseo%' OR ObfuscatedAddress LIKE '%Paseo%') AND OffenseCustom LIKE '%THEFT%'",
        ),
        ("PostalCode IN ('85281', '85282')", "PostalCode IN ('85281', '85282')"),
        ("OccurrenceYear BETWEEN 2023 AND 2024", "OccurrenceYear BETWEEN 2023 AND 2024"),
        ("ParkName IS NOT NULL", "ParkName IS NOT NULL"),
        ("NOT OffenseCustom NOT LIKE '%DRUG%'", "NOT OffenseCustom NOT LIKE '%DRUG%'"),
        ("OccurrenceHour >= 22 OR OccurrenceHour < 4", "OccurrenceHour >= 22 OR OccurrenceHour < 4"),
        ("PostalCode != '85281'", "PostalCode <> '85281'"),
        ("PlaceName = 'Joe''s Bar'", "PlaceName = 'Joe''s Bar'"),
    ],
)
def test_where_clause_accepts_supported_syntax_and_canonicalizes(where, expected):
    assert normalize_where_clause(where, OFFENSES.output_fields) == expected


@pytest.mark.parametrize(
    "where",
    [
        "",
        "   ",
        "PlaceName LIKE '%x%' -- comment",
        "PlaceName = 'x'; DROP TABLE offenses",
        'PlaceName = "Paseo"',
        "UPPER(PlaceName) LIKE '%PASEO%'",
        "PlaceName IN (SELECT PlaceName FROM offenses)",
        "PlaceName = ObfuscatedAddress",
        "'85281' = PostalCode",
        "2 = 2",
        "PlaceName LIKE 5",
        "PlaceName LIKE '%unterminated",
        "OccurrenceYear = 2024 + 1",
        "PlaceName LIKE '%x%' AND",
        "(PlaceName LIKE '%x%'",
        "PlaceName",
        "PlaceName NOT IS NULL",
        "PlaceName LIKE '%x%' ESCAPE '!'",
        "(" * 12 + "PlaceName = 'x'" + ")" * 12,
        "PlaceName = '" + "x" * 300 + "'",
        "PlaceName = 'x' OR " * 200 + "1=1",
    ],
)
def test_where_clause_rejects_unsupported_syntax(where):
    assert problems_of(normalize_where_clause, where, OFFENSES.output_fields)


def test_where_clause_reports_every_unknown_field():
    problems = problems_of(
        normalize_where_clause,
        "City = 'Tempe' AND Location = 'Downtown' AND CharacterArea LIKE '%DT%'",
        OFFENSES.output_fields,
    )
    assert any("'City'" in p for p in problems)
    assert any("'Location'" in p for p in problems)
    assert not any("CharacterArea" in p for p in problems)


@pytest.mark.parametrize("field", sorted(RESTRICTED_LOCATION_FIELDS))
def test_where_clause_rejects_restricted_location_fields(field):
    problems = problems_of(normalize_where_clause, f"{field} > 0", OFFENSES.output_fields)
    assert any("restricted" in p for p in problems)


def test_where_clause_reports_unknown_fields_alongside_syntax_errors():
    problems = problems_of(normalize_where_clause, "Latitude > 0 AND UPPER(x) = 'A'", OFFENSES.output_fields)
    assert any("restricted" in p for p in problems)
    assert any("syntax" in p for p in problems)


# ------------------------------------------------------------------------------
# Output fields
# ------------------------------------------------------------------------------
def test_wildcard_projection_expands_to_allowlist_without_restricted_fields():
    resolved = normalize_out_fields("*", OFFENSES.output_fields)
    assert set(resolved) == set(OFFENSES.output_fields)
    assert not set(resolved) & RESTRICTED_LOCATION_FIELDS


@pytest.mark.parametrize(
    "out_fields",
    ["*,PlaceName", "PlaceName,*", "", "PlaceName,,OffenseCustom", "PlaceName,NotAField"],
)
def test_out_fields_rejects_malformed_or_unknown_projections(out_fields):
    assert problems_of(normalize_out_fields, out_fields, OFFENSES.output_fields)


@pytest.mark.parametrize("field", sorted(RESTRICTED_LOCATION_FIELDS))
def test_every_out_field_is_checked_for_restricted_fields(field):
    # The restricted field is last so a check of only the first item would miss it.
    problems = problems_of(normalize_out_fields, f"PrimaryKey,PlaceName,{field}", OFFENSES.output_fields)
    assert problems == [f"field '{field}' is a restricted location field and may not be used"]


def test_out_fields_are_canonicalized_and_deduplicated():
    assert normalize_out_fields(" placename , PLACENAME,PrimaryKey", OFFENSES.output_fields) == (
        "PlaceName",
        "PrimaryKey",
    )


# ------------------------------------------------------------------------------
# Sort fields
# ------------------------------------------------------------------------------
def test_sort_accepts_multiple_allowed_fields():
    assert normalize_order_by("occurrenceyear desc, OBJECTID", OFFENSES.sortable_fields) == (
        "OccurrenceYear DESC",
        "OBJECTID ASC",
    )


@pytest.mark.parametrize(
    "order_by",
    [
        "OBJECTID DESC, Latitude ASC",
        "OBJECTID DESC, report_date DESC",
        "OBJECTID DESC, PlaceName ASC",
        "OBJECTID DOWN",
        "OBJECTID DESC; DROP",
        "OBJECTID, OccurrenceYear, OccurrenceDatetime, OBJECTID",
    ],
)
def test_every_sort_item_is_checked(order_by):
    assert problems_of(normalize_order_by, order_by, OFFENSES.sortable_fields)


def test_missing_sort_defaults_but_hallucinated_sort_is_no_longer_rewritten():
    assert GeneralOffensesQueryArgs(order_by_fields=None).order_by_fields == "OBJECTID DESC"
    assert GeneralOffensesQueryArgs(order_by_fields="report_date DESC").order_by_fields == "report_date DESC"
    assert problems_of(build_query_request, OFFENSES, offenses_args(order_by_fields="report_date DESC"))


# ------------------------------------------------------------------------------
# Request boundary
# ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "tool, args",
    [(OFFENSES, GeneralOffensesQueryArgs()), (CLOSURES, StreetClosuresQueryArgs())],
)
def test_default_arguments_build_a_valid_request(tool, args):
    request = build_query_request(tool, args)
    assert request.params["returnGeometry"] == "false"
    assert not set(request.out_fields) & RESTRICTED_LOCATION_FIELDS


def test_registered_tool_allowlists_exclude_restricted_fields():
    for tool in build_default_tool_registry().list_tools():
        assert not set(tool.output_fields) & RESTRICTED_LOCATION_FIELDS
        assert not set(tool.sortable_fields) & RESTRICTED_LOCATION_FIELDS
        assert set(tool.sortable_fields) <= set(tool.output_fields)


def test_misconfigured_allowlist_is_a_programming_error():
    class LeakyTool(GeneralOffensesTool):
        output_fields = GeneralOffensesTool.output_fields | {"Latitude"}

    with pytest.raises(RuntimeError, match="restricted"):
        build_query_request(LeakyTool(), offenses_args())


def test_request_reports_problems_from_every_part_at_once():
    args = offenses_args(where="City = 'Tempe'", out_fields="Longitude", order_by_fields="Latitude DESC")
    problems = problems_of(build_query_request, OFFENSES, args)
    assert len(problems) == 3


def test_request_reports_a_field_misused_in_several_parts_once():
    args = offenses_args(where="Latitude > 33.4", out_fields="PrimaryKey,Latitude")
    assert problems_of(build_query_request, OFFENSES, args) == [
        "field 'Latitude' is a restricted location field and may not be used"
    ]


def test_request_rechecks_record_count_when_pydantic_is_bypassed():
    args = GeneralOffensesQueryArgs.model_construct(
        where="1=1", out_fields="PrimaryKey", order_by_fields="OBJECTID DESC", result_record_count=500
    )
    assert any("result_record_count" in p for p in problems_of(build_query_request, OFFENSES, args))


# ------------------------------------------------------------------------------
# Dispatch and response handling
# ------------------------------------------------------------------------------
def test_execute_validates_before_sending():
    transport = FakeArcGISTransport([features_response({"PrimaryKey": "1"})])
    with pytest.raises(QueryContractError):
        OFFENSES.execute(offenses_args(out_fields="*,Latitude"), transport=transport)
    assert transport.sent == []


def test_response_attributes_are_limited_to_requested_fields():
    transport = FakeArcGISTransport(
        [features_response({"PrimaryKey": "1", "PlaceName": "Paseo", "Latitude": 33.4, "XCoordinate": 1.0})]
    )
    data = OFFENSES.execute(offenses_args(out_fields="PrimaryKey,PlaceName"), transport=transport)
    assert data == {"features": [{"attributes": {"PrimaryKey": "1", "PlaceName": "Paseo"}}]}
    assert transport.requests[0].params["outFields"] == "PrimaryKey,PlaceName"


def fetch_with(reply):
    client = ArcGISClient(FakeArcGISTransport([reply]), RunBudget())
    return client.fetch(OFFENSES, offenses_args())


@pytest.mark.parametrize(
    "reply",
    [arcgis_error_response(400, "Invalid where"), http_error_response(400)],
)
def test_query_errors_are_repairable(reply):
    with pytest.raises(ArcGISQueryError):
        fetch_with(reply)


@pytest.mark.parametrize(
    "reply",
    [
        http_error_response(503),
        http_error_response(500),
        http_error_response(429),
        arcgis_error_response(500, "Internal error"),
        arcgis_error_response(498, "Invalid token"),
        TransportResponse(status_code=200, payload=None),
        TransportResponse(status_code=200, payload={"features": "nope"}),
        ConnectionError("connection refused"),
    ],
)
def test_upstream_failures_are_not_repairable(reply):
    with pytest.raises(UpstreamError):
        fetch_with(reply)


# ------------------------------------------------------------------------------
# Run budget
# ------------------------------------------------------------------------------
class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_budget_counts_calls_and_stops_at_the_limit():
    budget = RunBudget(max_llm_calls=1, max_arcgis_requests=1)
    budget.start_llm_call(60)
    budget.start_arcgis_request(15)
    with pytest.raises(BudgetExhausted, match="LLM"):
        budget.start_llm_call(60)
    with pytest.raises(BudgetExhausted, match="ArcGIS"):
        budget.start_arcgis_request(15)
    assert (budget.llm_calls, budget.arcgis_requests) == (1, 1)


def test_budget_caps_timeouts_by_time_remaining():
    clock = FakeClock()
    budget = RunBudget(deadline_seconds=20, clock=clock)
    assert budget.start_llm_call(60) == 20
    clock.now = 12
    assert budget.start_arcgis_request(15) == 8
    clock.now = 20
    with pytest.raises(BudgetExhausted, match="deadline"):
        budget.start_arcgis_request(15)
    assert budget.arcgis_requests == 1
