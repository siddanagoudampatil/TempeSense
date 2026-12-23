#!/usr/bin/env python3
"""
TempeSense: Autonomous Civic Intelligence & ArcGIS Query Agent for the City of Tempe
Course: ASU CSE 598 - Agentic AI (Capstone Proposal Baseline)

This script implements an autonomous ReAct (Reasoning + Acting) tool-calling agent
capable of interpreting civic inquiries, evaluating multiple candidate query
possibilities across municipal schemas, enforcing zero-hallucination guardrails,
routing intent across a scalable Tool Registry, and presenting verified records
retrieved from City of Tempe ArcGIS REST APIs.
"""

from __future__ import annotations

import abc
import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import (
    Any, Callable, Dict, FrozenSet, List, Mapping, NamedTuple, Optional, Protocol, Set, Tuple, Type, Union,
)

from dotenv import load_dotenv
from dates_and_coverage import (
    PHOENIX,
    CalendarDateFilter,
    CoverageAssessment,
    CoverageStatus,
    DateWindow,
    InstantDateFilter,
    SourceCoverage,
    SpanDateFilter,
    UnsupportedDateError,
    assess_coverage,
    parse_date_window,
    read_source_coverage,
)
from pydantic import BaseModel, Field, ValidationError, field_validator
import requests

# Load environment variables from .env
load_dotenv()


# ==============================================================================
# Query Contract
# ==============================================================================
# Precise coordinates are never requested, filtered on, or sorted by, even though
# the General Offenses layer publishes them. No tool allowlist may contain them.
RESTRICTED_LOCATION_FIELDS: FrozenSet[str] = frozenset(
    {"Latitude", "Longitude", "XCoordinate", "YCoordinate"}
)

MAX_RESULT_RECORD_COUNT = 50
MAX_WHERE_CLAUSE_LENGTH = 2000
MAX_STRING_LITERAL_LENGTH = 256
MAX_WHERE_NESTING_DEPTH = 10
MAX_SORT_FIELDS = 3

WHERE_KEYWORDS: FrozenSet[str] = frozenset(
    {"AND", "OR", "NOT", "LIKE", "IN", "IS", "NULL", "BETWEEN", "TIMESTAMP"}
)

# ArcGIS reads TIMESTAMP literals in the layer's date time reference (UTC for Tempe).
_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"

# "!=" is accepted but sent to ArcGIS as "<>".
COMPARISON_OPERATORS: FrozenSet[str] = frozenset({"=", "<>", "!=", "<", "<=", ">", ">="})

_WHERE_TOKEN_PATTERN = re.compile(
    r"""
      (?P<space>\s+)
    | (?P<string>'(?:[^']|'')*')
    | (?P<number>-?\d+(?:\.\d+)?)
    | (?P<name>[A-Za-z_][A-Za-z0-9_]*)
    | (?P<operator><=|>=|<>|!=|=|<|>)
    | (?P<punctuation>[(),])
    """,
    re.VERBOSE,
)

_SORT_ITEM_PATTERN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\s+(ASC|DESC))?$", re.IGNORECASE)


class QueryContractError(ValueError):
    """A query request that violates the ArcGIS query contract; it is never dispatched."""

    def __init__(self, problems: List[str]) -> None:
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


class _WhereToken(NamedTuple):
    kind: str  # "string", "number", "name", "keyword", "operator" or "punctuation"
    text: str
    position: int


def _tokenize_where(where_clause: str) -> List[_WhereToken]:
    tokens: List[_WhereToken] = []
    position = 0
    while position < len(where_clause):
        match = _WHERE_TOKEN_PATTERN.match(where_clause, position)
        if match is None:
            character = where_clause[position]
            if character == "'":
                raise QueryContractError([f"unterminated string literal at position {position}"])
            raise QueryContractError(
                [f"unsupported character {character!r} at position {position} in where clause"]
            )
        kind = match.lastgroup
        text = match.group()
        if kind == "name" and text.upper() in WHERE_KEYWORDS:
            tokens.append(_WhereToken("keyword", text.upper(), position))
        elif kind != "space":
            tokens.append(_WhereToken(kind, text, position))
        position = match.end()
    return tokens


def _describe_field_problem(field_name: str) -> str:
    if field_name.upper() in {f.upper() for f in RESTRICTED_LOCATION_FIELDS}:
        return f"field '{field_name}' is a restricted location field and may not be used"
    return f"field '{field_name}' is not an allowed field for this dataset"


class _WhereParser:
    """
    Recursive-descent checker for the supported WHERE grammar:

        expression  := conjunction ("OR" conjunction)*
        conjunction := negation ("AND" negation)*
        negation    := "NOT" negation | "(" expression ")" | predicate
        predicate   := "1" "=" "1"
                     | FIELD comparison-operator literal
                     | FIELD ["NOT"] "LIKE" string
                     | FIELD ["NOT"] "IN" "(" literal ("," literal)* ")"
                     | FIELD ["NOT"] "BETWEEN" literal "AND" literal
                     | FIELD "IS" ["NOT"] "NULL"
        literal     := string | number | "TIMESTAMP" 'YYYY-MM-DD HH:MM:SS'

    Strings are single-quoted with '' as the escaped quote. Anything else
    (functions, subqueries, comments, semicolons, double quotes, arithmetic,
    field-to-field comparisons) is rejected. Unknown fields are collected so the
    caller can report all of them at once.
    """

    def __init__(self, tokens: List[_WhereToken], fields_by_upper: Mapping[str, str]) -> None:
        self._tokens = tokens
        self._fields_by_upper = fields_by_upper
        self._index = 0
        self.field_problems: List[str] = []
        self.referenced_fields: Set[str] = set()  # Canonical names of known fields used.

    def parse(self) -> None:
        self._expression(depth=0)
        if self._peek() is not None:
            self._fail(f"unexpected {self._peek().text!r}")

    def _peek(self) -> Optional[_WhereToken]:
        return self._tokens[self._index] if self._index < len(self._tokens) else None

    def _advance(self, expected: str) -> _WhereToken:
        token = self._peek()
        if token is None:
            raise QueryContractError([f"where clause ended early; expected {expected}"])
        self._index += 1
        return token

    def _accept(self, kind: str, text: str) -> bool:
        token = self._peek()
        if token is not None and token.kind == kind and token.text == text:
            self._index += 1
            return True
        return False

    def _expect(self, kind: str, text: str) -> None:
        token = self._advance(repr(text))
        if token.kind != kind or token.text != text:
            self._fail(f"expected {text!r} but found {token.text!r}", token)

    def _fail(self, message: str, token: Optional[_WhereToken] = None) -> None:
        token = token or self._peek()
        location = f" at position {token.position}" if token is not None else ""
        raise QueryContractError([f"unsupported where clause syntax: {message}{location}"])

    def _expression(self, depth: int) -> None:
        self._conjunction(depth)
        while self._accept("keyword", "OR"):
            self._conjunction(depth)

    def _conjunction(self, depth: int) -> None:
        self._negation(depth)
        while self._accept("keyword", "AND"):
            self._negation(depth)

    def _negation(self, depth: int) -> None:
        if depth > MAX_WHERE_NESTING_DEPTH:
            self._fail(f"nesting deeper than {MAX_WHERE_NESTING_DEPTH} levels")
        if self._accept("keyword", "NOT"):
            self._negation(depth + 1)
        elif self._accept("punctuation", "("):
            self._expression(depth + 1)
            self._expect("punctuation", ")")
        else:
            self._predicate()

    def _predicate(self) -> None:
        subject = self._advance("a field name")
        if subject.kind == "number":
            self._tautology(subject)
            return
        if subject.kind != "name":
            self._fail(f"expected a field name but found {subject.text!r}", subject)
        if subject.text.upper() in self._fields_by_upper:
            self.referenced_fields.add(self._fields_by_upper[subject.text.upper()])
        else:
            problem = _describe_field_problem(subject.text)
            if problem not in self.field_problems:
                self.field_problems.append(problem)

        negated = self._accept("keyword", "NOT")
        if self._accept("keyword", "LIKE"):
            self._string_literal()
        elif self._accept("keyword", "IN"):
            self._expect("punctuation", "(")
            self._literal()
            while self._accept("punctuation", ","):
                self._literal()
            self._expect("punctuation", ")")
        elif self._accept("keyword", "BETWEEN"):
            self._literal()
            self._expect("keyword", "AND")
            self._literal()
        elif not negated and self._accept("keyword", "IS"):
            self._accept("keyword", "NOT")
            self._expect("keyword", "NULL")
        elif not negated and self._peek() is not None and self._peek().kind == "operator":
            self._advance("an operator")
            self._literal()
        else:
            following = self._peek()
            found = repr(following.text) if following else "end of clause"
            self._fail(f"expected an operator after field '{subject.text}' but found {found}")

    def _tautology(self, first: _WhereToken) -> None:
        # "1=1" is the only literal-to-literal comparison the prompts ask for.
        self._expect("operator", "=")
        second = self._advance("'1'")
        if first.text != "1" or second.text != "1":
            self._fail("the only supported literal comparison is 1=1", first)

    def _literal(self) -> None:
        token = self._advance("a literal")
        if token.kind == "keyword" and token.text == "TIMESTAMP":
            self._timestamp_value()
        elif token.kind == "string":
            self._check_string_length(token)
        elif token.kind != "number":
            self._fail(f"expected a quoted string or number but found {token.text!r}", token)

    def _timestamp_value(self) -> None:
        token = self._advance("a quoted timestamp")
        try:
            if token.kind != "string":
                raise ValueError
            datetime.strptime(token.text[1:-1], _TIMESTAMP_FORMAT)
        except ValueError:
            self._fail(f"TIMESTAMP requires 'YYYY-MM-DD HH:MM:SS' but found {token.text!r}", token)

    def _string_literal(self) -> None:
        token = self._advance("a quoted string")
        if token.kind != "string":
            self._fail(f"LIKE requires a quoted string pattern but found {token.text!r}", token)
        self._check_string_length(token)

    def _check_string_length(self, token: _WhereToken) -> None:
        if len(token.text) - 2 > MAX_STRING_LITERAL_LENGTH:
            self._fail(f"string literal longer than {MAX_STRING_LITERAL_LENGTH} characters", token)


def _render_where(tokens: List[_WhereToken], fields_by_upper: Mapping[str, str]) -> str:
    """Rebuild the clause from validated tokens so the server receives exactly what was checked."""
    parts: List[str] = []
    for token in tokens:
        if token.kind == "name":
            text = fields_by_upper[token.text.upper()]
        elif token.kind == "operator" and token.text == "!=":
            text = "<>"
        else:
            text = token.text
        if parts and parts[-1] != "(" and text not in (")", ","):
            parts.append(" ")
        parts.append(text)
    return "".join(parts)


def normalize_where_clause(where_clause: Any, allowed_fields: Set[str]) -> str:
    """Validate a WHERE clause against the supported grammar and return its canonical form."""
    return _parse_where(where_clause, allowed_fields)[0]


def _parse_where(where_clause: Any, allowed_fields: Set[str]) -> Tuple[str, Set[str]]:
    """Return the canonical clause and the allowed fields it references."""
    if not isinstance(where_clause, str) or not where_clause.strip():
        raise QueryContractError(["where clause is empty; use 1=1 to match all records"])
    if len(where_clause) > MAX_WHERE_CLAUSE_LENGTH:
        raise QueryContractError([f"where clause is longer than {MAX_WHERE_CLAUSE_LENGTH} characters"])

    fields_by_upper = {field.upper(): field for field in allowed_fields}
    tokens = _tokenize_where(where_clause)
    parser = _WhereParser(tokens, fields_by_upper)
    try:
        parser.parse()
    except QueryContractError as syntax_error:
        raise QueryContractError(parser.field_problems + syntax_error.problems) from None
    if parser.field_problems:
        raise QueryContractError(parser.field_problems)
    return _render_where(tokens, fields_by_upper), parser.referenced_fields


def normalize_out_fields(out_fields: Any, allowed_fields: Set[str]) -> Tuple[str, ...]:
    """
    Resolve a projection against the allowlist. Accepts a comma-separated string
    or a JSON array of field names; both go through the same checks, and "*"
    on its own means every allowed field. Duplicates are dropped.
    """
    requested = _requested_field_names(out_fields)
    if requested == ["*"]:
        return tuple(sorted(allowed_fields))

    fields_by_upper = {field.upper(): field for field in allowed_fields}
    resolved: List[str] = []
    problems: List[str] = []
    for name in requested:
        if name == "*":
            problems.append("out_fields wildcard '*' must be used on its own")
        elif not name:
            problems.append("out_fields contains an empty field name")
        elif name.upper() not in fields_by_upper:
            problems.append(_describe_field_problem(name))
        elif fields_by_upper[name.upper()] not in resolved:
            resolved.append(fields_by_upper[name.upper()])
    if problems:
        raise QueryContractError(problems)
    return tuple(resolved)


def normalize_order_by(order_by_fields: Any, sortable_fields: Set[str]) -> Tuple[str, ...]:
    """Validate every "Field [ASC|DESC]" item of a sort specification."""
    if not isinstance(order_by_fields, str) or not order_by_fields.strip():
        raise QueryContractError(["order_by_fields is empty"])
    items = [item.strip() for item in order_by_fields.split(",")]
    if len(items) > MAX_SORT_FIELDS:
        raise QueryContractError([f"order_by_fields lists more than {MAX_SORT_FIELDS} sort fields"])

    fields_by_upper = {field.upper(): field for field in sortable_fields}
    normalized: List[str] = []
    problems: List[str] = []
    for item in items:
        match = _SORT_ITEM_PATTERN.match(item)
        if match is None:
            problems.append(f"sort item {item!r} must be a field name optionally followed by ASC or DESC")
            continue
        field_name, direction = match.group(1), (match.group(2) or "ASC").upper()
        if field_name.upper() not in fields_by_upper:
            problems.append(
                f"field '{field_name}' is not sortable; use one of {sorted(sortable_fields)}"
            )
            continue
        normalized.append(f"{fields_by_upper[field_name.upper()]} {direction}")
    if problems:
        raise QueryContractError(problems)
    return tuple(normalized)


