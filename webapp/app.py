"""
FastAPI app for the local chat UI.

POST /api/chat answers one turn for a session, POST /api/reset clears a
session's context, and GET /api/info describes the mode and examples. The
model key stays in the server's environment and is never sent to the page.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from fastapi import FastAPI
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from conversation import SessionStore, answer_turn
from dates_and_coverage import PHOENIX, CalendarDateFilter
from intents import OUT_OF_SCOPE, demo_scope_message, interpret_by_rules, without_pleasantries
from run_municipal_agent import MunicipalAgent
from webapp.demo import DemoCatalog

STATIC_DIR = Path(__file__).resolve().parent / "static"


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    session_id: Optional[str] = Field(default=None, max_length=64)


class ResetRequest(BaseModel):
    session_id: Optional[str] = Field(default=None, max_length=64)


def create_app(
    agent: MunicipalAgent,
    demo: Optional[DemoCatalog] = None,
    store: Optional[SessionStore] = None,
) -> FastAPI:
    """Build the app around one agent. With a demo catalog, only its questions reach the agent."""
    app = FastAPI(title="TempeSense", docs_url=None, redoc_url=None)
    sessions = store if store is not None else SessionStore()
    tools = {tool.name: tool for tool in agent.registry.list_tools()}

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/info")
    def info() -> Dict[str, Any]:
        return {
            "mode": "demo" if demo is not None else "live",
            "model": agent.llm.name,
            "sources": [{"tool": t.name, "name": t.display_name} for t in tools.values()],
            "examples": [e["question"] for e in demo.examples] if demo is not None else [],
            "demo_date": "2026-12-16" if demo is not None else None,
        }

    # Plain def: FastAPI runs it in a worker thread, so a slow model call does not
    # block the event loop.
    @app.post("/api/chat")
    def chat(request: ChatRequest) -> Dict[str, Any]:
        session_id, session = sessions.get_or_create(request.session_id)
        question = request.question.strip()
        if demo is not None:
            gated = _demo_gate(demo, agent, question, session.context)
            if gated is not None:
                return {"session_id": session_id, "follow_up": False, "interpreted_by": "rules",
                        "interpretation_llm_calls": 0, **gated}
        turn = answer_turn(agent, session, question)
        response: Dict[str, Any] = {
            "session_id": session_id,
            "kind": turn["kind"],
            "follow_up": turn["follow_up"],
            "intent": turn["intent"],
            "interpreted_by": turn["interpreted_by"],
            "interpretation_llm_calls": turn["interpretation_llm_calls"],
        }
        if turn["kind"] in ("clarification", "reply"):
            response["message"] = turn["message"]
            # Replies and clarifications send nothing to ArcGIS; a refused model edit still cost a call.
            response["llm_calls"] = turn.get("llm_calls", 0) + turn["interpretation_llm_calls"]
            response["arcgis_requests"] = 0
        else:
            response.update(present(turn["result"], tools))
            response["follow_up_edit"] = turn.get("edit", [])
            # The interpretation's model call, if any, counts toward the turn's total.
            response["llm_calls"] += turn["interpretation_llm_calls"]
        return response

    @app.post("/api/reset")
    def reset(request: ResetRequest) -> Dict[str, Any]:
        sessions.reset(request.session_id)
        return {"session_id": request.session_id, "reset": True}

    return app


def _demo_gate(demo: DemoCatalog, agent: MunicipalAgent, question: str, context: Any) -> Optional[Dict[str, Any]]:
    """
    The demo's own reply for a message it cannot answer without a model, or None
    to answer normally. Labeled questions (after any leading greeting), replies,
    refusals and rule-based follow-ups need no model. A Tempe question without a
    synthetic example gets the list of examples; wording only a model could
    interpret gets the scope and what the demo can do. Neither sends anything.
    """
    by_rules = interpret_by_rules(agent, question, context)
    if demo.label(without_pleasantries(question)) is not None:
        return None
    if by_rules is None:
        return {"kind": "reply", "intent": OUT_OF_SCOPE, "message": demo_scope_message(agent)}
    if by_rules.needs_model:
        examples = "; ".join(f"\"{e['question']}\"" for e in demo.examples)
        return {
            "kind": "clarification",
            "intent": by_rules.intent,
            "message": f"Demo mode answers only its example questions, since no model is connected. Try: {examples}",
        }
    return None


def present(result: Mapping[str, Any], tools: Mapping[str, Any]) -> Dict[str, Any]:
    """The parts of an agent result the page shows: answer, source, dates, IDs and caveats."""
    tool = tools.get(result["tool"]) if result.get("tool") else None
    id_field = tool.record_id_field if tool is not None else None
    record_ids = [r[id_field] for r in result["records"] if id_field and r.get(id_field)]
    return {
        "outcome": result["outcome"],
        "mode": result["mode"],
        "answer": result["answer"],
        "detail": result["detail"],
        "count": result["count"],
        "record_count": result["record_count"],
        "records": result["records"],
        "rows": [_display_row(record, tool) for record in result["records"]],
        "source": {"tool": tool.name, "name": tool.display_name, "layer": tool.endpoint} if tool else None,
        "filter": result.get("filter"),
        "dates": _dates(result, tool),
        "id_field": id_field,
        "record_ids": record_ids,
        "caveats": _caveats(result),
        "llm_calls": result["llm_calls"],
        "arcgis_requests": result["arcgis_requests"],
    }


_DATE_FIELD = re.compile(r"(?:Date|Datetime|Dtm)$")


def _display_row(record: Mapping[str, Any], tool: Any) -> Dict[str, Any]:
    """A record with its epoch-millisecond dates written out for people to read."""
    # Building Permits store calendar days as midnight UTC; the other layers store
    # instants, shown in Phoenix time (MST, UTC-7 all year).
    calendar_days = tool is not None and isinstance(tool.date_filter, CalendarDateFilter)
    row = {}
    for field, value in record.items():
        if _DATE_FIELD.search(field) and isinstance(value, (int, float)) and not isinstance(value, bool):
            moment = datetime.fromtimestamp(value / 1000, tz=timezone.utc)
            value = moment.date().isoformat() if calendar_days else f"{moment.astimezone(PHOENIX):%Y-%m-%d %H:%M} MST"
        row[field] = value
    return row


def _dates(result: Mapping[str, Any], tool: Any) -> Optional[Dict[str, Any]]:
    window = result.get("date_window")
    if not window:
        return None
    days = window["first_day"] if window["first_day"] == window["last_day"] else f"{window['first_day']} to {window['last_day']}"
    return {
        "phrase": window["phrase"],
        "days": days,
        "matched_by": tool.date_filter.label if tool is not None and tool.date_filter is not None else None,
    }


def _caveats(result: Mapping[str, Any]) -> List[str]:
    caveats = []
    if result.get("broadened_from"):
        # The run's detail lists each changed argument; this names the filter the records match.
        caveats.append(
            "The original query returned no records. These are broader results from a relaxed query "
            f"(filter: {result.get('filter')}), not answers to the original question."
        )
    coverage = result.get("coverage")
    if coverage and coverage["status"] != "confirmed":
        caveats.append(f"Coverage {coverage['status']}: {coverage['summary']}")
    return caveats
