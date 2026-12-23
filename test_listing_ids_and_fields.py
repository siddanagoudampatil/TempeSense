"""
Offline tests for listing record IDs, JSON-array output fields, and the offense
category guidance in the extraction prompt.
"""

import pytest

from evaluation.where_eval import matches
from offline_fakes import FakeArcGISTransport, ScriptedLLM, arcgis_error_response, features_response
from run_municipal_agent import (
    GeneralOffensesQueryArgs,
    GeneralOffensesTool,
    MunicipalAgent,
    QueryContractError,
    RunBudget,
    RunOutcome,
    StreetClosuresQueryArgs,
    StreetClosuresTool,
    build_count_request,
    build_query_request,
    normalize_out_fields,
    normalize_where_clause,
)

OFFENSES, CLOSURES = GeneralOffensesTool(), StreetClosuresTool()
LAYERS = [(OFFENSES, GeneralOffensesQueryArgs), (CLOSURES, StreetClosuresQueryArgs)]
LAYER_IDS = ["offenses", "closures"]


def run_agent(llm_replies, transport_replies, query, tool):
    llm = ScriptedLLM(llm_replies)
    transport = FakeArcGISTransport(transport_replies)
    agent = MunicipalAgent(llm=llm, transport=transport, budget_factory=RunBudget)
    result = agent.run(query, explicit_tool_name=tool.name)
    assert (result["llm_calls"], result["arcgis_requests"]) == (len(llm.calls), len(transport.sent))
    return result, llm, transport


def row(tool, record_id, **attributes):
    return {tool.record_id_field: record_id, **attributes}


# ------------------------------------------------------------------------------
# Record IDs in every listing projection
# ------------------------------------------------------------------------------
@pytest.mark.parametrize("tool, args_type", LAYERS, ids=LAYER_IDS)
def test_listing_projection_always_includes_the_record_id(tool, args_type):
    request = build_query_request(tool, args_type(out_fields="OBJECTID"))
    assert request.out_fields == (tool.record_id_field, "OBJECTID")
    assert request.params["outFields"] == f"{tool.record_id_field},OBJECTID"


@pytest.mark.parametrize("tool, args_type", LAYERS, ids=LAYER_IDS)
def test_record_id_is_not_duplicated(tool, args_type):
    id_field = tool.record_id_field
    request = build_query_request(tool, args_type(out_fields=f"OBJECTID,{id_field},{id_field.lower()}"))
    assert request.out_fields == ("OBJECTID", id_field)


@pytest.mark.parametrize("tool, args_type", LAYERS, ids=LAYER_IDS)
def test_wildcard_projection_includes_the_record_id_once(tool, args_type):
    request = build_query_request(tool, args_type(out_fields="*"))
    assert request.out_fields.count(tool.record_id_field) == 1
    assert set(request.out_fields) == set(tool.output_fields)


@pytest.mark.parametrize("tool, args_type", LAYERS, ids=LAYER_IDS)
def test_count_requests_are_unchanged(tool, args_type):
    params = build_count_request(tool, args_type(out_fields="OBJECTID")).params
    assert "outFields" not in params and params["returnCountOnly"] == "true"


@pytest.mark.parametrize("tool", [OFFENSES, CLOSURES], ids=LAYER_IDS)
def test_model_reply_without_the_id_still_lists_citable_records(tool):
    result, _, transport = run_agent(
        [{"where": "1=1", "out_fields": "OBJECTID"}],
        [features_response(row(tool, "SYN-1", OBJECTID=1))],
        "Show the latest records",
        tool,
    )
    assert result["outcome"] == RunOutcome.SUCCESS
    assert transport.requests[0].out_fields[0] == tool.record_id_field
    assert f"Record IDs ({tool.record_id_field}): SYN-1." in result["answer"]


