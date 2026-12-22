"""
Evaluate a validated ArcGIS WHERE clause against one synthetic record.

Only clauses that pass the agent's own validator are evaluated, so this follows
the same grammar (see run_municipal_agent._WhereParser). Semantics assumed for
Tempe's hosted layers, and stated here because scoring depends on them:

- String comparisons and LIKE are case-insensitive; '%' and '_' are wildcards.
- Date fields hold epoch milliseconds; TIMESTAMP literals are UTC.
- SQL three-valued logic: any comparison with NULL is unknown, and a record
  matches only when the whole clause is true.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Iterable, List, Mapping, Optional, Set

from run_municipal_agent import _tokenize_where, _WhereToken, normalize_where_clause

Record = Mapping[str, Any]


def matching_ids(where: str, records: Iterable[Record], fields: Set[str], id_field: str) -> Set[str]:
    """The id_field values of the records the clause selects; raises QueryContractError if it is invalid."""
    canonical = normalize_where_clause(where, fields)
    return {record[id_field] for record in records if matches(canonical, record)}


def matches(canonical_where: str, record: Record) -> bool:
    evaluator = _Evaluator(_tokenize_where(canonical_where), record)
    return evaluator.evaluate() is True


class _Evaluator:
    def __init__(self, tokens: List[_WhereToken], record: Record) -> None:
        self._tokens = tokens
        self._record = record
        self._index = 0

    def evaluate(self) -> Optional[bool]:
        return self._expression()

    def _peek(self) -> Optional[_WhereToken]:
        return self._tokens[self._index] if self._index < len(self._tokens) else None

    def _next(self) -> _WhereToken:
        token = self._tokens[self._index]
        self._index += 1
        return token

    def _accept(self, text: str) -> bool:
        token = self._peek()
        if token is not None and token.kind in ("keyword", "punctuation") and token.text == text:
            self._index += 1
            return True
        return False

    def _expression(self) -> Optional[bool]:
        value = self._conjunction()
        while self._accept("OR"):
            value = _or(value, self._conjunction())
        return value

    def _conjunction(self) -> Optional[bool]:
        value = self._negation()
        while self._accept("AND"):
            value = _and(value, self._negation())
        return value

    def _negation(self) -> Optional[bool]:
        if self._accept("NOT"):
            value = self._negation()
            return None if value is None else not value
        if self._accept("("):
            value = self._expression()
            self._accept(")")
            return value
        return self._predicate()

    def _predicate(self) -> Optional[bool]:
        subject = self._next()
        if subject.kind == "number":  # The validated tautology 1 = 1.
            self._next()
            self._next()
            return True
        actual = self._record.get(subject.text)
        negated = self._accept("NOT")
        if self._accept("LIKE"):
            result = _like(actual, self._literal())
        elif self._accept("IN"):
            self._accept("(")
            options = [self._literal()]
            while self._accept(","):
                options.append(self._literal())
            self._accept(")")
            comparisons = [_compare(actual, "=", option) for option in options]
            result = True if True in comparisons else (None if None in comparisons else False)
        elif self._accept("BETWEEN"):
            low = self._literal()
            self._accept("AND")
            high = self._literal()
            result = _and(_compare(actual, ">=", low), _compare(actual, "<=", high))
        elif self._accept("IS"):
            is_not = self._accept("NOT")
            self._accept("NULL")
            return (actual is not None) if is_not else (actual is None)
        else:
            operator = self._next().text
            return _compare(actual, operator, self._literal())
        if negated:
            return None if result is None else not result
        return result

    def _literal(self) -> Any:
        token = self._next()
        if token.kind == "keyword":  # TIMESTAMP 'YYYY-MM-DD HH:MM:SS', in UTC.
            text = self._next().text[1:-1]
            moment = datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            return int(moment.timestamp() * 1000)
        if token.kind == "string":
            return token.text[1:-1].replace("''", "'")
        return float(token.text) if "." in token.text else int(token.text)


def _and(left: Optional[bool], right: Optional[bool]) -> Optional[bool]:
    if left is False or right is False:
        return False
    return None if left is None or right is None else True


def _or(left: Optional[bool], right: Optional[bool]) -> Optional[bool]:
    if left is True or right is True:
        return True
    return None if left is None or right is None else False


def _compare(actual: Any, operator: str, literal: Any) -> Optional[bool]:
    if actual is None:
        return None
    if isinstance(actual, str) or isinstance(literal, str):
        actual, literal = str(actual).casefold(), str(literal).casefold()
    elif isinstance(actual, bool):
        return None
    operator = "<>" if operator == "!=" else operator
    return {
        "=": actual == literal,
        "<>": actual != literal,
        "<": actual < literal,
        "<=": actual <= literal,
        ">": actual > literal,
        ">=": actual >= literal,
    }[operator]


def _like(actual: Any, pattern: str) -> Optional[bool]:
    if actual is None:
        return None
    regex = "".join(".*" if c == "%" else "." if c == "_" else re.escape(c) for c in pattern)
    return re.fullmatch(regex, str(actual), flags=re.IGNORECASE | re.DOTALL) is not None
