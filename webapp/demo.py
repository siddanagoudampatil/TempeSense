"""
Credential-free demo backend: the real agent with label-derived replies in
place of a model, the synthetic ArcGIS server in place of the network, and a
fixed Phoenix clock, as in the evaluation replay.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from evaluation.harness import CASE_SETS, ROUTING_PROMPT_PREFIX, load_cases
from intents import INTENT_PROMPT_PREFIX
from evaluation.synthetic import SyntheticArcGISTransport
from run_municipal_agent import LLMUnavailableError, MunicipalAgent, build_default_tool_registry

EXAMPLES_PATH = Path(__file__).resolve().parent / "demo_examples.json"
# The evaluation's clock: Wednesday, so "this weekend" is 2026-12-19 to 2026-12-20.
DEMO_NOW = datetime.fromisoformat("2026-12-16T10:00:00-07:00")


def _normalize(question: str) -> str:
    return " ".join(question.lower().split()).rstrip("?.! ")


class DemoCatalog:
    """Labeled questions the demo can answer: its own examples plus every labeled evaluation case."""

    def __init__(self, examples: List[Dict[str, Any]], labels: Dict[str, Dict[str, Any]]) -> None:
        self.examples = examples
        self._labels = labels

    @classmethod
    def load(cls) -> "DemoCatalog":
        examples = json.loads(EXAMPLES_PATH.read_text(encoding="utf-8"))["examples"]
        labels: Dict[str, Dict[str, Any]] = {}
        for case_set in CASE_SETS:
            for case in load_cases(case_set):
                expect = case["expect"]
                if expect.get("tool") and "filter" in expect:
                    labels[_normalize(case["question"])] = {"tool": expect["tool"], "filter": expect["filter"]}
        for example in examples:
            if example.get("tool"):
                labels[_normalize(example["question"])] = example
        return cls(examples, labels)

    def label(self, question: str) -> Optional[Mapping[str, Any]]:
        return self._labels.get(_normalize(question))


class DemoModel:
    """Stands in for the model: routes and extracts from the question's label."""

    name = "demo (label-derived replies, no model)"

    def __init__(self, catalog: DemoCatalog) -> None:
        self._catalog = catalog

    def complete(self, messages: List[Dict[str, str]], timeout: float) -> str:
        label = self._catalog.label(messages[1]["content"])
        if label is None:
            raise LLMUnavailableError("demo mode has no reply for this question")
        if messages[0]["content"].startswith(INTENT_PROMPT_PREFIX):
            return json.dumps({"intent": "data", "dataset": label["tool"]})
        if messages[0]["content"].startswith(ROUTING_PROMPT_PREFIX):
            return json.dumps({"tool_name": label["tool"], "reasoning": "demo label"})
        # Extra messages after the question carry feedback: a correction, a repair
        # or a zero-result relaxation, which the demo answers with relaxed_filter.
        is_retry = len(messages) > 2
        where = label.get("relaxed_filter", label["filter"]) if is_retry else label["filter"]
        return json.dumps({"where": where})


def build_demo_agent(catalog: DemoCatalog) -> MunicipalAgent:
    registry = build_default_tool_registry()
    return MunicipalAgent(
        registry=registry,
        llm=DemoModel(catalog),
        transport=SyntheticArcGISTransport(registry.list_tools()),
        clock=lambda: DEMO_NOW,
    )
