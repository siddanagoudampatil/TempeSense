"""
Multi-turn conversations over the agent: one turn at a time, with bounded,
isolated in-memory sessions.

Each message is first interpreted (intents.py): a predefined reply, a
clarifying question, a standalone data question, or a follow-up to the
previous answer. Only data questions and follow-ups reach ArcGIS, always
through the agent's validated request builders and the registered tools'
endpoints.

A follow-up reuses the previous answer's validated source, filter, resolved
dates and mode (its QueryContext) and changes one thing: a count, the dates,
an offense category, or one model-proposed narrowing condition that is
validated before dispatch. Replies, clarifications and refused follow-ups
keep the last valid context; a new data question replaces it.
"""

from __future__ import annotations

import secrets
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from intents import (
    AMBIGUOUS,
    CONVERSATION,
    COUNT,
    DATA,
    MODEL_EDIT,
    OUT_OF_SCOPE,
    FollowUp,
    Interpretation,
    describe,
    interpret,
)
from run_municipal_agent import FollowUpEdit, FollowUpRejected, MunicipalAgent, QueryContext

NO_CONTEXT_MESSAGE = (
    "Which records should I count? There is no earlier answer in this conversation to count. "
    "Ask a full question first, such as \"Show closures on University Drive this weekend\", "
    "or ask the count directly, such as \"How many closures are on University Drive this weekend?\""
)
NO_CONTEXT_EDIT_MESSAGE = (
    "Which records should I change? There is no earlier answer in this conversation to apply that to. "
    "Ask a full question, such as \"Any offenses near ASU yesterday?\""
)
BROADENED_MESSAGE = (
    "The last answer showed broader results, because the original query found no records. "
    "Should I count the original query or the broader one? Please ask the count as a full question "
    "that names what to count, so the filter is clear."
)
BROADENED_EDIT_MESSAGE = (
    "The last answer showed broader results, because the original query found no records, so it is "
    "unclear which query to change. Please ask a full question that names what you want."
)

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
    with kind "answer" (and the agent's result), "reply" (a predefined reply)
    or "clarification" (a question back); replies and clarifications make no
    ArcGIS request. "intent" says how the message was read and
    "interpretation_llm_calls" whether that took a model call.
    """
    interpretation = interpret(agent, question, session.context)
    turn = _answer(agent, session, interpretation)
    return {**turn, **describe(interpretation), "interpretation_llm_calls": interpretation.llm_calls}


def _answer(agent: MunicipalAgent, session: Session, interpretation: Interpretation) -> Dict[str, Any]:
    if interpretation.intent in (CONVERSATION, OUT_OF_SCOPE):
        return {"kind": "reply", "message": interpretation.message, "follow_up": False}
    if interpretation.intent == AMBIGUOUS:
        return {"kind": "clarification", "message": interpretation.message, "follow_up": False}
    if interpretation.intent == DATA:
        result = agent.run(interpretation.question, explicit_tool_name=interpretation.dataset)
        # A new question replaces the context, so a follow-up never edits an older
        # answer; a question that ends without an answer leaves none.
        session.context = QueryContext.from_result(result)
        return {"kind": "answer", "result": result, "follow_up": False}
    return _answer_follow_up(agent, session, interpretation.question, interpretation.follow_up)


def _answer_follow_up(agent: MunicipalAgent, session: Session, question: str, follow_up: FollowUp) -> Dict[str, Any]:
    context = session.context
    if context is None:
        return _clarify(NO_CONTEXT_MESSAGE if follow_up.kind == COUNT else NO_CONTEXT_EDIT_MESSAGE)
    if context.broadened:
        return _clarify(BROADENED_MESSAGE if follow_up.kind == COUNT else BROADENED_EDIT_MESSAGE)
    if follow_up.kind == COUNT:
        # A count asks about the current answer without changing it, so the context stays.
        result = agent.count_follow_up(question, context)
        return {"kind": "answer", "result": result, "follow_up": True, "edit": ["counted the previous query"]}
    if follow_up.date_error:
        return _clarify(f"I could not apply that date: {follow_up.date_error}. The previous answer is unchanged.")

    try:
        edit = _edit_for(agent, context, follow_up)
        result = agent.run_follow_up(question, context, edit)
    except FollowUpRejected as rejection:
        return _clarify(
            f"{rejection} The previous answer is unchanged; ask a full question to start over.",
            llm_calls=rejection.llm_calls,
        )
    # A run that failed upstream leaves the last valid context in place.
    session.context = QueryContext.from_result(result) or context
    return {"kind": "answer", "result": result, "follow_up": True, "edit": _describe(context, follow_up)}


def _edit_for(agent: MunicipalAgent, context: QueryContext, follow_up: FollowUp) -> FollowUpEdit:
    narrow_where = None
    if follow_up.categories:
        tool = agent.registry.get(context.tool_name)
        applicable = tool.category_filters if tool is not None else ()
        if any(category not in applicable for category in follow_up.categories):
            labels = ", ".join(category.label for category in follow_up.categories)
            raise FollowUpRejected(
                f"Categories such as {labels} apply to General Offenses, but the previous answer is from "
                f"{tool.display_name if tool is not None else context.tool_name}."
            )
        conditions = [category.condition for category in follow_up.categories]
        narrow_where = conditions[0] if len(conditions) == 1 else f"({' OR '.join(conditions)})"
    return FollowUpEdit(
        date_window=follow_up.date_window,
        narrow_where=narrow_where,
        model_narrowing=follow_up.kind == MODEL_EDIT,
        count=follow_up.count,
    )


def _describe(context: QueryContext, follow_up: FollowUp) -> List[str]:
    """The changes a follow-up made, in words for the page."""
    changes = []
    if follow_up.date_window is not None:
        before = context.date_window.describe() if context.date_window is not None else "all dates"
        changes.append(f"dates: {before} -> {follow_up.date_window.describe()}")
    if follow_up.categories:
        changes.append(f"only {' or '.join(category.label for category in follow_up.categories)}")
    if follow_up.kind == MODEL_EDIT:
        changes.append("narrowed by a model-proposed condition, validated before dispatch")
    if follow_up.count:
        changes.append("counted instead of listed")
    return changes


def _clarify(message: str, llm_calls: int = 0) -> Dict[str, Any]:
    # A clarification never sends an ArcGIS request; llm_calls is a refused model edit's call.
    return {"kind": "clarification", "message": message, "follow_up": True, "llm_calls": llm_calls}
