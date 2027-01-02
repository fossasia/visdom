#!/usr/bin/env python3

# Copyright 2017-present, The Visdom Authors
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""A small, injection-safe query language for filtering experiments.

The search layer lets a user filter experiments with a human-readable
expression such as::

    lr < 0.01 AND acc > 90
    status = finished AND (name contains resnet OR tag.owner = alice)

This module turns such a string into a **predicate tree** and evaluates it
against a plain ``dict`` describing one experiment. Because evaluation is a
pure Python walk over the tree — never ``eval``/``exec`` and never SQL — a
value like ``"1; DROP TABLE experiments"`` is just an ordinary string literal
that can never do anything but fail to match; there is no injection surface.

The grammar (lowest-to-highest precedence)::

    expr        := or_expr
    or_expr     := and_expr ( OR and_expr )*
    and_expr    := term ( AND term )*
    term        := "(" expr ")" | comparison
    comparison  := field OP value
    field       := IDENT | STRING
    OP          := "<" | "<=" | ">" | ">=" | "=" | "==" | "!=" | "contains"
    value       := NUMBER | STRING | BOOL | BAREWORD

``AND``/``OR``/``contains`` are case-insensitive keywords; ``true``/``false``
(unquoted) parse as booleans. Anything else on the value side is a string —
quote it (``"..."`` or ``'...'``) if it contains spaces or a reserved word.

A field name is quoted the same way when it is not a plain identifier, so a
metric logged as ``Train Loss`` or ``val/loss`` is reached with
``"Train Loss" < 0.5`` or, namespaced, ``"metric.val/loss" < 0.5``. The quotes
go around the whole name, namespace included.

Those keywords are reserved on the field-name side too, so a param, metric or
tag named exactly ``and``, ``or`` or ``contains`` cannot be written bare:
``contains = 7`` reads as an operator where a field name should be and is
rejected. Quote it, or query it through its namespaced key — ``param.and``,
``metric.contains``, ``tag.or`` — which is never mistaken for a keyword. Only
a whole token is reserved, so ordinary names like ``and_steps`` or
``containsX`` need nothing special.

Parsing is bounded at the point where text enters the module, so an
attacker-supplied query cannot turn into unbounded work once this is wired to
a search endpoint: :data:`MAX_QUERY_LENGTH` caps the source string and
:data:`MAX_QUERY_DEPTH` caps parenthesis nesting (which drives recursion
depth). Both overruns are ordinary :class:`QueryParseError` rejections, so the
caller reports them like any other malformed query rather than crashing.

