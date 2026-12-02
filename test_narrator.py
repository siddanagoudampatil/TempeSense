"""Offline tests for the plain-English answer layer."""

from datetime import datetime
from unittest.mock import patch

import pytest

import run_municipal_agent as agent_mod
from date_windows import AZ_TZ
from narrator import (MAX_LISTED, check_grounding, clean_address, clean_offense, describe_window, fmt_date,
                      fmt_datetime, narrate)

NOW = datetime(2026, 11, 13, 12, 0, tzinfo=AZ_TZ)
OFF, CLO = "query_tempe_general_offenses", "query_tempe_street_closures"


def ms(y, m, d, h=0, mi=0):
    return int(datetime(y, m, d, h, mi, tzinfo=AZ_TZ).timestamp() * 1000)


def offense(i=1, **kw):
    rec = {"PrimaryKey": f"TE2026900{i:02d}", "OccurrenceDatetime": ms(2026, 10, 19, 15, 45),
           "OffenseCustom": "[23H] THEFT OF BICYCLE   ", "ObfuscatedAddress": "7XX E APACHE BLVD",
           "PlaceName": "THE DISTRICT  ", "CharacterArea": "Apache"}
    rec.update(kw)
    return rec


def closure(**kw):
    rec = {"PermitNumber": "TCP261333", "StreetLocation": "MILL AVE", "RestrictionType": "Roadway Closure",
           "StartDate": ms(2026, 6, 8), "EndDate": ms(2026, 6, 21), "LocationFrom": "UNIVERSITY DR",
           "LocationTo": "5TH ST", "WorkType": "WATER LINE"}
    rec.update(kw)
    return rec


def result(tool, records, **kw):
    base = {"tool": tool, "arguments": {"date_range": None, "result_record_count": 50}, "relaxed": False, "records": records}
    base.update(kw)
    return base


# --------------------------------------------------------------- formatting
@pytest.mark.parametrize("raw,expected", [
    ("[23H] THEFT OF BICYCLE     ", "Theft of bicycle"),
    ("THEFT FROM BUILDING", "Theft from building"),
    ("[23G]  THEFT OF MEANS OF TRANSPORTATION (TRAILER REMOVED FROM MOTOR VEHICLE)",
     "Theft of means of transportation (trailer removed from motor vehicle)"),
    (None, "Offense (type not given)"),
])
def test_clean_offense(raw, expected):
    assert clean_offense(raw) == expected


@pytest.mark.parametrize("raw,expected", [
    ("7XX E APACHE BLVD", "the 700 block of E Apache Blvd"),
    ("1XXX S 8TH ST", "the 1000 block of S 8th St"),
    ("12X W UNIVERSITY DR", "the 120 block of W University Dr"),
    ("E APACHE BLVD", "E Apache Blvd"),
    ("", ""),
    (None, ""),
])
def test_clean_address(raw, expected):
    assert clean_address(raw) == expected


def test_masked_address_never_becomes_a_specific_house_number():
    assert "7" not in clean_address("7XX E APACHE BLVD").replace("700", "")


def test_dates_are_shown_in_arizona_time():
    d = datetime.fromtimestamp(ms(2026, 10, 19, 23, 30) / 1000, AZ_TZ)
    assert fmt_date(d) == "Oct 19, 2026" and fmt_datetime(d) == "Oct 19, 2026 at 11:30 PM"
    assert fmt_datetime(datetime(2026, 1, 2, 0, 5, tzinfo=AZ_TZ)) == "Jan 2, 2026 at 12:05 AM"


@pytest.mark.parametrize("spec,expected", [
    ("today", "on Nov 13, 2026"),
    ("last_month", "from Oct 1, 2026 to Oct 31, 2026"),
    ("this_weekend", "from Nov 14, 2026 to Nov 15, 2026"),
    ("2026-10-01..2026-10-31", None),   # reported only if the resolver accepts it; checked below
    (None, None),
    ("not_a_window", None),
])
def test_describe_window(spec, expected):
    got = describe_window(spec, NOW)
    if spec == "2026-10-01..2026-10-31":
        assert got is None or "Oct 1, 2026" in got
    else:
        assert got == expected


