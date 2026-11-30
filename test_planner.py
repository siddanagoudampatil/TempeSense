from unittest.mock import patch

import pytest

import run_municipal_agent as agent_mod
from planner import CLOSURES, OFFENSES, plan_request

R11 = "Any construction closures on Mill Ave this weekend, and were there recent thefts nearby?"
R12 = "Are there closures on Rural Rd next week, and were any offenses reported on Rural Rd last month?"


def test_r11_splits_and_carries_street_into_nearby():
    plan = plan_request(R11)
    assert [t for t, _ in plan] == [CLOSURES, OFFENSES]
    assert "Mill Ave" in plan[1][1] and "nearby" not in plan[1][1]
    assert "this weekend" in plan[0][1] and "recent" in plan[1][1]


def test_r12_splits_keeps_each_time_phrase():
    plan = plan_request(R12)
    assert "next week" in plan[0][1] and "last month" not in plan[0][1]
    assert "last month" in plan[1][1] and "next week" not in plan[1][1]


def test_semicolon_split_and_order_is_stable():
    plan = plan_request("Any thefts on Rural Rd last month; closures on Rural Rd next week?")
    assert [t for t, _ in plan] == [CLOSURES, OFFENSES]


@pytest.mark.parametrize("q", [
    "Were there bicycle thefts on Apache Blvd last month?",
    "Any closures on University Dr and Mill Ave next week?",
    "Show thefts and burglaries on Rural Rd last month",
    "Any closures, and are there thefts?",  # fine to split, but see below
    "What construction is on University Dr?",
    "",
])
def test_single_domain_questions_are_not_split(q):
    if q.startswith("Any closures, and are"):
        assert plan_request(q) is not None
    else:
        assert plan_request(q) is None


def test_unclear_clause_means_no_split():
    assert plan_request("Any closures on Mill Ave, and what is the best pizza nearby?") is None


@pytest.fixture
def agent(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    return agent_mod.MunicipalAgent()


def test_run_calls_each_tool_once_and_combines(agent):
    seen = []

    def fake_run_part(sub, explicit_tool_name=None):
        seen.append(explicit_tool_name)
        return {"tool": explicit_tool_name, "record_count": 2, "records": [{"a": 1}, {"a": 2}],
                "answer": f"answer for {explicit_tool_name}", "answer_ungrounded": [], "relaxed": False}

    real_run = agent.run
    with patch.object(agent, "run", side_effect=lambda q, explicit_tool_name=None: (
            real_run(q) if explicit_tool_name is None else fake_run_part(q, explicit_tool_name))):
        out = agent.run(R11)
    assert seen == [CLOSURES, OFFENSES]
    assert out["tools"] == [CLOSURES, OFFENSES] and out["record_count"] == 4 and len(out["parts"]) == 2
    assert "Part 1" in out["answer"] and "Part 2" in out["answer"] and not out["error"]


def test_explicit_tool_skips_planner(agent):
    with patch.object(agent_mod, "plan_request", side_effect=AssertionError("must not plan")), \
         patch.object(agent, "_extract_validated_args", side_effect=RuntimeError("stop here")):
        out = agent.run(R11, explicit_tool_name=CLOSURES)
    assert out["tool"] == CLOSURES