@dataclass(frozen=True)
class ArcGISQueryRequest:
    """A validated ArcGIS query. Build it only through build_query_request."""

    endpoint: str
    where: str  # The full filter sent, including any date predicate.
    out_fields: Tuple[str, ...]
    order_by_fields: Tuple[str, ...]
    result_record_count: int
    filter_where: str  # The LLM's filter alone, without the date predicate.
    date_window: Optional[DateWindow] = None

    @property
    def params(self) -> Dict[str, str]:
        return {
            "where": self.where,
            "outFields": ",".join(self.out_fields),
            "resultRecordCount": str(self.result_record_count),
            "orderByFields": ",".join(self.order_by_fields),
            "returnGeometry": "false",
            "f": "pjson",
        }

    def as_arguments(self) -> Dict[str, Any]:
        """The request in the tool-argument shape used by run() results."""
        return {
            "where": self.where,
            "out_fields": ",".join(self.out_fields),
            "result_record_count": self.result_record_count,
            "order_by_fields": ", ".join(self.order_by_fields),
        }


def _requested_field_names(out_fields: Any) -> List[str]:
    if isinstance(out_fields, str):
        if not out_fields.strip():
            raise QueryContractError(["out_fields is empty"])
        return [name.strip() for name in out_fields.split(",")]
    if isinstance(out_fields, (list, tuple)):
        if not out_fields:
            raise QueryContractError(["out_fields is empty"])
        if not all(isinstance(name, str) for name in out_fields):
            raise QueryContractError(["out_fields array entries must all be field-name strings"])
        # Each array entry is one field name, so "A,B" inside an entry is not split.
        return [name.strip() for name in out_fields]
    raise QueryContractError(["out_fields must be a comma-separated string or a JSON array of field names"])


def _with_record_id(out_fields: Tuple[str, ...], tool: "BaseMunicipalTool") -> Tuple[str, ...]:
    """Every listing projects the layer's record ID, so each listed record can be cited."""
    id_field = tool.record_id_field
    if id_field is None or id_field in out_fields:
        return out_fields
    return (id_field, *out_fields)


def _check_tool_allowlists(tool: "BaseMunicipalTool") -> None:
    exposed = set(tool.output_fields) | set(tool.sortable_fields)
    leaked = exposed & RESTRICTED_LOCATION_FIELDS
    if leaked:
        # A configuration bug in the tool, not something the LLM can correct.
        raise RuntimeError(f"{tool.name} allowlists include restricted fields {sorted(leaked)}")


def build_query_request(
    tool: "BaseMunicipalTool", args: BaseModel, date_window: Optional[DateWindow] = None
) -> ArcGISQueryRequest:
    """
    The single construction and validation boundary for ArcGIS queries.

    Checks the filter, every output field and every sort field, and the record
    count, then returns the canonical request. With a date window, the tool's
    date predicate is ANDed onto the filter and the combined clause is validated
    again; the LLM's own filter may not touch the tool's date fields, so the
    requested dates cannot be widened, narrowed, or dropped by any attempt.
    Raises QueryContractError listing every problem found so one correction
    prompt can address all of them.
    """
    _check_tool_allowlists(tool)
    problems: List[str] = []
    out_fields = order_by = None
    where, filter_where = _validated_filter(tool, args, date_window, problems)
    try:
        out_fields = _with_record_id(
            normalize_out_fields(getattr(args, "out_fields", None), tool.output_fields), tool
        )
    except QueryContractError as error:
        problems.extend(error.problems)
    try:
        order_by = normalize_order_by(getattr(args, "order_by_fields", None), tool.sortable_fields)
    except QueryContractError as error:
        problems.extend(error.problems)

    record_count = getattr(args, "result_record_count", None)
    # Re-checked here because model_construct() and direct attribute assignment bypass pydantic.
    if (
        not isinstance(record_count, int)
        or isinstance(record_count, bool)
        or not 1 <= record_count <= MAX_RESULT_RECORD_COUNT
    ):
        problems.append(f"result_record_count must be an integer from 1 to {MAX_RESULT_RECORD_COUNT}")

    if problems:
        # The same field can be misused in several parts; report each problem once.
        raise QueryContractError(list(dict.fromkeys(problems)))
    return ArcGISQueryRequest(
        endpoint=tool.endpoint,
        where=where,
        out_fields=out_fields,
        order_by_fields=order_by,
        result_record_count=record_count,
        filter_where=filter_where,
        date_window=date_window,
    )


@dataclass(frozen=True)
class ArcGISCountRequest:
    """
    A validated server-side count. Build it only through build_count_request.

    It sends the same filter and date predicate a listing would, and none of the
    listing-only parameters (fields, sort, record limit), so ArcGIS counts every
    matching record rather than the rows a listing would show.
    """

    endpoint: str
    where: str
    filter_where: str
    date_window: Optional[DateWindow] = None

    @property
    def params(self) -> Dict[str, str]:
        return {"where": self.where, "returnCountOnly": "true", "f": "pjson"}

    def as_arguments(self) -> Dict[str, Any]:
        return {"where": self.where, "return_count_only": True}


def build_count_request(
    tool: "BaseMunicipalTool", args: BaseModel, date_window: Optional[DateWindow] = None
) -> ArcGISCountRequest:
    """
    The count counterpart of build_query_request, with the same filter and date
    validation. Listing-only arguments in args are ignored rather than checked,
    because they are never sent.
    """
    _check_tool_allowlists(tool)
    problems: List[str] = []
    where, filter_where = _validated_filter(tool, args, date_window, problems)
    if problems:
        raise QueryContractError(list(dict.fromkeys(problems)))
    return ArcGISCountRequest(
        endpoint=tool.endpoint, where=where, filter_where=filter_where, date_window=date_window
    )


def _validated_filter(
    tool: "BaseMunicipalTool", args: BaseModel, date_window: Optional[DateWindow], problems: List[str]
) -> Tuple[Optional[str], Optional[str]]:
    """Return (full where, LLM filter alone), or add to problems and return (None, None)."""
    try:
        filter_where, referenced = _parse_where(getattr(args, "where", None), tool.output_fields)
        where = filter_where
        if date_window is not None:
            where = _with_date_predicate(tool, filter_where, referenced, date_window)
        return where, filter_where
    except QueryContractError as error:
        problems.extend(error.problems)
        return None, None


def _with_date_predicate(
    tool: "BaseMunicipalTool", filter_where: str, referenced: Set[str], date_window: DateWindow
) -> str:
    if tool.date_filter is None:
        raise QueryContractError([f"{tool.name} has no date field, so it cannot filter by date"])
    touched = sorted(referenced & set(tool.date_filter.fields))
    if touched:
        raise QueryContractError(
            [f"dates are filtered automatically to {date_window.describe()}; remove conditions on {touched}"]
        )
    predicate = tool.date_filter.predicate(date_window)
    combined = predicate if filter_where == "1 = 1" else f"({filter_where}) AND {predicate}"
    return normalize_where_clause(combined, tool.output_fields)


@dataclass(frozen=True)
class ArcGISMetadataRequest:
    """A request for a layer's metadata JSON (its URL without /query); it takes no user input."""

    endpoint: str

    @property
    def params(self) -> Dict[str, str]:
        return {"f": "json"}


def build_metadata_request(tool: "BaseMunicipalTool") -> ArcGISMetadataRequest:
    if not tool.endpoint.endswith("/query"):
        raise RuntimeError(f"{tool.name} endpoint does not end in /query")
    return ArcGISMetadataRequest(endpoint=tool.endpoint[: -len("/query")])


# ==============================================================================
# Run Budget
# ==============================================================================
class BudgetExhausted(RuntimeError):
    """The run has used its allowance of LLM calls, ArcGIS requests, or wall-clock time."""


