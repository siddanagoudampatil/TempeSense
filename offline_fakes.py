"""
Offline test doubles for TempeSense: a scripted LLM and a fake ArcGIS transport.

Both play back a fixed script and record every call, so tests and the offline
demo can check exactly what the agent asked for and what it would have sent.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Sequence, Tuple, Union

from run_municipal_agent import ArcGISQueryRequest, TransportResponse

LLMReply = Union[Dict[str, Any], str, Exception]
TransportReply = Union[TransportResponse, Exception]


class ScriptExhausted(AssertionError):
    """The agent made more calls than the test scripted."""


class ScriptedLLM:
    """
    Replays replies in order. A dict is sent as JSON, a str is sent verbatim, and
    an Exception is raised as-is (script LLMUnavailableError for a failed call).
    """

    name = "scripted LLM (offline)"

    def __init__(self, replies: Sequence[LLMReply]) -> None:
        self._replies = list(replies)
        self.calls: List[List[Dict[str, str]]] = []
        self.timeouts: List[float] = []

    @property
    def unused_replies(self) -> int:
        return max(0, len(self._replies) - len(self.calls))

    def complete(self, messages: List[Dict[str, str]], timeout: float) -> str:
        self.calls.append(messages)
        self.timeouts.append(timeout)
        if len(self.calls) > len(self._replies):
            raise ScriptExhausted(f"unscripted LLM call #{len(self.calls)}")
        reply = self._replies[len(self.calls) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)


class FakeArcGISTransport:
    """Replays transport replies in order and records each request with its timeout."""

    def __init__(self, replies: Sequence[TransportReply]) -> None:
        self._replies = list(replies)
        self.sent: List[Tuple[ArcGISQueryRequest, float]] = []

    @property
    def requests(self) -> List[ArcGISQueryRequest]:
        return [request for request, _ in self.sent]

    def send(self, request: ArcGISQueryRequest, timeout: float) -> TransportResponse:
        self.sent.append((request, timeout))
        if len(self.sent) > len(self._replies):
            raise ScriptExhausted(f"unscripted ArcGIS request #{len(self.sent)}")
        reply = self._replies[len(self.sent) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply


def features_response(*attribute_rows: Dict[str, Any]) -> TransportResponse:
    """A 200 response carrying one feature per attribute row."""
    return TransportResponse(
        status_code=200,
        payload={"features": [{"attributes": dict(row)} for row in attribute_rows]},
    )


def arcgis_error_response(code: int, message: str, status_code: int = 200) -> TransportResponse:
    """An ArcGIS error body, which the service usually sends with HTTP 200."""
    return TransportResponse(
        status_code=status_code,
        payload={"error": {"code": code, "message": message, "details": []}},
    )


def http_error_response(status_code: int) -> TransportResponse:
    """A bare HTTP failure without a JSON body."""
    return TransportResponse(status_code=status_code, payload=None)