The public surface is deliberately tiny: :func:`parse_query` (text → AST),
the :class:`Query` convenience wrapper, :func:`build_record` (Experiment →
queryable dict) with the :class:`ExperimentLike` shape it accepts,
:func:`latest_metric_values` (the one value per metric key that record holds),
and :class:`QueryParseError`.
"""

from __future__ import annotations

import re
from typing import (
    Any,
    Callable,
    Iterable,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Protocol,
    Sequence,
)

__all__ = [
    "QueryParseError",
    "parse_query",
    "Query",
    "build_record",
    "ExperimentLike",
    "latest_metric_values",
    "MAX_QUERY_LENGTH",
    "MAX_QUERY_DEPTH",
    "Node",
    "And",
    "Or",
    "Comparison",
]

#: Longest query string accepted, in characters. Far above any hand-written
#: filter, low enough that tokenising a hostile request stays cheap.
MAX_QUERY_LENGTH = 4096

#: Deepest parenthesis nesting accepted. Each level costs interpreter stack
#: frames, so this keeps a pathological query a 400 instead of a RecursionError.
MAX_QUERY_DEPTH = 32

_COMPARISON_OPS = ("<", "<=", ">", ">=", "=", "!=", "contains")

_ORDER_OPS: dict[str, Callable[[Any, Any], bool]] = {
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
}

_MISSING = object()


class QueryParseError(ValueError):
    """Raised when a query string is malformed and cannot be parsed."""


class Token(NamedTuple):
    """A single lexical token: its kind, parsed value, and source position."""

    kind: str
    value: Any
    pos: int


_TOKEN_RE = re.compile(
    r"""
      (?P<WS>\s+)
    | (?P<NUMBER>-?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?)
    | (?P<STRING>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
    | (?P<OP><=|>=|!=|==|<|>|=)
    | (?P<LPAREN>\()
    | (?P<RPAREN>\))
    | (?P<IDENT>[A-Za-z_][A-Za-z0-9_.]*)
    """,
    re.VERBOSE,
)

_STRING_ESCAPES = {'\\"': '"', "\\'": "'", "\\\\": "\\", "\\n": "\n", "\\t": "\t"}


def _unescape(raw: str) -> str:
    """Strip the surrounding quotes from a STRING token and unescape it."""
    body = raw[1:-1]
    return re.sub(r"\\[\"'\\nt]", lambda m: _STRING_ESCAPES[m.group(0)], body)


def _number(raw: str) -> Any:
    """Parse a NUMBER token as ``int`` when it has no fractional/exponent part."""
    if "." in raw or "e" in raw or "E" in raw:
        return float(raw)
    return int(raw)


def tokenize(text: str) -> List[Token]:
    """Split ``text`` into tokens, raising :class:`QueryParseError` on garbage.

    Keywords are recognised here so the parser sees dedicated ``AND``/``OR``
    tokens and a normalised ``contains`` operator, and never has to special-case
    identifiers by spelling.

    This is where untrusted text first enters the module, so the
    :data:`MAX_QUERY_LENGTH` cap is enforced here — before any scanning — and
    every later stage works on a bounded token list.
    """
    if len(text) > MAX_QUERY_LENGTH:
        raise QueryParseError(
            "query is {0} characters, over the {1} character limit".format(
                len(text), MAX_QUERY_LENGTH
            )
        )
    tokens: List[Token] = []
    pos = 0
    length = len(text)
    while pos < length:
        match = _TOKEN_RE.match(text, pos)
        if match is None:
            raise QueryParseError(
                "unexpected character {0!r} at position {1}".format(text[pos], pos)
            )
        pos = match.end()
        kind = match.lastgroup
        raw = match.group()
        if kind == "WS":
            continue
        if kind == "NUMBER":
            tokens.append(Token("NUMBER", _number(raw), match.start()))
        elif kind == "STRING":
            tokens.append(Token("STRING", _unescape(raw), match.start()))
        elif kind == "OP":
            tokens.append(Token("OP", "=" if raw == "==" else raw, match.start()))
        elif kind == "LPAREN":
            tokens.append(Token("LPAREN", raw, match.start()))
        elif kind == "RPAREN":
            tokens.append(Token("RPAREN", raw, match.start()))
        else:
            upper = raw.upper()
            if upper == "AND":
                tokens.append(Token("AND", raw, match.start()))
            elif upper == "OR":
                tokens.append(Token("OR", raw, match.start()))
            elif raw.lower() == "contains":
                tokens.append(Token("OP", "contains", match.start()))
            else:
                tokens.append(Token("IDENT", raw, match.start()))
    return tokens


class Node:
    """Base class for a node in the predicate tree."""

    def matches(self, record: dict) -> bool:
        raise NotImplementedError


class And(Node):
    """Logical AND: matches when *every* child matches."""

    def __init__(self, children: List[Node]):
        self.children = children

    def matches(self, record: dict) -> bool:
        return all(child.matches(record) for child in self.children)

    def __repr__(self) -> str:
        return "And({0!r})".format(self.children)


class Or(Node):
    """Logical OR: matches when *any* child matches."""

    def __init__(self, children: List[Node]):
        self.children = children

    def matches(self, record: dict) -> bool:
        return any(child.matches(record) for child in self.children)

    def __repr__(self) -> str:
        return "Or({0!r})".format(self.children)


class Comparison(Node):
    """A single ``key OP value`` leaf, evaluated against a record dict."""

    def __init__(self, key: str, op: str, value: Any):
        if op not in _COMPARISON_OPS:
            raise QueryParseError("unknown operator {0!r}".format(op))
        self.key = key
        self.op = op
        self.value = value

    def matches(self, record: dict) -> bool:
        actual = lookup_field(record, self.key, _MISSING)
        if actual is _MISSING:
            return False
        return _compare(actual, self.op, self.value)

    def __repr__(self) -> str:
        return "Comparison({0!r}, {1!r}, {2!r})".format(self.key, self.op, self.value)


class _Parser:
    """Turns a token stream into a :class:`Node` tree by recursive descent."""

    def __init__(self, tokens: List[Token]):
        self._tokens = tokens
        self._index = 0
        self._depth = 0

    def parse(self) -> Node:
        if not self._tokens:
            raise QueryParseError("empty query")
        node = self._parse_or()
        if not self._at_end():
            token = self._peek()
            raise QueryParseError(
                "unexpected {0!r} at position {1}".format(token.value, token.pos)
            )
        return node

    def _parse_or(self) -> Node:
        children = [self._parse_and()]
        while self._match("OR"):
            children.append(self._parse_and())
        return children[0] if len(children) == 1 else Or(children)

    def _parse_and(self) -> Node:
        children = [self._parse_term()]
        while self._match("AND"):
            children.append(self._parse_term())
        return children[0] if len(children) == 1 else And(children)

    def _parse_term(self) -> Node:
        if self._match("LPAREN"):
            self._depth += 1
            if self._depth > MAX_QUERY_DEPTH:
                raise QueryParseError(
                    "query nests parentheses more than {0} levels deep".format(
                        MAX_QUERY_DEPTH
                    )
                )
            try:
                node = self._parse_or()
                self._expect("RPAREN")
            finally:
                self._depth -= 1
            return node
        return self._parse_comparison()

    def _parse_comparison(self) -> Node:
        key = self._parse_field()
        op_token = self._expect("OP", what="a comparison operator")
        value = self._parse_value()
        return Comparison(key, op_token.value, value)

    def _parse_field(self) -> str:
        """Read a field name: bare, or quoted when it is not an identifier.

        Nothing restricts what a param, metric or tag may be called, so a name
        such as ``Train Loss`` or ``val/loss`` can only be spelled quoted.
        """
        token = self._peek()
        if token is not None and token.kind == "STRING":
            return self._advance().value
        return self._expect("IDENT", what="a field name").value

    def _parse_value(self) -> Any:
        token = self._peek()
        if token is None:
            raise QueryParseError("expected a value but reached end of query")
        if token.kind in ("NUMBER", "STRING"):
            self._advance()
            return token.value
        if token.kind == "IDENT":
            self._advance()
            lowered = token.value.lower()
            if lowered == "true":
                return True
            if lowered == "false":
                return False
            return token.value
        raise QueryParseError(
            "expected a value but found {0!r} at position {1}".format(
                token.value, token.pos
            )
        )

    def _peek(self) -> Optional[Token]:
        if self._index < len(self._tokens):
            return self._tokens[self._index]
        return None

    def _advance(self) -> Token:
        token = self._tokens[self._index]
        self._index += 1
        return token

    def _at_end(self) -> bool:
        return self._index >= len(self._tokens)

    def _match(self, kind: str) -> bool:
        token = self._peek()
        if token is not None and token.kind == kind:
            self._advance()
            return True
        return False

    def _expect(self, kind: str, what: Optional[str] = None) -> Token:
        token = self._peek()
        if token is None:
            raise QueryParseError(
                "expected {0} but reached end of query".format(what or kind)
            )
        if token.kind != kind:
            raise QueryParseError(
                "expected {0} but found {1!r} at position {2}".format(
                    what or kind, token.value, token.pos
                )
            )
        return self._advance()


def parse_query(text: str) -> Node:
    """Parse ``text`` into a predicate :class:`Node`.

    Raises :class:`QueryParseError` for an empty or malformed query, and for one
    that exceeds :data:`MAX_QUERY_LENGTH` or :data:`MAX_QUERY_DEPTH`.
    """
    return _Parser(tokenize(text)).parse()


_NAMESPACES = ("param.", "metric.", "tag.")


def _walk(value: Any, path: str) -> Any:
    """Follow the dotted ``path`` into nested dicts, or return ``_MISSING``."""
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return _MISSING
        value = value[part]
    return value


def _walk_prefixed(record: dict, key: str, names: list) -> Any:
    """Walk the rest of ``key`` from the longest of ``names`` it starts with."""
    for name in sorted(names, key=len, reverse=True):
        value = _walk(record[name], key[len(name) + 1 :])
        if value is not _MISSING:
            return value
    return _MISSING


def lookup_field(record: dict, key: str, default: Any = None) -> Any:
    """Resolve ``key`` in ``record``: exact key first, then into nested dicts.

    A name in the record can have dots itself, as ``param.optimizer`` does, so
    if walking ``key`` part by part finds nothing, the names it starts with are
    tried, longest first. A namespaced key such as ``param.optimizer.lr`` is
    only read from the namespaced names, so a param that is itself called
    ``param`` cannot answer for it.
    """
    if not isinstance(record, dict):
        return default
    if key in record:
        return record[key]
    names = [n for n in record if isinstance(n, str) and key.startswith(n + ".")]
    if key.startswith(_NAMESPACES):
        names = [n for n in names if n.startswith(_NAMESPACES)]
        value = _MISSING
    else:
        value = _walk(record, key)
    if value is _MISSING:
        value = _walk_prefixed(record, key, names)
    return default if value is _MISSING else value


def _to_number(value: Any) -> Optional[int | float]:
    """Coerce ``value`` to a number for comparison, or ``None``.

    ``bool`` is intentionally not treated as a number so that ``amp = 1`` does
    not silently match a boolean ``True``; booleans compare via :func:`_to_bool`.

    A value that is already a number is returned unchanged rather than cast to
    ``float``. JSON puts no bound on integer length, so a param can hold an
    integer far too wide for a float — and ``float()`` does not saturate on one
    of those, it raises ``OverflowError``. Since nothing between here and the
    request catches it, that turns a comparison against such a value into a 500
    for the whole search. :func:`~visdom.experiments.store._is_number` already
    guards the sort path against exactly this; the filter path is the other
    half of it.

    Keeping the integer also keeps the comparison exact. Casting to ``float``
    rounds anything past 53 bits of mantissa, which made two genuinely
    different values compare equal — ``steps = 100000000000000000001`` matched
    a run that logged ``100000000000000000000``. Python compares ``int``
    against ``float`` without routing either through the other's precision, so
    the values now answer for themselves.

    Only a string still needs converting. One spelling an integer is read with
    ``int`` first, so a stored ``"100000000000000000001"`` keeps the same digits
    a literal of that value does. Anything else falls back to ``float``, which
    cannot raise the same way: it saturates an over-large *string* to ``inf``,
    and that includes a digit string longer than ``int`` will parse.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _to_bool(value: Any) -> Optional[bool]:
    """Coerce ``value`` to a bool for boolean comparison, or ``None``."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    return None


def _equals(actual: Any, expected: Any) -> bool:
    """Type-aware equality between a stored value and a query literal."""
    if isinstance(expected, bool):
        actual_bool = _to_bool(actual)
        return actual_bool is not None and actual_bool == expected
    if isinstance(expected, (int, float)):
        actual_number = _to_number(actual)
        return actual_number is not None and actual_number == expected
    return str(actual) == str(expected)


def _order(actual: Any, op: str, expected: Any) -> bool:
    """Apply an ordering operator, numerically when the literal is numeric.

    The literal is used as parsed, for the reason :func:`_to_number` gives: a
    query may carry an integer wider than a float, and casting it would raise
    ``OverflowError`` rather than saturate. ``MAX_QUERY_LENGTH`` bounds how wide
    that is, so the comparison stays cheap.
    """
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        left = _to_number(actual)
        if left is None:
            return False
        right: Any = expected
    else:
        left = str(actual)
        right = str(expected)
    return _ORDER_OPS[op](left, right)


def _contains(actual: Any, expected: Any) -> bool:
    """Membership for collections, substring match for everything else."""
    if isinstance(actual, (list, tuple, set)):

        def matches(item):
            if (
                isinstance(item, str)
                and isinstance(expected, (int, float))
                and not isinstance(expected, bool)
            ):
                # Keep the original exact string matching for numeric literals.
                return item == str(expected)
            return _equals(item, expected)

        return any(matches(item) for item in actual)
    return str(expected) in str(actual)


def _compare(actual: Any, op: str, expected: Any) -> bool:
    """Dispatch a single comparison to the right type-aware helper."""
    if op == "contains":
        return _contains(actual, expected)
    if op == "=":
        return _equals(actual, expected)
    if op == "!=":
        return not _equals(actual, expected)
    return _order(actual, op, expected)


class Query:
    """A compiled query: parse once, then match/filter many records."""

    def __init__(self, text: str):
        self.text = text
        self.root = parse_query(text)

    def matches(self, record: dict) -> bool:
        """Return ``True`` if ``record`` satisfies the query."""
        return self.root.matches(record)

    def filter(self, records: Iterable[dict]) -> Iterator[dict]:
        """Yield the records from ``records`` that satisfy the query."""
        return (record for record in records if self.root.matches(record))

    def __repr__(self) -> str:
        return "Query({0!r})".format(self.text)


class _KeyValueLike(Protocol):
    """A named value: :class:`~visdom.experiments.models.Param`, ``Metric``, ``Tag``."""

    key: str
    value: Any


class ExperimentLike(Protocol):
    """The shape :func:`build_record` reads.

    Structural, so :class:`~visdom.experiments.models.Experiment` satisfies it
    without inheriting from or knowing about it, and :mod:`query` needs no import
    of :mod:`~visdom.experiments.models`. Anything experiment-shaped — including
    a test fake — is accepted.

    An implementation may additionally answer ``latest_metric_values()`` with
    ``{key: latest value}``, which :func:`latest_metric_values` prefers over
    walking :attr:`metrics`. It is deliberately not a member here: every member
    of a protocol is required of every implementation, and this one is an
    optimisation an experiment is free not to offer.
    """

    env_id: str
    name: str
    description: str
    status: str
    created_at: float
    finished_at: Optional[float]

    @property
    def params(self) -> Sequence[_KeyValueLike]: ...

    @property
    def metrics(self) -> Sequence[_KeyValueLike]: ...

    @property
    def tags(self) -> Sequence[_KeyValueLike]: ...


def latest_metric_values(experiment: ExperimentLike) -> dict:
    """Return ``{key: latest value}`` across ``experiment``'s metric series.

    Metrics are a time series, but every reader of one — a query record, a
    comparison, a hyper-parameter pane — wants a single value per key, and it
    is the newest. An experiment that keeps its observations in their stored
    form can answer that without building an object per observation, so it is
    asked first; one that only exposes :attr:`metrics` is answered by the walk
    back over the series this module has always done. The shortcut stays an
    optimisation that way, rather than becoming part of the shape
    :class:`ExperimentLike` requires.
    """
    answer = getattr(experiment, "latest_metric_values", None)
    if answer is not None:
        return answer()
    latest: dict[str, Any] = {}
    for metric in reversed(experiment.metrics):
        latest.setdefault(metric.key, metric.value)
    return latest


def build_record(experiment: ExperimentLike) -> dict:
    """Flatten an :class:`~visdom.experiments.models.Experiment` into a queryable dict.

    Each param, latest-metric value and tag is exposed twice on purpose: once
    under its bare name (``lr``, ``acc``, ``owner``) and once under a namespaced
    key (``param.lr``, ``metric.acc``, ``tag.owner``). The bare form keeps the
    common query readable, the namespaced form disambiguates when names collide.
    The duplication costs only this dict, which lives for the length of one
    query; the persisted shape is still :meth:`Experiment.to_dict`.

    Where a bare name is claimed more than once, first writer wins:
    built-ins (``name``, ``status`` …) > params > metrics > tags. The namespaced
    form always reaches the specific value regardless.
    """
    record: dict = {
        "env_id": experiment.env_id,
        "name": experiment.name,
        "description": experiment.description,
        "status": experiment.status,
        "created_at": experiment.created_at,
        "finished_at": experiment.finished_at,
    }
    for param in experiment.params:
        record.setdefault(param.key, param.value)
        record["param." + param.key] = param.value
    for key, value in latest_metric_values(experiment).items():
        record.setdefault(key, value)
        record["metric." + key] = value
    for tag in experiment.tags:
        record.setdefault(tag.key, tag.value)
        record["tag." + tag.key] = tag.value
    return record