class RunBudget:
    """
    Shared per-run allowance for LLM calls and ArcGIS requests, plus a wall-clock deadline.

    Every outbound call must be charged before it is made; the returned timeout is
    the caller's preferred timeout capped by the time left before the deadline.
    """

    def __init__(
        self,
        max_llm_calls: int = 5,
        max_arcgis_requests: int = 4,
        deadline_seconds: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_llm_calls = max_llm_calls
        self.max_arcgis_requests = max_arcgis_requests
        self.deadline_seconds = deadline_seconds
        self.llm_calls = 0
        self.arcgis_requests = 0
        self._clock = clock
        self._deadline = clock() + deadline_seconds

    def remaining_seconds(self) -> float:
        return max(0.0, self._deadline - self._clock())

    def start_llm_call(self, preferred_timeout: float) -> float:
        timeout = self._capped_timeout(preferred_timeout)
        if self.llm_calls >= self.max_llm_calls:
            raise BudgetExhausted(f"LLM call budget of {self.max_llm_calls} exhausted")
        self.llm_calls += 1
        return timeout

    def start_arcgis_request(self, preferred_timeout: float) -> float:
        timeout = self._capped_timeout(preferred_timeout)
        if self.arcgis_requests >= self.max_arcgis_requests:
            raise BudgetExhausted(f"ArcGIS request budget of {self.max_arcgis_requests} exhausted")
        self.arcgis_requests += 1
        return timeout

    def _capped_timeout(self, preferred_timeout: float) -> float:
        remaining = self.remaining_seconds()
        if remaining <= 0:
            raise BudgetExhausted(f"run deadline of {self.deadline_seconds:g}s reached")
        return min(preferred_timeout, remaining)


# ==============================================================================
# ArcGIS Transport & Dispatch
# ==============================================================================
ARCGIS_TIMEOUT_SECONDS = 15.0


class ArcGISQueryError(RuntimeError):
    """ArcGIS rejected the query itself (HTTP 400 or an error body with code 400); repairable."""


class UpstreamError(RuntimeError):
    """ArcGIS was unreachable, failed (5xx or other non-query error), or sent a malformed reply."""


@dataclass(frozen=True)
class TransportResponse:
    status_code: int
    payload: Any  # Parsed JSON body, or None when the body was not JSON.


ArcGISRequest = Union[ArcGISQueryRequest, ArcGISCountRequest, ArcGISMetadataRequest]


class ArcGISTransport(Protocol):
    def send(self, request: ArcGISRequest, timeout: float) -> TransportResponse:
        """Perform one HTTP request; raise OSError (requests errors are OSErrors) if it fails."""
        ...


class RequestsTransport:
    """Production transport: one HTTP GET per request, no retries."""

    user_agent = "ASU-CSE598-AgenticAI/1.0 (TempeSense)"

    def send(self, request: ArcGISRequest, timeout: float) -> TransportResponse:
        response = requests.get(
            request.endpoint,
            params=request.params,
            headers={"User-Agent": self.user_agent},
            timeout=timeout,
        )
        try:
            payload = response.json()
        except ValueError:
            payload = None
        return TransportResponse(status_code=response.status_code, payload=payload)


@dataclass(frozen=True)
class ArcGISResponse:
    request: ArcGISQueryRequest
    status_code: int
    features: List[Dict[str, Any]]


@dataclass(frozen=True)
class ArcGISCountResponse:
    request: ArcGISCountRequest
    status_code: int
    count: int


class UnregisteredEndpointError(RuntimeError):
    """A request addressed to a URL outside the tool registry; a bug, never sent."""


class ArcGISClient:
    """
    Dispatches ArcGIS queries; every request passes build_query_request and the
    run budget. With allowed_urls (the agent passes its registry's), a request
    to any other URL is refused before it is sent.
    """

    def __init__(
        self, transport: ArcGISTransport, budget: RunBudget, allowed_urls: Optional[FrozenSet[str]] = None
    ) -> None:
        self._transport = transport
        self._budget = budget
        self._allowed_urls = allowed_urls

    def fetch(
        self, tool: "BaseMunicipalTool", args: BaseModel, date_window: Optional[DateWindow] = None
    ) -> ArcGISResponse:
        # Validate before charging the budget: a rejected query costs no request.
        request = build_query_request(tool, args, date_window)
        response = self._send(request)
        features = _project_features(_features_from_response(response), request.out_fields)
        _require_record_ids(features, tool.record_id_field)
        return ArcGISResponse(request=request, status_code=response.status_code, features=features)

    def count(
        self, tool: "BaseMunicipalTool", args: BaseModel, date_window: Optional[DateWindow] = None
    ) -> ArcGISCountResponse:
        request = build_count_request(tool, args, date_window)
        response = self._send(request)
        return ArcGISCountResponse(
            request=request, status_code=response.status_code, count=_count_from_response(response)
        )

    def fetch_metadata(self, tool: "BaseMunicipalTool") -> Dict[str, Any]:
        """Return the layer's metadata JSON; it counts toward the ArcGIS request budget."""
        response = self._send(build_metadata_request(tool))
        payload = response.payload
        if response.status_code != 200:
            raise UpstreamError(f"ArcGIS returned HTTP {response.status_code}")
        if not isinstance(payload, dict) or "error" in payload:
            raise UpstreamError(f"ArcGIS returned no usable layer metadata: {_error_text(payload)}")
        return payload

    def _send(self, request: "ArcGISRequest") -> TransportResponse:
        if self._allowed_urls is not None and request.endpoint not in self._allowed_urls:
            raise UnregisteredEndpointError(f"refusing to send a request to unregistered URL {request.endpoint}")
        timeout = self._budget.start_arcgis_request(ARCGIS_TIMEOUT_SECONDS)
        try:
            return self._transport.send(request, timeout)
        except OSError as exc:
            raise UpstreamError(f"ArcGIS request failed: {exc}") from exc


def _features_from_response(response: TransportResponse) -> List[Any]:
    features = _query_payload(response).get("features")
    if not isinstance(features, list) or not all(isinstance(f, dict) for f in features):
        raise UpstreamError("ArcGIS response has no valid 'features' list")
    return features


def _require_record_ids(features: List[Dict[str, Any]], id_field: Optional[str]) -> None:
    """
    A listed record the answer cannot cite is a source failure, not a result: the
    ID was requested, so its absence means the response is incomplete.
    """
    if id_field is None:
        return
    missing = sum(1 for feature in features if not str(feature["attributes"].get(id_field) or "").strip())
    if missing:
        raise UpstreamError(
            f"ArcGIS response is missing {id_field} for {missing} of {len(features)} record(s), "
            "so they cannot be cited"
        )


def _count_from_response(response: TransportResponse) -> int:
    count = _query_payload(response).get("count")
    # A missing or malformed count is a source failure; reading it as 0 would
    # report "no records" that the source never said.
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise UpstreamError(f"ArcGIS count response has no valid 'count' (got {count!r:.40})")
    return count


def _query_payload(response: TransportResponse) -> Dict[str, Any]:
    """The JSON body of a /query response, or the error a listing or count must raise."""
    payload = response.payload
    if response.status_code == 400:
        raise ArcGISQueryError(f"ArcGIS rejected the query (HTTP 400): {_error_text(payload)}")
    if response.status_code != 200:
        raise UpstreamError(f"ArcGIS returned HTTP {response.status_code}")
    if not isinstance(payload, dict):
        raise UpstreamError("ArcGIS returned a response that is not a JSON object")
    # ArcGIS often reports query errors in a 200 body; only code 400 is the query's fault.
    if "error" in payload:
        error = payload["error"] if isinstance(payload["error"], dict) else {}
        if error.get("code") == 400:
            raise ArcGISQueryError(f"ArcGIS rejected the query: {_error_text(payload)}")
        raise UpstreamError(f"ArcGIS returned an error: {_error_text(payload)}")
    return payload


def _error_text(payload: Any) -> str:
    if not isinstance(payload, dict) or not isinstance(payload.get("error"), dict):
        return "no error details"
    error = payload["error"]
    details = error.get("details") or []
    text = str(error.get("message", "unknown error"))
    if isinstance(details, list) and details:
        text += " (" + "; ".join(str(detail) for detail in details) + ")"
    return text


def _project_features(features: List[Dict[str, Any]], out_fields: Tuple[str, ...]) -> List[Dict[str, Any]]:
    """Keep only requested attributes, so a server default can never surface other fields."""
    allowed = set(out_fields)
    return [
        {"attributes": {k: v for k, v in (feature.get("attributes") or {}).items() if k in allowed}}
        for feature in features
    ]


# ==============================================================================
# Base Tool Interface
# ==============================================================================
class BaseMunicipalTool(abc.ABC):
    """
    Abstract interface defining the contract for municipal query tools.

    output_fields is the explicit allowlist for projections and filters;
    sortable_fields is the allowlist for orderByFields. Neither may contain
    RESTRICTED_LOCATION_FIELDS. valid_schema_fields documents the full layer.
    date_filter says how a requested date window maps onto the tool's own date
    fields; None means the tool cannot answer date-bounded questions.
    time_extent_confirms_coverage may be True only when the publisher states
    that the layer's time extent is the span for which it holds every record;
    only then can a run report confirmed coverage or skip the records query.
    record_id_field names the stable ID that answers cite for listed records.
    answer_caveat, when set, ends every grounded answer from the tool.
    """

    name: str
    display_name: str
    description: str
    endpoint: str
    valid_schema_fields: Set[str]
    output_fields: FrozenSet[str]
    sortable_fields: FrozenSet[str]
    date_filter: Optional[Union[InstantDateFilter, CalendarDateFilter, SpanDateFilter]] = None
    time_extent_confirms_coverage: bool = False
    record_id_field: Optional[str] = None
    # A sentence every answer from this source carries, for what its records cannot show.
    answer_caveat: Optional[str] = None
    # Record categories a follow-up such as "only thefts" can apply without a model call.
    category_filters: Tuple["CategoryFilter", ...] = ()
    # Words (regular expressions) that mark a chat message as a question for this source.
    topic_words: Tuple[str, ...] = ()
    # A question this source answers, offered in scope replies and clarifications.
    example_question: str = ""
    args_schema: Type[BaseModel]
    system_prompt: str
    zero_records_hint: str

    def validate_where_clause(self, where_clause: str) -> List[str]:
        """Return the contract problems in a WHERE clause; an empty list means it is valid."""
        try:
            normalize_where_clause(where_clause, self.output_fields)
        except QueryContractError as error:
            return error.problems
        return []

    def execute(
        self, args: BaseModel, transport: Optional[ArcGISTransport] = None
    ) -> Dict[str, Any]:
        """Run one validated query outside an agent run and return {"features": [...]}."""
        client = ArcGISClient(transport or RequestsTransport(), RunBudget(max_llm_calls=0, max_arcgis_requests=1))
        return {"features": client.fetch(self, args).features}

    @abc.abstractmethod
    def display_records(self, features: List[Dict[str, Any]]) -> None:
        """Formats and displays domain-specific retrieved records in a clean tabular view."""
        pass


# ==============================================================================
# Service 1: General Offenses (Open Data)
# ==============================================================================
TEMPE_OFFENSES_ENDPOINT = (
    "https://services.arcgis.com/lQySeXwbBg53XWDi/arcgis/rest/services/"
    "General_Offenses_(Open_Data)/FeatureServer/0/query"
)

GENERAL_OFFENSES_VALID_FIELDS: Set[str] = {
    "OBJECTID",
    "PrimaryKey",
    "OccurrenceDatetime",
    "OccurrenceYear",
    "OccurrenceMonth",
    "OccurrenceHour",
    "OccurrenceWeek",
    "OccurrenceDatePart",
    "OccurrenceWeekday",
    "ObfuscatedAddress",
    "XCoordinate",
    "YCoordinate",
    "PlaceName",
    "OffenseCustom",
    "LocationTranslation",
    "Latitude",
    "Longitude",
    "RucrComp",
    "CharacterArea",
    "ReportDistrict",
    "ReportBeat",
    "PostalCode",
    "CensusTractID",
    "ParkName",
    "NeighborhoodName",
}


# Explicit allowlist for projections and filters. Excludes RESTRICTED_LOCATION_FIELDS.
GENERAL_OFFENSES_OUTPUT_FIELDS: FrozenSet[str] = frozenset({
    "OBJECTID",
    "PrimaryKey",
    "OccurrenceDatetime",
    "OccurrenceYear",
    "OccurrenceMonth",
    "OccurrenceHour",
    "OccurrenceWeek",
    "OccurrenceDatePart",
    "OccurrenceWeekday",
    "ObfuscatedAddress",
    "PlaceName",
    "OffenseCustom",
    "LocationTranslation",
    "RucrComp",
    "CharacterArea",
    "ReportDistrict",
    "ReportBeat",
    "PostalCode",
    "CensusTractID",
    "ParkName",
    "NeighborhoodName",
})

GENERAL_OFFENSES_SORTABLE_FIELDS: FrozenSet[str] = frozenset(
    {"OBJECTID", "OccurrenceDatetime", "OccurrenceYear"}
)


class CategoryFilter(NamedTuple):
    """A record category a follow-up can name ("only thefts") and the condition that selects it."""

    label: str
    phrase: "re.Pattern[str]"
    condition: str


# The offense categories of GeneralOffensesTool.system_prompt as conditions, so a
# follow-up applies the same rules the model is given. Specific categories come
# first: "car thefts" must not be read as every theft.
OFFENSE_CATEGORY_FILTERS: Tuple[CategoryFilter, ...] = tuple(
    CategoryFilter(label, re.compile(rf"\b(?:{phrase})\b", re.IGNORECASE), condition)
    for label, phrase, condition in (
        (
            "car break-ins",
            r"car\s+break[\s-]?ins?|cars?\s+(?:that\s+were\s+)?broken\s+into"
            r"|thefts?\s+from\s+(?:cars?|vehicles?|motor\s+vehicles?)",
            "(OffenseCustom LIKE '%FROM MOTOR VEHICLE%' OR OffenseCustom LIKE '%FROM VEHICLE%')",
        ),
        (
            "stolen vehicles",
            r"stolen\s+(?:cars?|vehicles?)|(?:car|auto|vehicle|motor\s+vehicle)\s+thefts?",
            "OffenseCustom LIKE '%MOTOR VEHICLE THEFT%'",
        ),
        ("shoplifting", r"shoplift(?:ing|ers?|s)?", "OffenseCustom LIKE '%SHOPLIFT%'"),
        ("thefts", r"thefts?|stealing", "OffenseCustom LIKE '%THEFT%'"),
        ("burglaries", r"burglar(?:y|ies)", "OffenseCustom LIKE '%BURGLARY%'"),
        ("assaults", r"(?:aggravated\s+)?assaults?", "OffenseCustom LIKE '%ASSAULT%'"),
        ("drug offenses", r"drugs?|narcotics?", "OffenseCustom LIKE '%DRUG%'"),
        ("trespassing", r"trespass(?:ing|es)?", "OffenseCustom LIKE '%TRESPASS%'"),
        ("criminal damage", r"(?:criminal|property)\s+damage", "OffenseCustom LIKE '%DAMAGE%'"),
        ("disorderly conduct", r"disorderly(?:\s+conduct)?", "OffenseCustom LIKE '%DISORDERLY%'"),
    )
)


class ListingQueryArgs(BaseModel):
    """
    Structured query arguments shared by every tool. Subclasses set the default
    projection; build_query_request validates every field against the tool.
    """

    where: str = Field(
        default="1=1",
        description="SQL-like WHERE clause filter strictly matching the verified schema.",
    )
    # A string or a JSON array; element types and names are checked by normalize_out_fields.
    out_fields: Union[str, List[Any]] = Field(
        default="*",
        description="Comma-separated string or JSON array of fields to retrieve from the ArcGIS feature layer.",
    )
    result_record_count: int = Field(
        default=5,
        ge=1,
        le=MAX_RESULT_RECORD_COUNT,
        description="Number of records to return (capped to prevent context overflow).",
    )
    order_by_fields: str = Field(
        default="OBJECTID DESC",
        description="Attribute and sort direction, typically OBJECTID DESC for latest records.",
    )

    @field_validator("order_by_fields", mode="before")
    @classmethod
    def default_missing_order_by(cls, v: Any) -> Any:
        """Fill in the default sort when none is given; build_query_request validates the fields."""
        if not v or not isinstance(v, str) or not v.strip():
            return "OBJECTID DESC"
        return v.strip()


class GeneralOffensesQueryArgs(ListingQueryArgs):
    """Structured arguments for querying the City of Tempe General Offenses layer."""

    out_fields: Union[str, List[Any]] = Field(
        default="PrimaryKey,OffenseCustom,LocationTranslation,CharacterArea,PostalCode,OccurrenceYear,OccurrenceMonth,ObfuscatedAddress,PlaceName",
        description="Comma-separated string or JSON array of fields to retrieve from the ArcGIS feature layer.",
    )


class GeneralOffensesTool(BaseMunicipalTool):
    """Tool implementation for City of Tempe General Offenses (police & public safety records)."""

    name = "query_tempe_general_offenses"
    display_name = "City of Tempe General Offenses (Open Data)"
    description = (
        "Public safety records, police incident reports, criminal offenses "
        "(theft, burglary, assault, narcotics, trespass), and police calls across Tempe."
    )
    endpoint = TEMPE_OFFENSES_ENDPOINT
    valid_schema_fields = GENERAL_OFFENSES_VALID_FIELDS
    output_fields = GENERAL_OFFENSES_OUTPUT_FIELDS
    sortable_fields = GENERAL_OFFENSES_SORTABLE_FIELDS
    date_filter = InstantDateFilter("OccurrenceDatetime")
    record_id_field = "PrimaryKey"
    example_question = "Any thefts near ASU yesterday?"
    category_filters = OFFENSE_CATEGORY_FILTERS
    topic_words = (
        r"offen[cs]es?", r"crimes?", r"criminal", r"police", r"incidents?", r"reported", r"arrests?",
        r"robb(?:ery|eries|ed|ing)", r"vandal\w*", r"stolen", r"steal\w*", r"break[\s-]?ins?",
    )
    args_schema = GeneralOffensesQueryArgs
    zero_records_hint = (
        "Explore alternative candidate possibilities: "
        "(1) If you searched ObfuscatedAddress for a named complex or venue, try PlaceName LIKE '%keyword%'. "
        "(2) If an exact house number was supplied, remove the number and search the street corridor in ObfuscatedAddress (e.g. %UNIVERSITY DR%). "
        "(3) Use OR disjunctions to cover both PlaceName and ObfuscatedAddress."
    )
    system_prompt = (
        "You are an autonomous municipal query agent for the City of Tempe ArcGIS REST API.\n"
        "Your objective is to translate natural language inquiries into optimal, grounded queries "
        "by reasoning over all candidate schema fields while strictly preventing hallucinations.\n\n"
        "VALID SCHEMA FIELDS:\n"
        "- PlaceName: Commercial venues, apartment complexes, shopping centers, named buildings.\n"
        "    * E.g. 'Paseo Apartments' -> PlaceName LIKE '%Paseo%'\n"
        "    * E.g. 'Gateway Apartments' -> PlaceName LIKE '%Gateway%'\n"
        "- ObfuscatedAddress: Street names, cross streets, corridors (e.g. %MILL AVE%, %UNIVERSITY DR%, %APACHE BLVD%).\n"
        "    * CRITICAL: In Tempe Open Data, exact building numbers are PRIVACY-MASKED (e.g. '1255 E University Dr' -> '1XXX E UNIVERSITY DR').\n"
        "    * NEVER query exact house numbers like '1255' or '1255E'. Match the street corridor: ObfuscatedAddress LIKE '%UNIVERSITY DR%'.\n"
        "- CharacterArea: Major municipal sectors and districts:\n"
        "    * ASU / Downtown / Rio Salado: CharacterArea LIKE '%ASU%' or CharacterArea LIKE '%DT%'\n"
        "    * Apache: CharacterArea LIKE '%Apache%'\n"
        "    * Alameda: CharacterArea LIKE '%Alameda%'\n"
        "    * Kiwanis: CharacterArea LIKE '%Kiwanis%'\n"
        "    * South Tempe: CharacterArea LIKE '%South Tempe%'\n"
        "- OffenseCustom: Crime/offense category (e.g., %THEFT%, %BURGLARY%, %DRUG%, %TRESPASS%, %ASSAULT%, %DAMAGE%, %DISORDERLY%).\n"
        "    * Car break-ins / theft from a car: (OffenseCustom LIKE '%FROM MOTOR VEHICLE%' OR OffenseCustom LIKE '%FROM VEHICLE%')\n"
        "      (labels include 'THEFT FROM MOTOR VEHICLE' and 'THEFT/BURGLARY FROM VEHICLE'; plain %THEFT% is every theft)\n"
        "    * Stolen cars / vehicle theft: OffenseCustom LIKE '%MOTOR VEHICLE THEFT%'\n"
        "    * Shoplifting: OffenseCustom LIKE '%SHOPLIFT%' (its label is 'SHOPLIFTING', which does not contain THEFT)\n"
        "    * Theft in general: OffenseCustom LIKE '%THEFT%'\n"
        "- LocationTranslation: General setting type (e.g. Residence/Home, Highway/Road/Alley/Street/Sidewalk, Parking/Drop Lot/Garage).\n"
        "- PostalCode: 5-digit ZIP code (e.g., '85281', '85282').\n"
        "- NeighborhoodName: Formally recognized neighborhood.\n\n"
        "MULTI-POSSIBILITY SEARCH STRATEGY:\n"
        "1. If an entity could be either a named place or a street, use logical OR to explore both:\n"
        "   e.g. (PlaceName LIKE '%Paseo%' OR ObfuscatedAddress LIKE '%Paseo%')\n"
        "2. If an address with a house number is mentioned, search the street corridor in ObfuscatedAddress.\n"
        "3. If a district/campus is mentioned, search CharacterArea.\n"
        "4. If an offense category is requested alongside a location, combine with AND:\n"
        "   e.g. CharacterArea LIKE '%DT%' AND OffenseCustom LIKE '%THEFT%'\n\n"
        "ANTI-HALLUCINATION RULES:\n"
        "- ONLY use fields listed in the VALID SCHEMA FIELDS above. NEVER use 'Location', 'City', 'Address', or 'Area'.\n"
        "- 'General offenses' refers to the dataset itself; NEVER filter by (OffenseCustom LIKE '%GENERAL%'). Only filter OffenseCustom if a specific crime like 'theft' or 'burglary' is explicitly requested.\n"
        "- order_by_fields: ALWAYS use 'OBJECTID DESC' for latest events. Never use 'report_date'.\n"
        "- out_fields: omit it to use the default fields, or give a comma-separated string or JSON array of field names. NEVER request Latitude, Longitude, XCoordinate, or YCoordinate.\n"
        "- Output strictly a JSON object with keys: where, out_fields, result_record_count, order_by_fields."
    )

    def display_records(self, features: List[Dict[str, Any]]) -> None:
        """Formats and displays retrieved general offenses records in a clean table."""
        if not features:
            print("  No matching records returned by the City of Tempe endpoint.")
            return

        print(f"  Retrieved {len(features)} record(s):\n")
        header = f"  | {'Primary Key':<13} | {'Offense Description':<34} | {'Location Type':<22} | {'Place / Address':<34} | {'Period':<7} |"
        divider = f"  | {'-' * 13} | {'-' * 34} | {'-' * 22} | {'-' * 34} | {'-' * 7} |"
        print(header)
        print(divider)

        for feat in features:
            attrs = feat.get("attributes", {})
            pk = str(attrs.get("PrimaryKey", "N/A")).strip()
            offense = str(attrs.get("OffenseCustom", "Unknown")).strip()
            if len(offense) > 34:
                offense = offense[:31] + "..."
            loc = str(attrs.get("LocationTranslation", "Public Way")).strip()
            if len(loc) > 22:
                loc = loc[:19] + "..."

            place = str(attrs.get("PlaceName") or "").strip()
            addr = str(attrs.get("ObfuscatedAddress") or "Tempe").strip()
            if place and place != "None":
                loc_detail = f"{place} ({addr})"
            else:
                loc_detail = addr

            if len(loc_detail) > 34:
                loc_detail = loc_detail[:31] + "..."

            year = attrs.get("OccurrenceYear", "")
            month = attrs.get("OccurrenceMonth", "")
            period = f"{year}-{month:02d}" if isinstance(month, int) else f"{year}"
            print(f"  | {pk:<13} | {offense:<34} | {loc:<22} | {loc_detail:<34} | {period:<7} |")



# ==============================================================================
# Service 2: Active Street Closures & Construction Barricades
# ==============================================================================
TEMPE_STREET_CLOSURES_ENDPOINT = (
    "https://services.arcgis.com/lQySeXwbBg53XWDi/arcgis/rest/services/"
    "traffic_control_restrictions/FeatureServer/0/query"
)

STREET_CLOSURES_VALID_FIELDS: Set[str] = {
    "OBJECTID",
    "PermitNumber",
    "BasePermitNumber",
    "PermitStatus",
    "WorkOccurringOn",
    "WorkType",
    "RestrictionType",
    "OrganizationName",
    "LocationFrom",
    "LocationTo",
    "LocationFromOther",
    "StreetLocation",
    "StreetLocationOther",
    "AlleyImpacted",
    "StartDate",
    "EndDate",
    "HoursFrom",
    "HoursTo",
    "TotalDuration",
    "TotalDurationDays",
    "NorthboundRestriction",
    "EastboundRestriction",
    "SouthboundRestriction",
    "WestboundRestriction",
    "SidewalkRestriction",
    "BikeLaneRestriction",
    "PermitAddress",
    "Shape__Length",
}


# Allowlist for projections and filters. This layer publishes no restricted
# location fields, so every schema field is allowed; build_query_request
# re-checks the invariant if the schema ever gains one.
STREET_CLOSURES_OUTPUT_FIELDS: FrozenSet[str] = frozenset(STREET_CLOSURES_VALID_FIELDS)

STREET_CLOSURES_SORTABLE_FIELDS: FrozenSet[str] = frozenset(
    {"OBJECTID", "StartDate", "EndDate", "PermitNumber"}
)


class StreetClosuresQueryArgs(ListingQueryArgs):
    """Structured arguments for querying City of Tempe Active Street Closures & Barricades."""

    out_fields: Union[str, List[Any]] = Field(
        default="PermitNumber,StreetLocation,LocationFrom,LocationTo,RestrictionType,WorkType,PermitStatus,StartDate,EndDate,PermitAddress,TotalDurationDays",
        description="Comma-separated string or JSON array of fields to retrieve from the ArcGIS feature layer.",
    )
    order_by_fields: str = Field(
        default="OBJECTID DESC",
        description="Attribute and sort direction, typically OBJECTID DESC or StartDate DESC.",
    )


class StreetClosuresTool(BaseMunicipalTool):
    """Tool implementation for City of Tempe Active Street Closures & Construction Barricades."""

    name = "query_tempe_street_closures"
    display_name = "City of Tempe Active Street Closures & Barricades"
    description = (
        "Active street closures, construction barricades, traffic restrictions, "
        "and lane closures across Tempe corridors: whether a road or lane is "
        "actually closed or restricted, and when. Each record is the traffic-control "
        "permit behind one restriction."
    )
    endpoint = TEMPE_STREET_CLOSURES_ENDPOINT
    valid_schema_fields = STREET_CLOSURES_VALID_FIELDS
    output_fields = STREET_CLOSURES_OUTPUT_FIELDS
    sortable_fields = STREET_CLOSURES_SORTABLE_FIELDS
    date_filter = SpanDateFilter(start_field="StartDate", end_field="EndDate")
    record_id_field = "PermitNumber"
    topic_words = (
        r"closures?", r"closed", r"closing", r"barricades?", r"lanes?", r"detours?", r"road\s*work",
        r"traffic", r"restrictions?", r"restricted", r"blocked", r"shut",
    )
    example_question = "Is University Drive closed this weekend?"
    args_schema = StreetClosuresQueryArgs
    zero_records_hint = (
        "Explore alternative candidate possibilities: "
        "(1) If a street corridor with full suffix was used, search the root name in StreetLocation (e.g., StreetLocation LIKE '%UNIVERSITY%'). "
        "(2) Relax restrictive filters like RestrictionType = 'Roadway Closure' to search all active restrictions on that corridor. "
        "(3) Check LocationFrom, LocationTo, or PermitAddress for matching cross streets."
    )
    system_prompt = (
        "You are an autonomous municipal query agent for the City of Tempe ArcGIS REST API.\n"
        "Your objective is to translate natural language inquiries regarding street closures, road construction, "
        "traffic barricades, and lane restrictions into optimal, grounded queries strictly matching the verified City of Tempe schema while preventing hallucinations.\n\n"
        "VALID SCHEMA FIELDS:\n"
        "- StreetLocation: Primary street name or corridor (e.g., 'UNIVERSITY DR', 'MILL AVE', 'RURAL RD', 'APACHE BLVD', 'BROADWAY RD').\n"
        "    * Match the street corridor using uppercase LIKE: StreetLocation LIKE '%UNIVERSITY%'\n"
        "    * NEVER use full suffixes like 'DRIVE' or 'AVENUE'; use abbreviations or root names: '%UNIVERSITY%', '%MILL%', '%RURAL%'.\n"
        "- LocationFrom: Starting intersection or cross street bounding the restriction (e.g. LocationFrom LIKE '%MCALLISTER%').\n"
        "- LocationTo: Ending intersection or cross street bounding the restriction (e.g. LocationTo LIKE '%PALM%').\n"
        "- RestrictionType: Specific restriction category:\n"
        "    * 'Roadway Closure'\n"
        "    * 'Minor Restrictions'\n"
        "    * 'Multiple Restrictions'\n"
        "- WorkType: Category of ongoing municipal or utility work:\n"
        "    * 'Capital Improvement Project', 'Communication', 'Concrete', 'Maintenance', 'Paving', 'Sewer', 'Streets', 'Utility', 'Water', 'Bore'\n"
        "- PermitStatus: Lifecycle state of the permit: 'Issued', 'Extended'\n"
        "- PermitAddress: Specific street address where permit was issued (e.g. PermitAddress LIKE '%UNIVERSITY%').\n"
        "- PermitNumber: Unique permit identifier (e.g. PermitNumber = 'TCP261099').\n"
        "- StartDate: Unix timestamp (ms) of restriction start.\n"
        "- EndDate: Unix timestamp (ms) of restriction end.\n"
        "- TotalDurationDays: Total duration of restriction in days.\n\n"
        "SEARCH STRATEGY:\n"
        "1. If a specific street corridor is mentioned (e.g., 'University Dr', 'Mill Ave'), filter by StreetLocation:\n"
        "   e.g. StreetLocation LIKE '%UNIVERSITY%'\n"
        "2. If cross streets are mentioned, filter by LocationFrom/LocationTo or StreetLocation.\n"
        "3. If a specific work type is requested (e.g. 'sewer work', 'water repair'), filter WorkType LIKE '%SEWER%'.\n"
        "4. If a full closure is requested, filter RestrictionType LIKE '%Closure%'.\n"
        "5. If no specific filter applies, default to '1=1'.\n\n"
        "ANTI-HALLUCINATION RULES:\n"
        "- ONLY use fields listed in the VALID SCHEMA FIELDS above. NEVER use 'StreetName', 'RoadName', 'ClosureType', 'Description', 'City', or 'Location'.\n"
        "- order_by_fields: ALWAYS use 'OBJECTID DESC' or 'StartDate DESC'. Default to 'OBJECTID DESC'.\n"
        "- out_fields: omit it to use the default fields, or give a comma-separated string or JSON array of field names.\n"
        "- Output strictly a JSON object with keys: where, out_fields, result_record_count, order_by_fields."
    )

    def display_records(self, features: List[Dict[str, Any]]) -> None:
        """Formats and displays retrieved street closure records in a clean table."""
        if not features:
            print("  No matching records returned by the City of Tempe endpoint.")
            return

        print(f"  Retrieved {len(features)} record(s):\n")
        header = f"  | {'Permit #':<11} | {'Street Location':<18} | {'Cross Streets / Limits':<28} | {'Restriction':<20} | {'Work Type':<14} | {'Status':<8} |"
        divider = f"  | {'-' * 11} | {'-' * 18} | {'-' * 28} | {'-' * 20} | {'-' * 14} | {'-' * 8} |"
        print(header)
        print(divider)

        for feat in features:
            attrs = feat.get("attributes", {})
            permit = str(attrs.get("PermitNumber") or "N/A")[:11]
            street = str(attrs.get("StreetLocation") or "N/A")[:18]
            loc_from = attrs.get("LocationFrom")
            loc_to = attrs.get("LocationTo")
            if loc_from and loc_to:
                bounds = f"{loc_from} to {loc_to}"
            elif loc_from:
                bounds = f"From {loc_from}"
            elif attrs.get("PermitAddress"):
                bounds = str(attrs.get("PermitAddress"))
            else:
                bounds = "Corridor"
            bounds = bounds[:28]
            restriction = str(attrs.get("RestrictionType") or "Unknown")[:20]
            work = str(attrs.get("WorkType") or "General")[:14]
            status = str(attrs.get("PermitStatus") or "Unknown")[:8]
            print(f"  | {permit:<11} | {street:<18} | {bounds:<28} | {restriction:<20} | {work:<14} | {status:<8} |")



# ==============================================================================
# Service 3: Permits Issued by Building Safety (Open Data)
# ==============================================================================
TEMPE_BUILDING_PERMITS_ENDPOINT = (
    "https://services.arcgis.com/lQySeXwbBg53XWDi/arcgis/rest/services/"
    "building_permits/FeatureServer/0/query"
)

BUILDING_PERMITS_VALID_FIELDS: Set[str] = {
    "OBJECTID",
    "PermitNum",
    "Description",
    "AppliedDate",
    "AppliedDateDtm",
    "IssuedDate",
    "IssuedDateDtm",
    "CompletedDate",
    "CompletedDateDtm",
    "Type",
    "StatusCurrent",
    "OriginalAddress1",
    "OriginalAddress2",
    "OriginalCity",
    "OriginalState",
    "OriginalZip",
    "PermitClass",
    "PermitType",
    "PermitTypeDesc",
    "StatusDate",
    "StatusDateDtm",
    "TotalSqFt",
    "Latitude",
    "Longitude",
    "EstProjectCost",
    "HousingUnits",
    "ContractorCompanyName",
    "ContractorLicNum",
    "ExpiresDate",
    "ExpiresDateDtm",
    "COIssuedDate",
    "COIssuedDateDtm",
    "VoidDate",
    "VoidDateDtm",
    "ProjectName",
    "Fee",
    "ContractorPhone",
    "ContractorAddress1",
    "ContractorAddress2",
    "ContractorCity",
    "ContractorState",
    "ContractorZip",
    "ContractorEmail",
    "Zone",
}

# Allowlist for projections and filters. It leaves out the restricted
# coordinates, the contractors' contact details, and the text copies of the
# date fields (AppliedDate, IssuedDate, ...), so date questions go through the
# typed date filter rather than string comparisons the agent cannot check.
BUILDING_PERMITS_OUTPUT_FIELDS: FrozenSet[str] = frozenset({
    "OBJECTID",
    "PermitNum",
    "Description",
    "AppliedDateDtm",
    "IssuedDateDtm",
    "CompletedDateDtm",
    "ExpiresDateDtm",
    "Type",
    "StatusCurrent",
    "OriginalAddress1",
    "OriginalZip",
    "PermitClass",
    "PermitType",
    "PermitTypeDesc",
    "ProjectName",
    "TotalSqFt",
    "EstProjectCost",
    "HousingUnits",
})

BUILDING_PERMITS_SORTABLE_FIELDS: FrozenSet[str] = frozenset(
    {"OBJECTID", "IssuedDateDtm", "AppliedDateDtm", "PermitNum"}
)


class BuildingPermitsQueryArgs(ListingQueryArgs):
    """Structured arguments for querying City of Tempe permits issued by Building Safety."""

    out_fields: Union[str, List[Any]] = Field(
        default="PermitNum,IssuedDateDtm,Type,PermitTypeDesc,StatusCurrent,OriginalAddress1,Description",
        description="Comma-separated string or JSON array of fields to retrieve from the ArcGIS feature layer.",
    )
    order_by_fields: str = Field(
        default="OBJECTID DESC",
        description="Attribute and sort direction, typically OBJECTID DESC or IssuedDateDtm DESC.",
    )


class BuildingPermitsTool(BaseMunicipalTool):
    """Tool implementation for permits issued by the City of Tempe Building Safety Division."""

    name = "query_tempe_building_permits"
    display_name = "City of Tempe Permits Issued by Building Safety"
    description = (
        "Building, demolition, remodel, paving, sewer, water and other permits issued "
        "by Building Safety: what work the city authorized at an address, its permit "
        "type and status, and when it was issued. It does not say whether a road or "
        "lane is closed."
    )
    endpoint = TEMPE_BUILDING_PERMITS_ENDPOINT
    valid_schema_fields = BUILDING_PERMITS_VALID_FIELDS
    output_fields = BUILDING_PERMITS_OUTPUT_FIELDS
    sortable_fields = BUILDING_PERMITS_SORTABLE_FIELDS
    # A date question means the issue date. IssuedDateDtm is a calendar day with
    # no time zone, stored as midnight UTC; it is never null in the live layer.
    date_filter = CalendarDateFilter("IssuedDateDtm", meaning="issue date")
    record_id_field = "PermitNum"
    # A permit is never evidence that work is happening: it records authorization only.
    answer_caveat = (
        "A permit records work the city authorized; it does not show whether work is "
        "under way or where crews are now."
    )
    topic_words = (
        r"permits?", r"permitted", r"demolition", r"demolish\w*", r"remodel\w*", r"building\s+safety",
        r"approv\w*", r"authoriz\w*",
    )
    example_question = "What demolition permits were issued on Mill Ave?"
    args_schema = BuildingPermitsQueryArgs
    zero_records_hint = (
        "Explore alternative candidate possibilities: "
        "(1) Search the street's root name without the house number or suffix (e.g., OriginalAddress1 LIKE '%UNIVERSITY%'). "
        "(2) Relax Type or PermitTypeDesc to a shorter LIKE pattern, or drop it and keep the address. "
        "(3) Check ProjectName or Description for the place or project name."
    )
    system_prompt = (
        "You are an autonomous municipal query agent for the City of Tempe ArcGIS REST API.\n"
        "Your objective is to translate natural language inquiries about building, demolition, remodel, "
        "paving, sewer and other construction permits issued by Building Safety into grounded queries "
        "strictly matching the verified City of Tempe schema while preventing hallucinations.\n\n"
        "VALID SCHEMA FIELDS:\n"
        "- PermitNum: Unique permit number (e.g. PermitNum = 'BP261234').\n"
        "- OriginalAddress1: Street address in uppercase with abbreviated suffix, e.g. '1200 E UNIVERSITY DR', '400 S MILL AVE'.\n"
        "    * Match a street with LIKE on its uppercase root name: OriginalAddress1 LIKE '%UNIVERSITY%'\n"
        "    * Match one address with its number, direction and root: OriginalAddress1 LIKE '%1200 E UNIVERSITY%'\n"
        "- OriginalZip: ZIP code as text, e.g. OriginalZip = '85281'.\n"
        "- Type: Kind of work, e.g. 'Demolition', 'Tenant Improvement', 'Pool', 'Grading', 'New Multi-Family', "
        "'New Single Family Residential', 'New Commercial', 'Residential Addition/Alteration/Remodel', "
        "'Commercial Addition/Alteration', 'Mechanical, Electrical, Plumbing', 'Single Family Repair/Replace/Upgrade', "
        "'Water Sewer', 'Fire Sprinklers', 'Other'. Match with LIKE, e.g. Type LIKE '%Demolition%'.\n"
        "- PermitTypeDesc: Permit program, e.g. 'Building Permit', 'Paving Permit', 'Sewer Permit', 'Water Permit', "
        "'Drainage Permit', 'Street Lights Permit', 'Underground Fire Permit', 'Single Family Residential Permit'.\n"
        "- StatusCurrent: e.g. 'Applied', 'Issued', 'Finaled', 'Closed', 'Expired', 'Revoked'.\n"
        "    * 'Issued' in a question ('permits issued today', 'issued on Mill Ave') means the permit was issued, "
        "not its current status: do not filter StatusCurrent for it. Filter StatusCurrent only when the user asks "
        "about status, e.g. 'expired permits' or 'permits still open'.\n"
        "- ProjectName: Optional project name, often empty.\n"
        "- Description: Free-text description of the work.\n"
        "- IssuedDateDtm, AppliedDateDtm: Dates. Never filter on them; date windows are applied automatically.\n\n"
        "SEARCH STRATEGY:\n"
        "1. If a street is mentioned, filter OriginalAddress1 LIKE '%ROOT%' with the street's root name.\n"
        "2. If a kind of work is mentioned (demolition, remodel, pool, apartments), filter Type LIKE '%...%'.\n"
        "3. If a permit program is mentioned (paving, sewer, water), filter PermitTypeDesc LIKE '%...%'.\n"
        "4. If no specific filter applies, default to '1=1'.\n\n"
        "ANTI-HALLUCINATION RULES:\n"
        "- ONLY use fields listed in the VALID SCHEMA FIELDS above. NEVER use 'Address', 'Street', 'PermitNumber', 'City', or 'Status'.\n"
        "- order_by_fields: ALWAYS use 'OBJECTID DESC' or 'IssuedDateDtm DESC'. Default to 'OBJECTID DESC'.\n"
        "- out_fields: omit it to use the default fields, or give a comma-separated string or JSON array of field names.\n"
        "- Output strictly a JSON object with keys: where, out_fields, result_record_count, order_by_fields."
    )

    def display_records(self, features: List[Dict[str, Any]]) -> None:
        """Formats and displays retrieved permit records in a clean table."""
        if not features:
            print("  No matching records returned by the City of Tempe endpoint.")
            return

        print(f"  Retrieved {len(features)} record(s):\n")
        header = f"  | {'Permit #':<12} | {'Issued':<10} | {'Address':<26} | {'Type':<26} | {'Status':<9} |"
        divider = f"  | {'-' * 12} | {'-' * 10} | {'-' * 26} | {'-' * 26} | {'-' * 9} |"
        print(header)
        print(divider)

        for feat in features:
            attrs = feat.get("attributes", {})
            permit = str(attrs.get("PermitNum") or "N/A")[:12]
            issued = _utc_calendar_day(attrs.get("IssuedDateDtm"))
            address = str(attrs.get("OriginalAddress1") or "N/A")[:26]
            work = str(attrs.get("Type") or attrs.get("PermitTypeDesc") or "N/A")[:26]
            status = str(attrs.get("StatusCurrent") or "Unknown")[:9]
            print(f"  | {permit:<12} | {issued:<10} | {address:<26} | {work:<26} | {status:<9} |")


def _utc_calendar_day(epoch_ms: Any) -> str:
    """The calendar day of a date-only field stored as midnight UTC, or 'N/A'."""
    if not isinstance(epoch_ms, (int, float)) or isinstance(epoch_ms, bool):
        return "N/A"
    return datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc).date().isoformat()