# --------------------------------------------------------------- offense answers
def test_offense_answer_cites_every_record_with_date_place_and_masked_block():
    out = narrate(result(OFF, [offense(1), offense(2, OffenseCustom="THEFT FROM BUILDING")],
                         arguments={"date_range": "last_month", "result_record_count": 50}), NOW)
    text = out["text"]
    assert "I found 2 offenses from Oct 1, 2026 to Oct 31, 2026" in text
    assert "TE202690001" in text and "TE202690002" in text
    assert "Theft of bicycle" in text and "Oct 19, 2026 at 3:45 PM" in text
    assert "the 700 block of E Apache Blvd" in text and "The District" in text and "(Apache area)" in text
    assert "By type: 1 theft of bicycle; 1 theft from building." in text
    assert "masked by the City" in text and "Arizona time" in text
    assert out["record_ids"] == ["TE202690001", "TE202690002"] and out["ungrounded"] == []


def test_single_record_uses_singular_and_no_breakdown():
    text = narrate(result(OFF, [offense()]), NOW)["text"]
    assert "I found 1 offense " in text and "By type" not in text


def test_long_result_lists_ten_and_says_how_many_more():
    recs = [offense(i) for i in range(1, 26)]
    out = narrate(result(OFF, recs, arguments={"date_range": None, "result_record_count": 50}), NOW)
    assert out["text"].count("TE2026900") == MAX_LISTED
    assert "...and 15 more in the returned records." in out["text"]
    assert "I found 25 offenses" in out["text"] and out["ungrounded"] == []


def test_hitting_the_record_limit_is_disclosed():
    out = narrate(result(OFF, [offense(i) for i in range(1, 6)], arguments={"result_record_count": 5}), NOW)
    assert "limited to 5 records" in out["text"]
    out = narrate(result(OFF, [offense(1)], arguments={"result_record_count": 5}), NOW)
    assert "limited to" not in out["text"]


def test_missing_fields_do_not_crash_or_invent_values():
    sparse = {"PrimaryKey": "TE202699999", "OffenseCustom": None, "OccurrenceDatetime": None,
              "ObfuscatedAddress": None, "PlaceName": None, "CharacterArea": None}
    text = narrate(result(OFF, [sparse]), NOW)["text"]
    assert "TE202699999" in text and "date not given" in text and "type not given" in text


def test_coordinates_never_appear_even_if_present_in_a_record():
    text = narrate(result(OFF, [offense(Latitude=33.4, Longitude=-111.9)]), NOW)["text"]
    assert "33.4" not in text and "111.9" not in text


# --------------------------------------------------------------- closure answers
def test_closure_answer_has_permit_street_dates_and_work():
    out = narrate(result(CLO, [closure()], arguments={"date_range": "today", "result_record_count": 50}), NOW)
    text = out["text"]
    assert "I found 1 permit active on Nov 13, 2026" in text
    assert "TCP261333: Roadway Closure on Mill Ave between University Dr and 5th St, Jun 8, 2026 to Jun 21, 2026 (Water line)" in text
    assert "Arizona time" not in text and "masked" not in text           # offense-only notes
    assert out["record_ids"] == ["TCP261333"] and out["ungrounded"] == []


# --------------------------------------------------------------- empty, relaxed, refused, error
def test_zero_records_is_honest_about_what_it_means():
    out = narrate(result(CLO, [], arguments={"date_range": "this_weekend"}), NOW)
    assert "I found 0 permit records" in out["text"] and "no matching record, not necessarily that nothing happened" in out["text"]
    assert out["record_ids"] == [] and out["ungrounded"] == []


def test_relaxed_results_are_flagged_before_anything_else():
    out = narrate(result(CLO, [closure()], relaxed=True), NOW)
    assert out["text"].startswith("Heads up: nothing matched your exact question")