def test_correction_repair_and_relaxation_all_project_the_id():
    tool, id_field = CLOSURES, CLOSURES.record_id_field
    replies = [
        {"where": "Latitude > 33", "out_fields": "StreetLocation"},  # rejected by the guardrail
        {"where": "StreetLocation = 'X'", "out_fields": "StreetLocation"},  # corrected; ArcGIS says 400
        {"where": "StreetLocation LIKE '%MILL%'", "out_fields": "StreetLocation"},  # repair; 0 rows
        {"where": "StreetLocation LIKE '%MI%'", "out_fields": "StreetLocation"},  # relaxation
    ]
    result, _, transport = run_agent(
        replies,
        [
            arcgis_error_response(400, "Unable to complete operation."),
            features_response(),
            features_response(row(tool, "SYN-TCP-9", StreetLocation="MILL AVE")),
        ],
        "Show closures on Mill Ave",
        tool,
    )
    assert result["outcome"] == RunOutcome.SUCCESS and result["broadened_from"] is not None
    assert [request.out_fields for request in transport.requests] == [(id_field, "StreetLocation")] * 3


@pytest.mark.parametrize("tool", [OFFENSES, CLOSURES], ids=LAYER_IDS)
@pytest.mark.parametrize("missing_id", [None, "", "   "], ids=["absent", "empty", "blank"])
def test_response_without_ids_is_an_upstream_error_not_a_listing(tool, missing_id):
    returned = {"OBJECTID": 2} if missing_id is None else {tool.record_id_field: missing_id, "OBJECTID": 2}
    result, llm, _ = run_agent(
        [{"where": "1=1"}],
        [features_response(row(tool, "SYN-1", OBJECTID=1), returned)],
        "Show the latest records",
        tool,
    )
    assert result["outcome"] == RunOutcome.UPSTREAM_ERROR
    assert f"missing {tool.record_id_field} for 1 of 2 record(s)" in result["detail"]
    assert result["records"] == [] and result["answer"] is None
    assert len(llm.calls) == 1  # An upstream failure is never sent back to the model.


# ------------------------------------------------------------------------------
# out_fields as a string or a JSON array
# ------------------------------------------------------------------------------
def test_array_and_string_projections_are_equivalent():
    as_array = build_query_request(CLOSURES, StreetClosuresQueryArgs(out_fields=["StreetLocation", "WorkType"]))
    as_string = build_query_request(CLOSURES, StreetClosuresQueryArgs(out_fields="StreetLocation,WorkType"))
    assert as_array.params == as_string.params


def test_array_duplicates_are_dropped_case_insensitively():
    fields = normalize_out_fields(["WorkType", "worktype", "StreetLocation"], CLOSURES.output_fields)
    assert fields == ("WorkType", "StreetLocation")


def test_array_wildcard_means_every_allowed_field():
    assert set(normalize_out_fields(["*"], OFFENSES.output_fields)) == set(OFFENSES.output_fields)


@pytest.mark.parametrize(
    "out_fields, problem",
    [
        ([], "out_fields is empty"),
        ([1, "PrimaryKey"], "out_fields array entries must all be field-name strings"),
        (["PrimaryKey", None], "out_fields array entries must all be field-name strings"),
        ([["PrimaryKey"]], "out_fields array entries must all be field-name strings"),
        ({"field": "PrimaryKey"}, "out_fields must be a comma-separated string or a JSON array"),
        (["PrimaryKey,OBJECTID"], "PrimaryKey,OBJECTID"),  # One entry is one name; it is not split.
        (["*", "PrimaryKey"], "out_fields wildcard '*' must be used on its own"),
        (["PrimaryKey", ""], "out_fields contains an empty field name"),
    ],
)
def test_malformed_arrays_are_rejected(out_fields, problem):
    with pytest.raises(QueryContractError) as raised:
        normalize_out_fields(out_fields, OFFENSES.output_fields)
    assert any(problem in text for text in raised.value.problems)


@pytest.mark.parametrize("restricted", ["Latitude", "Longitude", "XCoordinate", "YCoordinate"])
def test_arrays_keep_the_restricted_field_rule(restricted):
    with pytest.raises(QueryContractError) as raised:
        build_query_request(OFFENSES, GeneralOffensesQueryArgs(out_fields=["PrimaryKey", restricted]))
    assert f"field '{restricted}' is a restricted location field" in str(raised.value)


def test_valid_array_reply_needs_no_correction_call():
    result, llm, transport = run_agent(
        [{"where": "1=1", "out_fields": ["StreetLocation", "WorkType"]}],
        [features_response(row(CLOSURES, "SYN-TCP-1", StreetLocation="MILL AVE", WorkType="Sewer"))],
        "Show closures",
        CLOSURES,
    )
    assert result["outcome"] == RunOutcome.SUCCESS and len(llm.calls) == 1
    assert transport.requests[0].out_fields == ("PermitNumber", "StreetLocation", "WorkType")


