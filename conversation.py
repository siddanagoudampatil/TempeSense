"""
Multi-turn conversations over the agent: one follow-up workflow and bounded,
isolated in-memory sessions.

The only follow-up is a count of the previous answer ("How many are there?").
It reuses the previous successful query's validated source, filter and
resolved date window through MunicipalAgent.count_follow_up, so it makes no
LLM call. Any other question is a new standalone question that establishes
its own context.
"""

from __future__ import annotations

import re
import secrets
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, Optional

from run_municipal_agent import MunicipalAgent, QueryContext

# A count that refers back to the previous answer and names nothing new. A
# question that names its own subject ("How many closures are on Mill Ave?")
# does not match and runs as a new question.
_COUNT_FOLLOW_UP = re.compile(
    r"^\s*(?:and|so|ok(?:ay)?|now)?[\s,]*"
    r"(?:how\s+many(?:\s+(?:are|is|were)\s+(?:there|they|those|these|that))?(?:\s+of\s+(?:them|those|these))?"
    r"|count\s+(?:them|those|these|that)"
    r"|what(?:'s|\s+is)\s+the\s+(?:total|count))"
    r"(?:\s+(?:in\s+total|altogether|total))?\s*[?.!]*\s*$",
    re.IGNORECASE,
)

NO_CONTEXT_MESSAGE = (
    "Which records should I count? There is no earlier answer in this conversation to count. "
    "Ask a full question first, such as \"Show closures on University Drive this weekend\", "
    "or ask the count directly, such as \"How many closures are on University Drive this weekend?\""
)
BROADENED_MESSAGE = (
    "The last answer showed broader results, because the original query found no records. "
    "Should I count the original query or the broader one? Please ask the count as a full question "
    "that names what to count, so the filter is clear."
)


def is_count_follow_up(question: str) -> bool:
    """True for a count that refers to the previous answer and names no subject of its own."""
    return bool(_COUNT_FOLLOW_UP.match(question))


@dataclass
class Session:
    """One conversation's state: only the context of its last answered question."""

    context: Optional[QueryContext] = None


class SessionStore:
    """
    Sessions keyed by unguessable IDs, kept in memory for a local app. At most
    max_sessions are kept; the least recently used is dropped first, and a
    dropped or unknown ID simply starts a new session.
    """

    def __init__(self, max_sessions: int = 200) -> None:
        self.max_sessions = max_sessions
        self._sessions: "OrderedDict[str, Session]" = OrderedDict()
        self._lock = threading.Lock()

    def get_or_create(self, session_id: Optional[str]) -> "tuple[str, Session]":
        with self._lock:
            if session_id and session_id in self._sessions:
                self._sessions.move_to_end(session_id)
                return session_id, self._sessions[session_id]
            new_id = secrets.token_urlsafe(16)
            self._sessions[new_id] = Session()
            while len(self._sessions) > self.max_sessions:
                self._sessions.popitem(last=False)
            return new_id, self._sessions[new_id]

    def reset(self, session_id: Optional[str]) -> None:
        with self._lock:
            if session_id in self._sessions:
                self._sessions[session_id] = Session()

    def __len__(self) -> int:
        return len(self._sessions)


def answer_turn(agent: MunicipalAgent, session: Session, question: str) -> Dict[str, Any]:
    """
    Answer one turn and update the session's context. Returns {"kind": ...}
    with kind "answer" (and the agent's result) or "clarification" (and a
    message), in which case no LLM call or ArcGIS request was made.
    """
    if is_count_follow_up(question):
        context = session.context
        if context is None:
            return {"kind": "clarification", "message": NO_CONTEXT_MESSAGE, "follow_up": True}
        if context.broadened:
            return {"kind": "clarification", "message": BROADENED_MESSAGE, "follow_up": True}
        result = agent.count_follow_up(question, context)
        return {"kind": "answer", "result": result, "follow_up": True}

    result = agent.run(question)
    # A new question replaces the context, so a later follow-up never counts an
    # older answer; a question that ends without an answer leaves none.
    session.context = QueryContext.from_result(result)
    return {"kind": "answer", "result": result, "follow_up": False}