# ==============================================================================
# Tool Registry Pattern
# ==============================================================================
class ToolRegistry:
    """Central registry managing municipal tools and providing routing metadata."""

    def __init__(self) -> None:
        self._tools: Dict[str, BaseMunicipalTool] = {}
        self._default_tool_name: Optional[str] = None

    def register(self, tool: BaseMunicipalTool, is_default: bool = False) -> None:
        """Register a municipal tool in the registry."""
        self._tools[tool.name] = tool
        if is_default or self._default_tool_name is None:
            self._default_tool_name = tool.name

    def get(self, name: str) -> Optional[BaseMunicipalTool]:
        """Retrieve a registered tool by its unique name."""
        return self._tools.get(name)

    def get_default_tool(self) -> BaseMunicipalTool:
        """Return the default fallback tool."""
        if not self._tools:
            raise RuntimeError("Tool registry is empty.")
        if self._default_tool_name and self._default_tool_name in self._tools:
            return self._tools[self._default_tool_name]
        return next(iter(self._tools.values()))

    def list_tools(self) -> List[BaseMunicipalTool]:
        """Return a list of all registered tool instances."""
        return list(self._tools.values())

    def get_tool_names(self) -> List[str]:
        """Return all registered tool names."""
        return list(self._tools.keys())

    def registered_urls(self) -> FrozenSet[str]:
        """Every URL TempeSense may request: each layer's query endpoint and its metadata URL."""
        return frozenset(
            url for tool in self._tools.values() for url in (tool.endpoint, build_metadata_request(tool).endpoint)
        )

    def get_routing_descriptions(self) -> str:
        """Format registered tools with their names and descriptions for the intent router prompt."""
        lines = []
        for tool in self._tools.values():
            lines.append(f"- Tool: `{tool.name}`\n  Description: {tool.description}")
        return "\n".join(lines)


