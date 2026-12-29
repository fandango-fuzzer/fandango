"""
The number of strings of a given length a grammar node derives.

A field whose length a constraint fixes is built by the cardinality resolvers, which choose
among the alternatives of its rule that can have that length. A uniform choice among them is
biased when one alternative is a literal and another a repetition of bytes: for png25's
`<row_pixels> ::= b'\\x00\\x00' | <byte>{2,8}`, it makes the literal as likely as all 65,536
two-byte rows together; with the bounded number of draws per alternative it was chosen for
three rows in four, and half of the greyscale images had two all-zero rows. Both
alternatives derive `b'\\x00\\x00'`, so the literal is not a class of its own: inference
already leaves this choice unsplit because its alternatives overlap.

With count weighting, an alternative is chosen with probability proportional to the number of
strings of the required length it derives (counted over derivations, as in uniform random
generation from a grammar; Hickey and Cohen 1983, McKenzie 1997). Inside a class, a field of
fixed length is then drawn uniformly over its values rather than over the ways the grammar
writes them. Choices between categories are not affected: those are split into classes before
any field is built.

Counts are exact for literals, single-character patterns, concatenations, repetitions and
alternatives; any other node (a multi-character regular expression, recursion) makes the
count unknown, and the resolvers then keep the uniform choice.

Key entry points:
    count_strings(grammar, node, length, as_bytes) -> int | None
    weighted_index(weights)                        -> int
"""

from __future__ import annotations

import importlib
import random
from typing import Any

from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.concatenation import Concatenation
from fandango.language.grammar.nodes.node import Node
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.repetition import Repetition
from fandango.language.grammar.nodes.terminal import TerminalNode
from fandango.language.tree_value import TreeValueType

# Python's own modules for regular expressions have no types.
_regex_constants: Any = importlib.import_module("re._constants")
_regex_parser: Any = importlib.import_module("re._parser")

# Longest length counted; longer fields keep the uniform choice.
MAX_COUNTED_LENGTH = 256


def count_strings(
    grammar: Grammar, node: Node, length: int, as_bytes: bool
) -> int | None:
    """Derivations of `node` whose string has `length` bytes (or characters), or None."""
    if length < 0 or length > MAX_COUNTED_LENGTH:
        return None
    key = (id(grammar), id(node), length, as_bytes)
    cached = _CACHE.get(key)
    # The cache keeps the grammar and the node alive, so their ids are not reused.
    if cached is None or cached[0] is not grammar or cached[1] is not node:
        table = _counts(grammar, node, length, as_bytes, {}, frozenset())
        cached = _CACHE[key] = (grammar, node, None if table is None else table[length])
    count: int | None = cached[2]
    return count


_CACHE: dict[tuple[Any, ...], tuple[Any, ...]] = {}


def weighted_index(weights: list[int]) -> int:
    """An index drawn with probability proportional to its (exact, integer) weight."""
    point = random.randrange(sum(weights))
    for index, weight in enumerate(weights):
        if point < weight:
            return index
        point -= weight
    return len(weights) - 1


def _single_character(pattern: str | bytes) -> bool:
    """Whether a regular expression is one character, character class or wildcard."""
    try:
        parsed = _regex_parser.parse(pattern)
    except Exception:
        return False
    return len(parsed) == 1 and parsed[0][0] in (
        _regex_constants.IN,
        _regex_constants.LITERAL,
        _regex_constants.ANY,
    )


def _terminal(node: TerminalNode, limit: int, as_bytes: bool) -> list[int] | None:
    table = [0] * (limit + 1)
    symbol = node.symbol
    value = symbol._value
    if value.is_type(TreeValueType.TRAILING_BITS_ONLY):
        return None  # a bit has no length in bytes or characters
    text = value.to_bytes() if value.is_type(TreeValueType.BYTES) else value.to_string()
    if not symbol.is_regex:
        size = len(text.encode()) if as_bytes and isinstance(text, str) else len(text)
        if size <= limit:
            table[size] = 1
        return table
    # A regular expression is counted only if it matches one character: try each byte.
    if not _single_character(text):
        return None
    if limit >= 1:
        table[1] = sum(
            symbol.check(bytes([code]) if as_bytes else chr(code)) == (True, 1)
            for code in range(256)
        )
    return table


def _convolve(a: list[int], b: list[int], limit: int) -> list[int]:
    result = [0] * (limit + 1)
    for i, x in enumerate(a):
        if x:
            for j in range(limit + 1 - i):
                if b[j]:
                    result[i + j] += x * b[j]
    return result


def _counts(
    grammar: Grammar,
    node: Node,
    limit: int,
    as_bytes: bool,
    memo: dict[Any, Any],
    stack: frozenset[Any],
) -> list[int] | None:
    """Counts of the derivations of `node` for every length up to `limit`."""
    key = id(node)
    if key in memo:
        known: list[Any] | None = memo[key]
        return known
    table: list[int] | None
    if isinstance(node, TerminalNode):
        table = _terminal(node, limit, as_bytes)
    elif isinstance(node, NonTerminalNode):
        symbol = node.symbol
        if (
            symbol in stack
            or symbol not in grammar.rules
            or symbol in grammar.generators
        ):
            return None
        table = _counts(
            grammar, grammar.rules[symbol], limit, as_bytes, memo, stack | {symbol}
        )
    elif isinstance(node, Alternative):
        table = [0] * (limit + 1)
        for alternative in node.alternatives:
            part: Any = _counts(grammar, alternative, limit, as_bytes, memo, stack)
            if part is None:
                return None
            table = [x + y for x, y in zip(table, part, strict=False)]
    elif isinstance(node, Repetition):
        element = _counts(grammar, node.node, limit, as_bytes, memo, stack)
        if element is None or element[0]:
            return None  # an element may be empty: unboundedly many derivations
        table = [0] * (limit + 1)
        power = [1] + [0] * limit  # derivations of k elements
        k = 0
        upper = node._max
        while (upper is None or k <= upper) and any(power):
            if k >= node.min:
                table = [x + y for x, y in zip(table, power, strict=False)]
            power = _convolve(power, element, limit)
            k += 1
    elif isinstance(node, Concatenation):
        table = [1] + [0] * limit
        for part in node.nodes:
            counts = _counts(grammar, part, limit, as_bytes, memo, stack)
            if counts is None:
                return None
            table = _convolve(table, counts, limit)
    else:
        return None
    memo[key] = table
    return table