@pytest.mark.parametrize("bad_out_fields", [[7], {"a": 1}, 5])
def test_invalid_array_reply_is_corrected_through_the_guardrail(bad_out_fields):
    result, llm, transport = run_agent(
        [{"where": "1=1", "out_fields": bad_out_fields}, {"where": "1=1", "out_fields": ["StreetLocation"]}],
        [features_response(row(CLOSURES, "SYN-TCP-1", StreetLocation="MILL AVE"))],
        "Show closures",
        CLOSURES,
    )
    assert result["outcome"] == RunOutcome.SUCCESS
    assert len(llm.calls) == 2 and len(transport.requests) == 1


# ------------------------------------------------------------------------------
# Offense category guidance
# ------------------------------------------------------------------------------
# Category labels as they appear in the live layer's OffenseCustom values and the
# synthetic fixtures (labels only, no records).
LABELS = {
    "fixture_vehicle_break_in": "[23F] THEFT FROM MOTOR VEHICLE",
    "live_vehicle_break_in": "[23F] THEFT/BURGLARY FROM VEHICLE",
    "live_vehicle_burglary": "BURGLARY FROM VEHICLE",
    "stolen_vehicle": "[240] MOTOR VEHICLE THEFT",
    "shoplifting": "[23C] SHOPLIFTING",
    "theft_other": "[23H] THEFT OTHER",
    "residential_burglary": "[220] BURGLARY - RESIDENTIAL",
}
CAR_BREAK_IN = "(OffenseCustom LIKE '%FROM MOTOR VEHICLE%' OR OffenseCustom LIKE '%FROM VEHICLE%')"
STOLEN_VEHICLE = "OffenseCustom LIKE '%MOTOR VEHICLE THEFT%'"
SHOPLIFTING = "OffenseCustom LIKE '%SHOPLIFT%'"
ANY_THEFT = "OffenseCustom LIKE '%THEFT%'"


def selected_labels(where):
    clause = normalize_where_clause(where, OFFENSES.output_fields)  # The same validator the agent uses.
    return {name for name, label in LABELS.items() if matches(clause, {"OffenseCustom": label})}


@pytest.mark.parametrize("clause", [CAR_BREAK_IN, STOLEN_VEHICLE, SHOPLIFTING, ANY_THEFT])
def test_prompt_states_each_category_pattern(clause):
    assert clause in OFFENSES.system_prompt


def test_car_break_ins_match_every_vehicle_break_in_label_and_nothing_else():
    assert selected_labels(CAR_BREAK_IN) == {
        "fixture_vehicle_break_in", "live_vehicle_break_in", "live_vehicle_burglary"
    }


def test_stolen_vehicles_are_not_break_ins():
    assert selected_labels(STOLEN_VEHICLE) == {"stolen_vehicle"}


def test_shoplifting_has_its_own_label():
    assert selected_labels(SHOPLIFTING) == {"shoplifting"}
    assert "shoplifting" not in selected_labels(ANY_THEFT)


def test_generic_theft_keeps_its_broad_meaning():
    assert selected_labels(ANY_THEFT) == {
        "fixture_vehicle_break_in", "live_vehicle_break_in", "stolen_vehicle", "theft_other"
    }


def test_category_filter_passes_the_query_validator_in_the_agent():
    result, _, transport = run_agent(
        [{"where": f"CharacterArea LIKE '%DT%' AND {CAR_BREAK_IN}"}],
        [features_response(row(OFFENSES, "SYN-OFF-1002", OffenseCustom=LABELS["fixture_vehicle_break_in"]))],
        "Have there been car break-ins downtown?",
        OFFENSES,
    )
    assert result["outcome"] == RunOutcome.SUCCESS
    assert transport.requests[0].filter_where == (
        "CharacterArea LIKE '%DT%' AND (OffenseCustom LIKE '%FROM MOTOR VEHICLE%' "
        "OR OffenseCustom LIKE '%FROM VEHICLE%')"
    )