def build_default_tool_registry() -> ToolRegistry:
    """Build and return a ToolRegistry populated with verified City of Tempe tools."""
    registry = ToolRegistry()
    registry.register(GeneralOffensesTool(), is_default=True)
    registry.register(StreetClosuresTool())
    registry.register(BuildingPermitsTool())
    return registry


# ==============================================================================
# LLM Client
# ==============================================================================
LLM_TIMEOUT_SECONDS = 60.0


class LLMUnavailableError(RuntimeError):
    """The LLM call itself failed (network, authentication, timeout, or provider error)."""


class ChatModel(Protocol):
    name: str

    def complete(self, messages: List[Dict[str, str]], timeout: float) -> str:
        """Return the content of one JSON-mode chat completion; raise LLMUnavailableError on failure."""
        ...


class OpenAIChatModel:
    """OpenAI-compatible chat model. SDK retries are off so one budgeted call is one request."""

    def __init__(self, base_url: str, api_key: str, model: str) -> None:
        self.name = f"{model} (via {base_url})"
        self._base_url = base_url
        self._api_key = api_key
        self._model = model

    def complete(self, messages: List[Dict[str, str]], timeout: float) -> str:
        from openai import OpenAI, OpenAIError

        client = OpenAI(
            base_url=self._base_url, api_key=self._api_key, timeout=timeout, max_retries=0
        )
        try:
            response = client.chat.completions.create(
                model=self._model,
                messages=messages,
                response_format={"type": "json_object"},
                temperature=0.0,
            )
        except OpenAIError as exc:
            raise LLMUnavailableError(f"LLM call failed: {exc}") from exc
        if not response.choices:
            raise LLMUnavailableError("LLM returned no choices")
        return response.choices[0].message.content or ""


def parse_json_object(content: str) -> Dict[str, Any]:
    """Parse the first JSON object in an LLM reply; malformed output is a contract violation."""
    content = content.strip()
    json_match = re.search(r"\{.*\}", content, re.DOTALL)
    try:
        parsed = json.loads(json_match.group(0) if json_match else content)
    except json.JSONDecodeError:
        raise QueryContractError(["LLM output was not valid JSON"]) from None
    if not isinstance(parsed, dict):
        raise QueryContractError(["LLM output was not a JSON object"])
    return parsed


# ==============================================================================
# Agentic ReAct Engine (Multi-Tool Orchestration & Schema Validation)
# ==============================================================================
class RunOutcome:
    """The outcome values reported in run() results."""

    SUCCESS = "success"
    NO_RESULTS = "no_results"
    QUERY_REJECTED = "query_rejected"
    QUERY_FAILED = "query_failed"
    UPSTREAM_ERROR = "upstream_error"
    LLM_UNAVAILABLE = "llm_unavailable"
    BUDGET_EXHAUSTED = "budget_exhausted"
    UNSUPPORTED_DATE = "unsupported_date"
    UNSUPPORTED_QUESTION = "unsupported_question"
    OUTSIDE_COVERAGE = "outside_coverage"


_FAILURE_OUTCOMES: Tuple[Tuple[Type[Exception], str], ...] = (
    (QueryContractError, RunOutcome.QUERY_REJECTED),
    (ArcGISQueryError, RunOutcome.QUERY_FAILED),
    (UpstreamError, RunOutcome.UPSTREAM_ERROR),
    (LLMUnavailableError, RunOutcome.LLM_UNAVAILABLE),
    (BudgetExhausted, RunOutcome.BUDGET_EXHAUSTED),
    (UnsupportedDateError, RunOutcome.UNSUPPORTED_DATE),
)
_EXPECTED_FAILURES = tuple(error_type for error_type, _ in _FAILURE_OUTCOMES)


# Extraction arguments that only shape a listing; a count request never sends them.
_LISTING_ONLY_ARGUMENTS = frozenset({"out_fields", "order_by_fields", "result_record_count"})


class AnswerMode:
    LIST = "list"
    COUNT = "count"
    GROUPED_COUNT = "grouped_count"  # Recognized only to be refused.


# "a number of thefts" means several, not a count, so a bare "a ... of" is excluded;
# "give me a count of" is an explicit request and is matched on its own.
_COUNT_QUESTION = re.compile(
    r"\bhow\s+many\b|(?<!\ba\s)\b(?:total\s+)?(?:number|count)\s+of\b|^\s*count\b|"
    r"\b(?:give|get|show|tell)\s+(?:me\s+|us\s+)?a\s+(?:count|tally)\s+of\b|"
    # "the crime total for ..." asks for a number; "a total closure on ..." describes a closure.
    r"\btall(?:y|ies)\b|\bthe\s+(?:\w+\s+)?total(?=\s+(?:for|of|in|across)\b|\s*[?.!]?\s*$)",
    re.IGNORECASE,
)
# Count wording that only matters next to grouping words ("theft counts by area").
_GROUPED_COUNT_WORD = re.compile(r"\b(?:counts?|totals|tall(?:y|ies))\b", re.IGNORECASE)
# A count per group needs grouped statistics, which one total would misstate.
_GROUPING_PHRASE = re.compile(
    r"\b(?:(?:for\s+)?(?:per|each|every)(?:\s+\w+)?|breakdown|break(?:ing)?\s+down|broken\s+down|"
    r"grouped(?:\s+by\s+\w+)?|"
    r"by\s+(?:month|year|week|day|hour|type|category|offense|neighborhood|area|street|zip|beat|district))\b",
    re.IGNORECASE,
)