def test_refused_and_out_of_scope_answers_are_the_message():
    for status in ("refused", "out_of_scope"):
        out = narrate({"status": status, "message": "No can do.", "records": []}, NOW)
        assert out["text"] == "No can do." and out["record_ids"] == []


def test_error_answer_says_nothing_was_found():
    out = narrate({"tool": CLO, "error": "ArcGIS still rejected the query", "records": []}, NOW)
    assert "couldn't complete" in out["text"] and "no records to report" in out["text"]


def test_source_line_names_the_endpoint_when_the_tool_is_known():
    class T:
        display_name = "Street Closures"
        endpoint = "https://example.test/FeatureServer/0/query"

    text = narrate(result(CLO, [closure()]), NOW, T())["text"]
    assert "Source: City of Tempe Open Data, Street Closures (https://example.test/FeatureServer/0)." in text


def test_answers_are_deterministic():
    r = result(OFF, [offense(1), offense(2)])
    assert narrate(r, NOW) == narrate(r, NOW)


# --------------------------------------------------------------- the grounding verifier actually catches things
def test_grounding_flags_an_invented_record_id():
    assert any("TE209999999" in p for p in check_grounding("See TE209999999.", {"TE202690001"}, set(), 1))


def test_grounding_flags_an_invented_date():
    assert any("Mar 3, 2026" in p for p in check_grounding("It happened Mar 3, 2026.", set(), {"Oct 1, 2026"}, 0))


def test_grounding_flags_a_wrong_count():
    assert any("count 9" in p for p in check_grounding("I found 9 offenses.", set(), set(), 2))


def test_grounding_accepts_a_correct_claim_set():
    assert check_grounding("I found 2 offenses. TE202690001 on Oct 1, 2026.", {"TE202690001"}, {"Oct 1, 2026"}, 2) == []


def test_grounding_flags_unsupported_street_claim():
    records = [closure(StreetLocation="MILL AVE")]
    problems = check_grounding(
        "Roadway Closure on Apache Blvd.",
        {"TCP261333"},
        set(),
        1,
        records=records,
    )
    assert any("Apache Blvd" in p for p in problems)


def test_grounding_flags_unsupported_work_type_claim():
    records = [closure(WorkType="WATER LINE")]
    problems = check_grounding(
        "The closure is for sewer construction.",
        {"TCP261333"},
        set(),
        1,
        records=records,
    )
    assert any("sewer construction" in p.lower() for p in problems)


def test_grounding_flags_unsupported_offense_claim():
    records = [offense(OffenseCustom="[23H] THEFT OF BICYCLE")]
    problems = check_grounding(
        "The record reports an assault.",
        {"TE202690001"},
        set(),
        1,
        records=records,
    )
    assert any("assault" in p.lower() for p in problems)


def test_grounding_accepts_supported_record_claims():
    records = [closure()]
    problems = check_grounding(
        "Roadway Closure on Mill Ave for water line work.",
        {"TCP261333"},
        set(),
        1,
        records=records,
    )
    assert problems == []


# --------------------------------------------------------------- inside the agent
@pytest.fixture
def agent(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    return agent_mod.MunicipalAgent()


def test_agent_result_carries_a_grounded_answer(agent):
    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"features": [{"attributes": offense(1)}, {"attributes": offense(2)}]}

    tool = agent.registry.get(OFF)
    args = tool.args_schema(where="OffenseCustom LIKE '%THEFT%'", result_record_count=5)
    with patch.object(agent_mod.requests, "get", lambda *a, **k: Resp()), \
         patch.object(agent, "_llm_extract_parameters", return_value=args), \
         patch.object(agent, "_llm_route_intent", return_value=OFF):
        out = agent.run("Show thefts")
    assert out["record_count"] == 2 and "TE202690001" in out["answer"] and out["answer_ungrounded"] == []


def test_agent_refusal_and_stop_also_carry_an_answer(agent):
    assert "can't provide exact house numbers" in agent.run("Unmask the address 1XXX E 8th St")["answer"]
    stopped = agent._stop("q", agent.registry.get(CLO), "boom")
    assert "couldn't complete" in stopped["answer"]
