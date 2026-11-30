"""Split a question that spans both datasets into one sub-question per tool.

plan_request(text) -> [(tool_name, sub_question), ...] when the question clearly asks about both
closures and offenses, otherwise None (the normal single-tool path then runs).

Deterministic on purpose: it only splits at clause boundaries ("..., and were there ..." or ";") and
only when every clause has cues for exactly one dataset. Anything unclear returns None, so a
normal single-domain question is never split.
"""

from __future__ import annotations

import re
from typing import List, Optional, Tuple

CLOSURES = "query_tempe_street_closures"
OFFENSES = "query_tempe_general_offenses"

_CLOSURE_CUES = re.compile(
    r"\b(closures?|closed|restrictions?|construction|barricades?|lane|lanes|detours?|road\s?work|permits?)\b", re.I)
_OFFENSE_CUES = re.compile(
    r"\b(thefts?|offenses?|crimes?|burglar\w*|assaults?|robber\w*|police|stolen|vandal\w*|shoplift\w*|"
    r"incidents?|arrests?|break-?ins?)\b", re.I)
_SPLIT = re.compile(
    r"\s*;\s*|\s*,?\s+\band\b\s+(?=(?:were|was|are|is|any|did|do|does|have|has|what|how|show|list|give|tell)\b)", re.I)
_STREET = re.compile(
    r"\b(?:[NSEW]\.?\s+)?[A-Z][\w']*(?:\s+[A-Z][\w']*)*\s+(?:Ave|Avenue|Rd|Road|St|Street|Blvd|Dr|Drive|Way|Ln|Lane|Pkwy|Ct|Pl)\b")
_NEARBY = re.compile(r"\b(nearby|near there|in the area|around there)\b", re.I)


def _domain(clause: str) -> Optional[str]:
    c, o = bool(_CLOSURE_CUES.search(clause)), bool(_OFFENSE_CUES.search(clause))
    if c and not o:
        return CLOSURES
    if o and not c:
        return OFFENSES
    return None


def _street(text: str) -> Optional[str]:
    m = _STREET.search(text)
    return m.group(0) if m else None


def plan_request(text: str) -> Optional[List[Tuple[str, str]]]:
    clauses = [c.strip(" ,.?") for c in _SPLIT.split(text or "") if c and c.strip(" ,.?")]
    if len(clauses) < 2:
        return None
    grouped: dict = {}
    for clause in clauses:
        dom = _domain(clause)
        if dom is None:
            return None
        grouped.setdefault(dom, []).append(clause)
    if len(grouped) != 2:
        return None
    plan = []
    for tool in (CLOSURES, OFFENSES):
        sub = " and ".join(grouped[tool])
        if not _street(sub):
            street = next((s for s in (_street(c) for c in clauses) if s), None)
            if street:
                sub = _NEARBY.sub(f"near {street}", sub, count=1) if _NEARBY.search(sub) else f"{sub} near {street}"
        plan.append((tool, sub[:1].upper() + sub[1:] + "?"))
    return plan