# Wording that asks for one total across groups ("in total across these neighborhoods").
_EXPLICIT_TOTAL = re.compile(
    r"\b(?:in\s+total|total\s+(?:number|count)|grand\s+total|combined|altogether|all\s+together|overall)\b",
    re.IGNORECASE,
)


def is_count_question(question: str) -> bool:
    """True for a clear request for one total ("how many ..."), not a count per group."""
    return bool(_COUNT_QUESTION.search(question)) and grouped_count_phrase(question) is None


def grouped_count_phrase(question: str) -> Optional[str]:
    """
    The grouping words of a count-per-group question ("per street"), or None for
    any other question. Wording that explicitly asks for one total wins over
    grouping words, so "how many in total across each of these" stays a count.
    """
    asks_for_counts = _COUNT_QUESTION.search(question) or _GROUPED_COUNT_WORD.search(question)
    if not asks_for_counts or _EXPLICIT_TOTAL.search(question):
        return None
    grouping = _GROUPING_PHRASE.search(question)
    return grouping.group(0) if grouping else None


def _grouped_count_message(question: str, phrase: str) -> str:
    example = ""
    # Dropping "per street" or "by month" leaves a total question; dropping "breakdown" may not.
    if re.match(r"(?:for\s+)?(?:per|each|every|by|grouped)\b", phrase, re.IGNORECASE):
        total_question = re.sub(r"\s+([?.!])", r"\1", " ".join(question.replace(phrase, " ").split()))
        # Suggest it only if it would actually run as a count ("Show me crime counts." would not).
        if is_count_question(total_question):
            example = f", such as \"{total_question}\""
    return (
        f"Counts for each group ('{phrase}') are not supported. "
        f"Ask for one total instead{example}, or ask for a listing of the records."
    )


# Where crews are at this moment is not in any layer: closures are scheduled
# restrictions and permits are authorizations. A question that also names a
# restriction ("are crews blocking lanes right now?") is about the restriction
# and goes to Street Closures instead.
_CREW_WORD = re.compile(r"\b(?:crews?|workers?|workmen)\b", re.IGNORECASE)
_PRESENCE_NOW = re.compile(
    r"\b(?:right\s+now|currently|at\s+the\s+moment|at\s+this\s+moment|as\s+we\s+speak|"
    r"real[-\s]?time|on[-\s]site)\b",
    re.IGNORECASE,
)
_RESTRICTION_WORD = re.compile(
    r"\b(?:clos(?:e|ed|ing|ure|ures)|block(?:s|ed|ing)?|lanes?|barricades?|detours?|restrict(?:ed|ion|ions)?)\b",
    re.IGNORECASE,
)
REALTIME_CREW_MESSAGE = (
    "No layer TempeSense uses shows where crews are working in real time. Street Closures lists "
    "scheduled lane and road restrictions with their dates, and Building Permits lists work the city "
    "authorized; neither shows that crews are on site now. Ask, for example, "
    "\"Which lanes are closed on Mill Ave today?\" or \"What permits were issued on Mill Ave?\""
)


def asks_for_realtime_crew_location(question: str) -> bool:
    """True when a question asks where crews are, or whether they are on site, at this moment."""
    return bool(
        _CREW_WORD.search(question)
        and _PRESENCE_NOW.search(question)
        and not _RESTRICTION_WORD.search(question)
    )


def grounded_answer(
    tool: "BaseMunicipalTool",
    response: Union[ArcGISResponse, ArcGISCountResponse],
    coverage: Optional[CoverageAssessment] = None,
    broadened_from: Optional[ArcGISQueryRequest] = None,
) -> str:
    """
    The answer, rendered only from the validated request and the ArcGIS response.

    It quotes the layer, the filter actually sent and the date window, and cites
    record IDs exactly as returned; nothing is inferred or filled in.
    """
    if isinstance(response, ArcGISCountResponse):
        return _count_answer(tool, response, coverage)

    request = response.request
    scope = _filter_text(request.filter_where)
    if request.date_window is not None:
        scope += f" for {request.date_window.describe()}, {tool.date_filter.label}"
    sentences = _listing_sentences(tool, response, scope, broadened_from)
    if coverage is not None:
        sentences.append(_coverage_sentence(coverage))
    if tool.answer_caveat:
        sentences.append(tool.answer_caveat)
    return " ".join(sentences)


def _count_answer(
    tool: "BaseMunicipalTool", response: ArcGISCountResponse, coverage: Optional[CoverageAssessment]
) -> str:
    request = response.request
    noun = "record" if response.count == 1 else "records"
    filter_text = "none (all records)" if request.filter_where == "1 = 1" else request.filter_where
    sentences = [f"{tool.display_name} reports {response.count} matching {noun}.", f"Filter: {filter_text}."]
    if request.date_window is not None:
        sentences.append(f"Dates: {request.date_window.describe()}, {tool.date_filter.label}.")
    if coverage is not None and coverage.unconfirmed_days:
        sentences.append(f"Coverage for {coverage.unconfirmed_days} is unconfirmed, so the total may be incomplete.")
    if tool.answer_caveat:
        sentences.append(tool.answer_caveat)
    return " ".join(sentences)


def _filter_text(filter_where: str) -> str:
    return "all records (no filter)" if filter_where == "1 = 1" else f"the filter {filter_where}"


def _listing_sentences(
    tool: "BaseMunicipalTool",
    response: ArcGISResponse,
    scope: str,
    broadened_from: Optional[ArcGISQueryRequest],
) -> List[str]:
    request, shown = response.request, len(response.features)
    if broadened_from is not None:
        sentences = [
            f"Broader results: no records matched {_filter_text(broadened_from.filter_where)}; "
            f"the {shown} displayed record(s) from {tool.display_name} match {scope}."
        ]
    elif shown:
        sentences = [f"Displaying {shown} record(s) from {tool.display_name} matching {scope}."]
    else:
        return [f"{tool.display_name} returned no records matching {scope}."]

    id_field = tool.record_id_field
    if id_field is None or id_field not in request.out_fields:
        sentences.append("Record IDs were not part of this response.")
    else:
        ids = [
            str(value).strip()
            for value in (feature["attributes"].get(id_field) for feature in response.features)
            if value is not None and str(value).strip()
        ]
        if ids:
            sentences.append(f"Record IDs ({id_field}): {', '.join(ids)}.")
        if len(ids) < shown:
            sentences.append(f"{shown - len(ids)} displayed record(s) have no {id_field} in the response.")
    if shown >= request.result_record_count:
        sentences.append(
            f"The listing reached its limit of {request.result_record_count} record(s), so the source may hold "
            "more matching records; ask \"how many\" for the source's total."
        )
    return sentences


def _coverage_sentence(coverage: CoverageAssessment) -> str:
    if coverage.status == CoverageStatus.CONFIRMED:
        return "The source confirms coverage for every requested day."
    return f"Coverage for {coverage.unconfirmed_days} is unconfirmed, so matching records may be missing for those dates."


class _Retrieval(NamedTuple):
    response: Union[ArcGISResponse, ArcGISCountResponse]
    outcome: str
    detail: str
    # The original request when the records come from a broader relaxed query instead.
    broadened_from: Optional[ArcGISQueryRequest] = None


@dataclass(frozen=True)
class QueryContext:
    """
    The validated source, filter, resolved dates and mode of one answered
    question, which follow-ups reuse. The filter never contains the date
    predicate: dates are kept apart so a follow-up can replace them cleanly.
    broadened marks an answer whose records came from a relaxed query rather
    than the one the user asked. A listing also keeps its fields, sort and
    record limit, so an edited listing shows the same columns.
    """

    tool_name: str
    filter_where: str
    date_window: Optional[DateWindow]
    broadened: bool = False
    mode: str = AnswerMode.LIST
    out_fields: Optional[str] = None
    order_by_fields: Optional[str] = None
    result_record_count: Optional[int] = None

    @classmethod
    def from_result(cls, result: Mapping[str, Any]) -> Optional["QueryContext"]:
        """
        The context of an answered run, or None when the run established none. An
        empty answer counts: its filter is the original query's, since relaxation
        either failed or also found nothing, so a count of it reports zero.
        """
        answered = result.get("outcome") in (RunOutcome.SUCCESS, RunOutcome.NO_RESULTS)
        if not answered or not result.get("tool") or result.get("filter") is None:
            return None
        window = result.get("date_window")
        date_window = (
            DateWindow(date.fromisoformat(window["first_day"]), date.fromisoformat(window["last_day"]), window["phrase"])
            if window
            else None
        )
        mode = result.get("mode", AnswerMode.LIST)
        listing = result.get("arguments") if mode == AnswerMode.LIST else None
        return cls(
            result["tool"],
            result["filter"],
            date_window,
            broadened=result.get("broadened_from") is not None,
            mode=mode,
            out_fields=listing.get("out_fields") if listing else None,
            order_by_fields=listing.get("order_by_fields") if listing else None,
            result_record_count=listing.get("result_record_count") if listing else None,
        )


@dataclass(frozen=True)
class FollowUpEdit:
    """
    A change to the previous answer's query, applied without re-routing.

    date_window replaces the previous dates when set. narrow_where is a
    condition ANDed onto the previous filter; with model_narrowing the model
    proposes it instead. count switches a listing to a count. Anything left
    unset keeps the previous value.
    """

    date_window: Optional[DateWindow] = None
    narrow_where: Optional[str] = None
    model_narrowing: bool = False
    count: bool = False


class FollowUpRejected(ValueError):
    """
    A follow-up edit that cannot apply to the previous query; no ArcGIS request was sent.

    llm_calls counts the model calls made before the refusal (a proposed narrowing
    that turned out unusable), so the turn still reports them.
    """

    def __init__(self, message: str, llm_calls: int = 0) -> None:
        super().__init__(message)
        self.llm_calls = llm_calls


@dataclass
class _Run:
    """State shared by the steps of one agent run."""

    query: str
    tool: Optional["BaseMunicipalTool"]  # None only when a question is refused before routing.
    client: ArcGISClient
    budget: RunBudget
    date_window: Optional[DateWindow] = None
    coverage: Optional[CoverageAssessment] = None
    mode: str = AnswerMode.LIST


def _describe_broadening(original: ArcGISQueryRequest, broader: ArcGISQueryRequest) -> List[str]:
    """List each query argument the relaxation changed, as "name: old -> new"; dates never change."""
    before = {**original.as_arguments(), "where": original.filter_where}
    after = {**broader.as_arguments(), "where": broader.filter_where}
    return [f"{name}: {before[name]} -> {after[name]}" for name in before if before[name] != after[name]]


def _narrowed_filter(tool: "BaseMunicipalTool", base_filter: str, narrowing: Optional[str]) -> str:
    """
    The previous filter ANDed with one more condition, validated for the tool.
    Raises FollowUpRejected when the condition is invalid for the tool, touches
    its date fields, or constrains a field the previous filter already uses:
    adding to or replacing that condition would be a guess.
    """
    if narrowing is None:
        return base_filter
    try:
        condition, condition_fields = _parse_where(narrowing, tool.output_fields)
        _, base_fields = _parse_where(base_filter, tool.output_fields)
    except QueryContractError as rejection:
        raise FollowUpRejected(f"That change cannot apply to {tool.display_name}: {rejection}") from None
    date_fields = set(tool.date_filter.fields) if tool.date_filter else set()
    if condition_fields & date_fields:
        raise FollowUpRejected("Dates are set from the conversation, not by a filter condition.")
    if condition in base_filter:
        return base_filter
    shared = sorted(condition_fields & base_fields)
    if shared:
        raise FollowUpRejected(
            f"The previous answer is already limited by {', '.join(shared)} ({base_filter}), so it is unclear "
            "whether to add this condition or replace that one."
        )
    combined = condition if base_filter == "1 = 1" else f"({base_filter}) AND {condition}"
    return normalize_where_clause(combined, tool.output_fields)


def _follow_up_arguments(
    tool: "BaseMunicipalTool",
    context: "QueryContext",
    filter_where: str,
    date_window: Optional[DateWindow],
    mode: str,
) -> Any:
    """Arguments for an edited query, validated through the same request builders as any other."""
    if mode == AnswerMode.COUNT:
        args: Any = SimpleNamespace(where=filter_where)
    else:
        listing = {
            "out_fields": context.out_fields,
            "order_by_fields": context.order_by_fields,
            "result_record_count": context.result_record_count,
        }
        try:
            args = tool.args_schema(where=filter_where, **{k: v for k, v in listing.items() if v is not None})
        except ValidationError as exc:
            raise FollowUpRejected(f"The edited query is not valid: {exc.errors()[0]['msg']}") from None
    try:
        # Checked here so a rejected edit sends nothing; dispatch validates again.
        if mode == AnswerMode.COUNT:
            build_count_request(tool, args, date_window)
        else:
            build_query_request(tool, args, date_window)
    except QueryContractError as rejection:
        raise FollowUpRejected(f"The edited query was rejected before dispatch: {rejection}") from None
    return args


def _outcome_for_failure(failure: Exception) -> str:
    for error_type, outcome in _FAILURE_OUTCOMES:
        if isinstance(failure, error_type):
            return outcome
    raise TypeError(f"no outcome defined for {type(failure).__name__}")


class MunicipalAgent:
    """
    Orchestrates perception, intent routing, parameter reasoning, execution, and presentation.

    llm, transport, budget_factory and clock default to the live OpenAI-compatible
    model, HTTP transport, RunBudget and the current Phoenix time; tests and the
    offline demo inject fakes. The clock decides what "today" means.
    """

    def __init__(
        self,
        registry: Optional[ToolRegistry] = None,
        llm: Optional[ChatModel] = None,
        transport: Optional[ArcGISTransport] = None,
        budget_factory: Optional[Callable[[], RunBudget]] = None,
        clock: Optional[Callable[[], datetime]] = None,
    ):
        self.registry = registry if registry is not None else build_default_tool_registry()
        self.transport = transport if transport is not None else RequestsTransport()
        self.budget_factory = budget_factory if budget_factory is not None else RunBudget
        self.clock = clock if clock is not None else (lambda: datetime.now(PHOENIX))
        self.llm = llm if llm is not None else self._llm_from_environment()

    @staticmethod
    def _llm_from_environment() -> OpenAIChatModel:
        api_key = os.getenv("OPENAI_API_KEY", "").strip()
        if not api_key or api_key.startswith("your_"):
            raise ValueError(
                "OPENAI_API_KEY is not set. Please add OPENAI_API_KEY to your .env file "
                "or set it in your environment to run the agent."
            )
        return OpenAIChatModel(
            base_url=os.getenv("OPENAI_BASE_URL", "https://openai.rc.asu.edu/v1").strip(),
            api_key=api_key,
            model=os.getenv("OPENAI_MODEL", "llama4-scout-17b").strip(),
        )

    def _complete_json(self, messages: List[Dict[str, str]], budget: RunBudget) -> Dict[str, Any]:
        timeout = budget.start_llm_call(LLM_TIMEOUT_SECONDS)
        return parse_json_object(self.llm.complete(messages, timeout))

    def _llm_route_intent(self, user_query: str, budget: RunBudget) -> str:
        """Evaluate user inquiry and dynamically select target tool from the registry."""
        routing_prompt = (
            "You are the perception and intent routing engine for TempeSense, "
            "an autonomous civic AI agent for the City of Tempe.\n"
            "Your objective is to analyze the user inquiry and select the single most appropriate tool "
            "from the registered municipal tools.\n\n"
            "AVAILABLE MUNICIPAL TOOLS:\n"
            f"{self.registry.get_routing_descriptions()}\n\n"
            "ROUTING RULES:\n"
            "1. If the inquiry relates to crime, police reports, theft, burglary, assault, public safety, "
            "or general offenses, select 'query_tempe_general_offenses'.\n"
            "2. If the inquiry asks whether a road or lane is closed, blocked or restricted, or about barricades, "
            "detours or traffic restrictions, select 'query_tempe_street_closures', even when it mentions construction. "
            "Also select it when the inquiry asks where work is happening now or is under way: restrictions are dated, "
            "while a permit only shows that work was authorized.\n"
            "3. If the inquiry asks what work was permitted, approved or authorized, or about building, demolition, "
            "remodel, paving or sewer permits at an address or on a street, select 'query_tempe_building_permits'.\n"
            "4. You must output strictly a JSON object with keys: 'tool_name' and 'reasoning'.\n"
            "5. 'tool_name' must exactly match one of the available tool names."
        )
        messages = [
            {"role": "system", "content": routing_prompt},
            {"role": "user", "content": user_query},
        ]
        try:
            selected = str(self._complete_json(messages, budget).get("tool_name", "")).strip()
        except (BudgetExhausted, LLMUnavailableError, QueryContractError) as exc:
            print(f"  LLM routing unavailable ({exc}); using heuristic routing.")
            return self._heuristic_route(user_query)

        if self.registry.get(selected):
            return selected
        print(f"  LLM selected unknown tool {selected!r}; using heuristic routing.")
        return self._heuristic_route(user_query)

    def _heuristic_route(self, user_query: str) -> str:
        """Rule-based heuristic fallback for offline testing or transient LLM connectivity issues."""
        q_lower = user_query.lower()
        # Closure words win over permit words: "is Mill closed for permitted work?"
        # asks about the road. Permit words include explicit Building Safety and
        # approval wording. Bare "construction" means street work unless a permit
        # word is present.
        closure_keywords = {
            "closure", "closures", "closed", "barricade", "barricades",
            "traffic", "roadway", "lane", "detour", "street restriction"
        }
        permit_keywords = {
            "permit", "demolition", "remodel", "building safety",
            "approv", "authoriz", "sign off", "signed off",
        }
        for keywords, tool_name in (
            (closure_keywords, "query_tempe_street_closures"),
            (permit_keywords, "query_tempe_building_permits"),
            ({"construction"}, "query_tempe_street_closures"),
        ):
            if any(kw in q_lower for kw in keywords) and self.registry.get(tool_name):
                return tool_name

        return self.registry.get_default_tool().name

    def _llm_extract_parameters(self, run: "_Run", error_feedback: Optional[str] = None) -> BaseModel:
        """
        Ask the LLM for tool arguments. Raises QueryContractError when the reply is
        not a JSON object of valid arguments; the caller decides whether to correct.
        """
        system_prompt = run.tool.system_prompt
        if run.date_window is not None:
            system_prompt += (
                f"\n\nDATE FILTER: Records are limited to {run.date_window.describe()} (Phoenix time) "
                f"automatically. Do not add conditions on {list(run.tool.date_filter.fields)}."
            )
        if run.mode == AnswerMode.COUNT:
            system_prompt += (
                "\n\nCOUNT: The user wants a total. Only the where clause is used; ArcGIS counts every "
                "matching record, so out_fields, order_by_fields and result_record_count are ignored."
            )
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": run.query},
        ]
        if error_feedback:
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Diagnostic feedback: {error_feedback}\n"
                        "Please re-evaluate candidate possibilities and output corrected parameters strictly within the schema."
                    ),
                }
            )

        raw_arguments = self._complete_json(messages, run.budget)
        if run.mode == AnswerMode.COUNT:
            # A count sends only the where clause, so a listing-only value the model
            # added anyway (say, a record limit above the listing cap) must not force a
            # correction; the schema defaults stand in for the dropped keys.
            raw_arguments = {key: value for key, value in raw_arguments.items() if key not in _LISTING_ONLY_ARGUMENTS}
        try:
            return run.tool.args_schema(**raw_arguments)
        except ValidationError as exc:
            raise QueryContractError(
                [f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()]
            ) from None

    def run(
        self, user_query: str, explicit_tool_name: Optional[str] = None
    ) -> Dict[str, Any]:
        budget = self.budget_factory()

        print("=" * 80)
        print("  TEMPESENSE: AUTONOMOUS AGENT RUN")
        print("=" * 80)
        print(f"[INPUT QUERY]: \"{user_query}\"\n")

        grouping = grouped_count_phrase(user_query)
        if grouping is not None:
            return self._refuse_grouped_count(user_query, explicit_tool_name, budget, grouping)
        if asks_for_realtime_crew_location(user_query):
            return self._refuse_realtime_crew_question(user_query, explicit_tool_name, budget)

        tool = self._select_tool(user_query, explicit_tool_name, budget)
        print(f"  Target Service:   {tool.display_name}")
        print(f"  AI Model:         {self.llm.name}")

        run = _Run(user_query, tool, self._client(budget), budget)
        if is_count_question(user_query):
            run.mode = AnswerMode.COUNT
        print(f"  Answer Mode:      {run.mode}")
        response: Optional[Union[ArcGISResponse, ArcGISCountResponse]] = None
        broadened_from: Optional[ArcGISQueryRequest] = None
        try:
            run.date_window = self._resolve_date_window(run)
            if run.date_window is not None:
                run.coverage = self._check_coverage(run)
            if run.coverage is not None and run.coverage.status == CoverageStatus.OUTSIDE:
                # Only confirmed coverage reaches OUTSIDE; a reported span never skips the query.
                outcome, detail = RunOutcome.OUTSIDE_COVERAGE, run.coverage.summary
            else:
                response, outcome, detail, broadened_from = self._retrieve(run)
                detail = self._with_coverage_note(run, outcome, detail)
        except _EXPECTED_FAILURES as failure:
            outcome, detail = _outcome_for_failure(failure), str(failure)
        return self._finish(run, response, outcome, detail, broadened_from)

    def count_follow_up(self, question: str, context: "QueryContext") -> Dict[str, Any]:
        """Count the records of an earlier validated query without an LLM call."""
        return self.run_follow_up(question, context, FollowUpEdit(count=True))

    def run_follow_up(self, question: str, context: "QueryContext", edit: FollowUpEdit) -> Dict[str, Any]:
        """
        Run an earlier validated query again with one edit applied.

        The source, filter, dates and mode come from the context unless the edit
        changes them; resolved dates stay those of the earlier answer even if the
        clock has moved on. The edited query passes the same validation boundary
        before anything is sent. Only a model-proposed narrowing calls the LLM.
        Raises FollowUpRejected, before any ArcGIS request, when the edit cannot
        apply to the previous query.
        """
        budget = self.budget_factory()
        print("=" * 80)
        print("  TEMPESENSE: FOLLOW-UP")
        print("=" * 80)
        print(f"[INPUT QUERY]: \"{question}\"\n")
        tool = self.registry.get(context.tool_name)
        if tool is None:
            raise ValueError(f"unknown tool in follow-up context: {context.tool_name!r}")
        mode = AnswerMode.COUNT if edit.count else context.mode
        date_window = edit.date_window if edit.date_window is not None else context.date_window
        if edit.date_window is not None and tool.date_filter is None:
            raise FollowUpRejected(f"{tool.display_name} has no date field, so the previous answer cannot be limited by date.")

        print("[STEP 1: REUSING THE PREVIOUS QUERY]")
        print(f"  Target Service:   {tool.display_name}")
        print(f"  Previous filter:  {context.filter_where}")
        try:
            narrowing = edit.narrow_where
            if edit.model_narrowing:
                narrowing = self._llm_propose_narrowing(question, tool, context, budget)
            filter_where = _narrowed_filter(tool, context.filter_where, narrowing)
            args = _follow_up_arguments(tool, context, filter_where, date_window, mode)
        except FollowUpRejected as rejection:
            raise FollowUpRejected(str(rejection), llm_calls=budget.llm_calls) from None
        print(f"  Filter:           {filter_where}")
        if date_window is not None:
            print(f"  Dates:            {date_window.describe()}, Phoenix time, inclusive")
        print(f"  Answer Mode:      {mode}")

        run = _Run(question, tool, self._client(budget), budget, date_window=date_window, mode=mode)
        response: Optional[Union[ArcGISResponse, ArcGISCountResponse]] = None
        try:
            if run.date_window is not None:
                run.coverage = self._check_coverage(run)
            if run.coverage is not None and run.coverage.status == CoverageStatus.OUTSIDE:
                outcome, detail = RunOutcome.OUTSIDE_COVERAGE, run.coverage.summary
            else:
                response = self._dispatch(run, args)
                outcome, detail = self._follow_up_outcome(run, response)
                detail = self._with_coverage_note(run, outcome, detail)
        except _EXPECTED_FAILURES as failure:
            outcome, detail = _outcome_for_failure(failure), str(failure)
        return self._finish(run, response, outcome, detail)

    def _follow_up_outcome(self, run: "_Run", response: Union[ArcGISResponse, ArcGISCountResponse]) -> Tuple[str, str]:
        scope = f" for {run.date_window.describe()}" if run.date_window is not None else ""
        if isinstance(response, ArcGISCountResponse):
            return RunOutcome.SUCCESS, f"The source reports {response.count} matching record(s){scope}."
        if response.features:
            return RunOutcome.SUCCESS, f"Retrieved {len(response.features)} record(s)."
        # No relaxation: the user just named this filter, so broader records would
        # answer a different question than the one asked.
        return RunOutcome.NO_RESULTS, f"{self._none_found(run)}{scope}."

    def _llm_propose_narrowing(
        self, question: str, tool: BaseMunicipalTool, context: "QueryContext", budget: RunBudget
    ) -> str:
        """Ask the model for one condition that narrows the previous filter; raise FollowUpRejected otherwise."""
        system_prompt = tool.system_prompt + (
            "\n\nFOLLOW-UP EDIT: The user is narrowing the previous answer, whose filter was: "
            f"{context.filter_where}\n"
            "Reply with a JSON object {\"action\": \"narrow\", \"where\": \"<condition>\"}, where the condition "
            "is ANDed onto the previous filter. Use only the valid schema fields, do not repeat the previous "
            f"filter, and do not add conditions on {list(tool.date_filter.fields) if tool.date_filter else []}: "
            "dates are handled separately.\n"
            "If the message does not clearly narrow the previous results (it changes the place, the subject "
            "or the dataset, or it is unclear), reply {\"action\": \"unclear\"}."
        )
        messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": question}]
        try:
            reply = self._complete_json(messages, budget)
        except (QueryContractError, LLMUnavailableError, BudgetExhausted) as failure:
            raise FollowUpRejected(f"The change could not be interpreted ({failure}).") from None
        where = reply.get("where")
        if reply.get("action") != "narrow" or not isinstance(where, str) or not where.strip():
            raise FollowUpRejected("The change does not clearly narrow the previous answer.")
        print(f"  Model narrowing:  {where}")
        return where

    def _finish(
        self,
        run: "_Run",
        response: Optional[Union[ArcGISResponse, ArcGISCountResponse]],
        outcome: str,
        detail: str,
        broadened_from: Optional[ArcGISQueryRequest] = None,
    ) -> Dict[str, Any]:
        """Display the records or count, the grounded answer and the outcome, and build the result."""
        tool = run.tool
        features = response.features if isinstance(response, ArcGISResponse) else []
        count = response.count if isinstance(response, ArcGISCountResponse) else None

        if count is not None:
            print("\n[STEP 4: SERVER-SIDE COUNT]")
            print(f"  Matching records reported by ArcGIS: {count}")
        elif broadened_from is not None:
            print("\n[STEP 4: BROADER RESULTS — THE ORIGINAL QUERY RETURNED NO RECORDS]")
            print(f"  These records match the broader filter: {response.request.filter_where}")
            print(f"  They do not match the original filter:  {broadened_from.filter_where}")
            if run.date_window is not None:
                print(f"  Both filters are limited to {run.date_window.describe()}.")
            print()
            tool.display_records(features)
        elif response is not None:
            print("\n[STEP 4: RETRIEVED MUNICIPAL RECORDS]")
            tool.display_records(features)
        answer = grounded_answer(tool, response, run.coverage, broadened_from) if response is not None else None
        if answer is not None:
            print("\n[ANSWER]")
            print(f"  {answer}")
        self._print_outcome(run, response, outcome, detail)
        return self._result(run, response, outcome, detail, broadened_from, answer)

    def _refuse_grouped_count(
        self, user_query: str, explicit_tool_name: Optional[str], budget: RunBudget, phrase: str
    ) -> Dict[str, Any]:
        """End a count-per-group question before routing, so it costs no LLM call or ArcGIS request."""
        print("[STEP 1: PERCEPTION & INTENT MAPPING]")
        # An explicit tool is reported as given; without one, no tool is chosen.
        tool = self.registry.get(explicit_tool_name) if explicit_tool_name else None
        if tool is not None:
            print(f"  Explicit Tool:    {tool.name}")
        print(f"  Answer Mode:      {AnswerMode.GROUPED_COUNT} (refused before routing)")
        run = _Run(user_query, tool, self._client(budget), budget, mode=AnswerMode.GROUPED_COUNT)
        outcome, detail = RunOutcome.UNSUPPORTED_QUESTION, _grouped_count_message(user_query, phrase)
        self._print_outcome(run, None, outcome, detail)
        return self._result(run, None, outcome, detail)

    def _refuse_realtime_crew_question(
        self, user_query: str, explicit_tool_name: Optional[str], budget: RunBudget
    ) -> Dict[str, Any]:
        """End a question about where crews are right now before routing: no layer can answer it."""
        print("[STEP 1: PERCEPTION & INTENT MAPPING]")
        tool = self.registry.get(explicit_tool_name) if explicit_tool_name else None
        if tool is not None:
            print(f"  Explicit Tool:    {tool.name}")
        print("  Real-time crew locations are not in any source (refused before routing)")
        run = _Run(user_query, tool, self._client(budget), budget)
        if is_count_question(user_query):
            run.mode = AnswerMode.COUNT
        outcome, detail = RunOutcome.UNSUPPORTED_QUESTION, REALTIME_CREW_MESSAGE
        self._print_outcome(run, None, outcome, detail)
        return self._result(run, None, outcome, detail)

    @staticmethod
    def _result(
        run: "_Run",
        response: Optional[Union[ArcGISResponse, ArcGISCountResponse]],
        outcome: str,
        detail: str,
        broadened_from: Optional[ArcGISQueryRequest] = None,
        answer: Optional[str] = None,
    ) -> Dict[str, Any]:
        features = response.features if isinstance(response, ArcGISResponse) else []
        count = response.count if isinstance(response, ArcGISCountResponse) else None
        return {
            "query": run.query,
            "tool": run.tool.name if run.tool is not None else None,
            "arguments": response.request.as_arguments() if response is not None else None,
            # The validated filter without the date predicate; with tool and date_window
            # it is the context a follow-up count reuses.
            "filter": response.request.filter_where if response is not None else None,
            "record_count": len(features),
            "records": [feature["attributes"] for feature in features],
            "outcome": outcome,
            "detail": detail,
            "llm_calls": run.budget.llm_calls,
            "arcgis_requests": run.budget.arcgis_requests,
            "broadened_from": broadened_from.as_arguments() if broadened_from is not None else None,
            "date_window": run.date_window.as_dict() if run.date_window is not None else None,
            "coverage": run.coverage.as_dict() if run.coverage is not None else None,
            "mode": run.mode,
            "count": count,  # The source's count; record_count is only the rows listed.
            "answer": answer,
        }

    def _select_tool(
        self, user_query: str, explicit_tool_name: Optional[str], budget: RunBudget
    ) -> BaseMunicipalTool:
        print("[STEP 1: PERCEPTION & INTENT MAPPING]")
        if explicit_tool_name and self.registry.get(explicit_tool_name):
            print(f"  Explicit Tool:    {explicit_tool_name}")
            return self.registry.get(explicit_tool_name)
        if explicit_tool_name:
            print(f"  Unknown tool {explicit_tool_name!r}; routing by intent instead.")
        tool = self.registry.get(self._llm_route_intent(user_query, budget)) or self.registry.get_default_tool()
        print(f"  Selected Tool:    {tool.name}")
        return tool

    def _client(self, budget: RunBudget) -> ArcGISClient:
        return ArcGISClient(self.transport, budget, self.registry.registered_urls())

    def today(self) -> date:
        """Today's Phoenix calendar date by the agent's clock."""
        return self.clock().astimezone(PHOENIX).date()

    def _resolve_date_window(self, run: "_Run") -> Optional[DateWindow]:
        window = parse_date_window(run.query, self.today())
        if window is None:
            return None
        if run.tool.date_filter is None:
            raise UnsupportedDateError(f"{run.tool.display_name} has no date field, so it cannot filter by date")
        print("\n[DATE FILTER]")
        print(f"  Requested dates:  {window.describe()}, Phoenix time, inclusive")
        print(f"  Applied as:       {run.tool.date_filter.predicate(window)}")
        return window

    def _check_coverage(self, run: "_Run") -> CoverageAssessment:
        print("\n[SOURCE COVERAGE]")
        try:
            metadata = run.client.fetch_metadata(run.tool)
            coverage = read_source_coverage(metadata, run.tool.time_extent_confirms_coverage)
        except (UpstreamError, BudgetExhausted) as unavailable:
            # Coverage is advisory: without metadata the run continues, unconfirmed.
            coverage = SourceCoverage(unavailable_reason=str(unavailable))
        assessment = assess_coverage(coverage, run.date_window)
        if coverage.unavailable_reason:
            span = "metadata unavailable"
        elif coverage.reported_from or coverage.reported_through:
            span = f"{coverage.reported_from or 'unknown'} through {coverage.reported_through or 'unknown'}"
        else:
            span = "not reported"
        print(f"  Reported span:     {span}")
        print(f"  Confirmed:         {'yes, the publisher establishes this span as coverage' if coverage.confirmed else 'no'}")
        if coverage.last_edit is not None:
            print(f"  Last edited:       {coverage.last_edit:%Y-%m-%d %H:%M} Phoenix time (not coverage)")
        print(f"  Assessment:        {assessment.status} — {assessment.summary}")
        return assessment

    @staticmethod
    def _with_coverage_note(run: "_Run", outcome: str, detail: str) -> str:
        if run.coverage is None or outcome not in (RunOutcome.SUCCESS, RunOutcome.NO_RESULTS):
            return detail
        note = detail
        if run.mode == AnswerMode.COUNT and outcome == RunOutcome.SUCCESS and run.coverage.unconfirmed_days:
            # An exact count of what the feed holds says nothing about records it lacks.
            note += (
                f" Coverage for {run.coverage.unconfirmed_days} is unconfirmed, "
                "so the true number for those dates may be higher."
            )
        elif outcome == RunOutcome.NO_RESULTS and run.coverage.unconfirmed_days:
            note += (
                f" Coverage for {run.coverage.unconfirmed_days} is unconfirmed, "
                "so this does not show that no such records exist."
            )
        return f"{note} {run.coverage.summary}"

    def _retrieve(self, run: "_Run") -> _Retrieval:
        """Return the run's records and outcome, or raise one of the expected failures."""
        print("\n[STEP 2: MULTI-POSSIBILITY REASONING & SCHEMA VALIDATION]")
        try:
            response = self._dispatch_with_guardrail(run)
        except ArcGISQueryError as server_rejection:
            response = self._dispatch_repair(run, server_rejection)

        if isinstance(response, ArcGISCountResponse):
            # Zero is a valid count, so a count is never broadened.
            scope = f" for {run.date_window.describe()}" if run.date_window is not None else ""
            return _Retrieval(
                response, RunOutcome.SUCCESS, f"The source reports {response.count} matching record(s){scope}."
            )
        if response.features:
            return _Retrieval(response, RunOutcome.SUCCESS, f"Retrieved {len(response.features)} record(s).")
        return self._relax_zero_results(run, response)

    def _dispatch_with_guardrail(self, run: "_Run") -> ArcGISResponse:
        """Initial extraction plus at most one guardrail correction, which must also pass."""
        try:
            args = self._llm_extract_parameters(run)
            return self._dispatch(run, args)
        except QueryContractError as rejection:
            print(f"  [GUARDRAIL REJECTED] {rejection}")
            print("  Requesting a corrected query against the verified schema...")
            corrected = self._llm_extract_parameters(
                run, error_feedback=self._guardrail_feedback(run.tool, rejection)
            )
            return self._dispatch(run, corrected)

    def _dispatch_repair(self, run: "_Run", server_rejection: ArcGISQueryError) -> ArcGISResponse:
        """One repair attempt after ArcGIS rejected the query; the repair must pass the guardrail."""
        print(f"  [QUERY ERROR] {server_rejection}")
        print("  [STEP 3b: AGENTIC SELF-CORRECTION LOOP]")
        repaired = self._llm_extract_parameters(run, error_feedback=str(server_rejection))
        return self._dispatch(run, repaired)

    def _relax_zero_results(self, run: "_Run", original: ArcGISResponse) -> _Retrieval:
        print("  [STEP 3c: 0 RECORDS RETURNED — EXPLORING ALTERNATIVE POSSIBILITIES]")
        scope = f" for {run.date_window.describe()}" if run.date_window is not None else ""
        none_found = self._none_found(run)
        feedback = (
            f"The previous WHERE clause '{original.request.filter_where}' returned 0 records{scope}. "
            f"{run.tool.zero_records_hint}"
        )
        try:
            relaxed_args = self._llm_extract_parameters(run, error_feedback=feedback)
            relaxed = self._dispatch(run, relaxed_args)
        except (QueryContractError, ArcGISQueryError, LLMUnavailableError, BudgetExhausted) as reason:
            # The original query was valid and matched nothing, so that empty result
            # stands. Upstream failures are not caught here: they end the run.
            print(f"  [NOTICE] Relaxation not completed ({reason}); keeping the original empty result.")
            return _Retrieval(
                original,
                RunOutcome.NO_RESULTS,
                f"{none_found}{scope}; relaxation not completed: {reason}.",
            )

        if relaxed.features:
            changes = _describe_broadening(original.request, relaxed.request) or ["no query argument changed"]
            print("  [NOTICE] The original query returned no records; showing results from a broader query.")
            for change in changes:
                print(f"    Changed {change}")
            if run.date_window is not None:
                print(f"    Kept dates: {run.date_window.describe()}")
            detail = (
                f"The original query returned no records{scope}. Showing {len(relaxed.features)} broader "
                f"result(s); changed {'; '.join(changes)}."
            )
            return _Retrieval(relaxed, RunOutcome.SUCCESS, detail, broadened_from=original.request)
        print("  [NOTICE] Relaxed query also returned 0 records.")
        return _Retrieval(
            original, RunOutcome.NO_RESULTS, f"{none_found}{scope} by the original or relaxed query."
        )

    @staticmethod
    def _none_found(run: "_Run") -> str:
        # "Found" implies the records would be there; without confirmed coverage the
        # wording stays with what the feed returned.
        if run.coverage is None or run.coverage.status == CoverageStatus.CONFIRMED:
            return "No matching records were found"
        return "The feed returned no matching records"

    def _dispatch(self, run: "_Run", args: BaseModel) -> Union[ArcGISResponse, ArcGISCountResponse]:
        if run.mode == AnswerMode.COUNT:
            return self._dispatch_count(run, args)
        response = run.client.fetch(run.tool, args, run.date_window)
        request = response.request
        print("\n[STEP 3: VALIDATED TOOL EXECUTION]")
        print(f"  Endpoint:            {request.endpoint}")
        print(f"  where:               {request.where}")
        print(f"  out_fields:          {','.join(request.out_fields)}")
        print(f"  result_record_count: {request.result_record_count}")
        print(f"  order_by_fields:     {', '.join(request.order_by_fields)}")
        print(f"  HTTP Status:         {response.status_code}")
        print(f"  Records Returned:    {len(response.features)}")
        return response

    @staticmethod
    def _dispatch_count(run: "_Run", args: BaseModel) -> ArcGISCountResponse:
        response = run.client.count(run.tool, args, run.date_window)
        print("\n[STEP 3: VALIDATED COUNT EXECUTION]")
        print(f"  Endpoint:            {response.request.endpoint}")
        print(f"  where:               {response.request.where}")
        print("  returnCountOnly:     true (no fields, sort, or record limit sent)")
        print(f"  HTTP Status:         {response.status_code}")
        print(f"  Count Reported:      {response.count}")
        return response

    @staticmethod
    def _guardrail_feedback(tool: BaseMunicipalTool, rejection: QueryContractError) -> str:
        return (
            f"The query was rejected before dispatch: {rejection}. "
            f"Use only these fields in where and out_fields: {sorted(tool.output_fields)}. "
            f"Sort only by: {sorted(tool.sortable_fields)}."
        )

    @staticmethod
    def _print_outcome(
        run: "_Run", response: Optional[Union[ArcGISResponse, ArcGISCountResponse]], outcome: str, detail: str
    ) -> None:
        print("\n[RUN OUTCOME]")
        print(f"  Outcome:          {outcome}")
        print(f"  Detail:           {detail}")
        if run.date_window is not None:
            print(f"  Dates:            {run.date_window.describe()}, {run.tool.date_filter.label}")
        if run.coverage is not None:
            print(f"  Coverage:         {run.coverage.status}")
        print(f"  LLM calls:        {run.budget.llm_calls} of {run.budget.max_llm_calls}")
        print(f"  ArcGIS requests:  {run.budget.arcgis_requests} of {run.budget.max_arcgis_requests}")
        if isinstance(response, ArcGISCountResponse):
            print(
                f"  Provenance:       count of {response.count} from {run.tool.endpoint} "
                f"(HTTP {response.status_code}, returnCountOnly)."
            )
        elif response is not None:
            print(
                f"  Provenance:       {len(response.features)} record(s) from {run.tool.endpoint} "
                f"(HTTP {response.status_code}), limited to the requested fields."
            )
        print("\n" + "=" * 80)
        print(f"  AGENT RUN FINISHED: {outcome}")
        print("=" * 80 + "\n")


# ==============================================================================
# Aliases & CLI Entrypoint
# ==============================================================================
TempeSenseAgent = MunicipalAgent


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the TempeSense Autonomous Civic Agent."
    )
    parser.add_argument(
        "--query",
        type=str,
        default="Retrieve the five most recent general offenses reported in the downtown sector.",
        help="Natural language civic query.",
    )
    parser.add_argument(
        "--tool",
        type=str,
        default=None,
        help="Explicit tool name to bypass dynamic intent routing (e.g. query_tempe_street_closures).",
    )
    args = parser.parse_args()

    try:
        agent = TempeSenseAgent()
    except ValueError as exc:
        print(f"[CONFIGURATION ERROR] {exc}", file=sys.stderr)
        return 2
    result = agent.run(args.query, explicit_tool_name=args.tool)
    return 0 if result["outcome"] in (RunOutcome.SUCCESS, RunOutcome.NO_RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
