"""
Partial evaluation of constraints inside an inferred class.

Inference specializes singleton grammar choices, so inside a class some nonterminals derive a
single fixed value: in tga.fan's run-length classes `<row1_header>` is always `b'\x81'`. A
constraint that reads such a field is folded: every maximal subexpression whose nonterminals are
all fixed is evaluated once and replaced by its value. In the run-length 24-bit class

    len(bytes(<row1_pixels>)) == (1 if bytes(<row1_header>) else 2) * bytes(<depth>)[0] // 8

becomes `len(bytes(<row1_pixels>)) == 3`, which the planner fills constructively (CARDINALITY)
instead of leaving the coupling to residual search; a constraint that folds to a constant is
dropped (True) or makes its mode infeasible in the class (False), unless a field it reads can be
absent from an input: Fandango counts a constraint as satisfied on an input without one of its
fields, so such a constraint is kept as it is.

Values pinned by the mode itself propagate the same way: once `bytes(<pixel>) == b'\x00'` holds
in PNG's indexed-colour class, the folded `len(bytes(<pixel>)) == 1` is implied and dropped,
so `<pixel>` keeps a single constructive (DERIVED) constraint instead of an over-constrained
residual one. A pinned field exposes only the serialization its pinning equality fixes.

Lengths the mode pins propagate as well: once `len(bytes(<row1>)) == 6` holds (often itself a
folded coupling), `len(bytes(<row2>)) == len(bytes(<row1>))` becomes `len(bytes(<row2>)) == 6`.

Lengths fold too: `len(bytes(<x>))` of a singleton field whose every derivation has the same
byte length (a table written as a regex `[\x00-\xff]{768}`) is a constant, so a coupling
between that length and a flag elsewhere decides the class exactly instead of by chance.

With `cases`, a field with a few literal values folds case by case: a subexpression over it
(`is_directory(bytes(<attributes>))`, a helper the analysis cannot read) is evaluated on each
value the field derives and replaced by the result when all agree, as in the case analysis of
category-partition testing. A comparison of a field's length with a constant is decided by the
field's length range: `len(bytes(<payload>)) <= 0` cannot hold for a field of at least one
byte.

A quantified constraint over the number of children of each node of a symbol
(`forall <h> in <header>: len(<h>) == 2`, which a specification writes to leave an alternative
of `<header>` out) is decided where the class's rule for the symbol gives every node the same
number of children (`child_counts`).

Folding is exact. A field is fixed only if every derivation of the class grammar holds exactly
one occurrence of it with one possible value, a subexpression is replaced only by a plain
literal value it takes in every input of the class, and whatever does not fold keeps its
search, so the folded constraint holds on exactly the class's inputs that satisfy the original.
"""

from __future__ import annotations

import ast
import functools
import importlib
import itertools
import math
import operator
import random
from typing import Any, cast

from fandango.constraints.comparison import ComparisonConstraint
from fandango.constraints.constraint import Constraint
from fandango.constraints.expression import ExpressionConstraint
from fandango.constraints.failing_tree import Comparison
from fandango.constraints.forall import ForallConstraint
from fandango.evolution.algorithm.tablao.analyzer import Mode
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.concatenation import Concatenation
from fandango.language.grammar.nodes.node import Node
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.repetition import Repetition
from fandango.language.grammar.nodes.terminal import TerminalNode
from fandango.language.search import RuleSearch
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.tree import DerivationTree
from fandango.language.tree_value import TreeValueType

# Python's own parser of regular expressions has no types.
_regex_parser: Any = importlib.import_module("re._parser")

_LITERAL_TYPES = (bool, int, float, str, bytes, type(None))
# A field with at most this many literal values is folded case by case (`literal_values`), and
# a subexpression over several such fields when their combinations are at most this many.
_MAX_CASES = 8
_COMPARE = {
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    ">": operator.gt,
    "<=": operator.le,
    ">=": operator.ge,
}


def _fixed_node(grammar: Grammar, node: Node, fixed: set[NonTerminal]) -> bool:
    """Whether `node` derives exactly one string, given the symbols already known fixed."""
    if isinstance(node, TerminalNode):
        return not node.symbol.is_regex
    if isinstance(node, NonTerminalNode):
        return node.symbol in fixed
    if isinstance(node, Alternative):
        return len(node.alternatives) == 1 and _fixed_node(
            grammar, node.alternatives[0], fixed
        )
    if isinstance(node, Repetition):
        return (
            node._max is not None
            and node.min == node._max
            and _fixed_node(grammar, node.node, fixed)
        )
    children = node.children()
    return bool(children) and all(
        _fixed_node(grammar, child, fixed) for child in children
    )


def _min_occurrences(grammar: Grammar, start: NonTerminal) -> dict[NonTerminal, float]:
    """Lower bound on how often each nonterminal occurs in one derivation of `start`."""
    from fandango.evolution.algorithm.tablao.inference import _generator_sources
    from fandango.evolution.algorithm.tablao.reach import graph

    kept = graph(grammar).least
    if start in kept:
        return dict(kept[start])
    memo: dict[NonTerminal, dict[NonTerminal, float]] = {}

    def node_profile(node: Node, stack: frozenset[Any]) -> dict[NonTerminal, float]:
        if isinstance(node, NonTerminalNode):
            profile = {node.symbol: 1.0}
            for inner, count in symbol_profile(node.symbol, stack).items():
                profile[inner] = profile.get(inner, 0.0) + count
            return profile
        if isinstance(node, Alternative):
            options = [
                node_profile(alternative, stack) for alternative in node.alternatives
            ]
            common = (
                set.intersection(*(set(option) for option in options))
                if options
                else set()
            )
            return {
                symbol: min(option[symbol] for option in options) for symbol in common
            }
        if isinstance(node, Repetition):
            return {
                symbol: count * node.min
                for symbol, count in node_profile(node.node, stack).items()
                if node.min > 0
            }
        profile = {}
        for child in node.children():
            for symbol, count in node_profile(child, stack).items():
                profile[symbol] = profile.get(symbol, 0.0) + count
        return profile

    def symbol_profile(
        symbol: NonTerminal, stack: frozenset[Any]
    ) -> dict[NonTerminal, float]:
        if symbol not in grammar.rules or symbol in stack:
            return {}  # recursion: a lower bound of zero further occurrences is sound
        if symbol not in memo:
            inner = stack | {symbol}
            profile = node_profile(grammar.rules[symbol], inner)
            # Generator sources are derived alongside the symbol (as in the upper bound).
            for source in _generator_sources(grammar, symbol):
                if source in inner:
                    continue
                profile[source] = profile.get(source, 0.0) + 1.0
                for nested, count in symbol_profile(source, inner).items():
                    profile[nested] = profile.get(nested, 0.0) + count
            memo[symbol] = profile
        return memo[symbol]

    kept[start] = {start: 1.0, **symbol_profile(start, frozenset())}
    return dict(kept[start])


@functools.cache
def regex_width(pattern: bytes | str) -> tuple[int, int]:
    """The least and most characters a regular expression matches (`getwidth`), kept per
    pattern: an ICC inference read the same patterns 24,000 times, a third of its time."""
    width: tuple[int, int] = _regex_parser.parse(pattern).getwidth()
    return width


def _node_byte_length(
    grammar: Grammar, node: Node, memo: dict[Any, Any], stack: frozenset[Any]
) -> int | None:
    """The byte length every derivation of `node` has, or None if it varies or is unknown."""
    if isinstance(node, TerminalNode):
        value = node.symbol._value
        if not value.is_type(TreeValueType.BYTES):
            return None
        if not node.symbol.is_regex:
            return len(value.to_bytes())
        try:
            low, high = regex_width(value.to_bytes())
        except Exception:
            return None
        return low if low == high else None
    if isinstance(node, NonTerminalNode):
        return _symbol_byte_length(grammar, node.symbol, memo, stack)
    if isinstance(node, Alternative):
        lengths = {
            _node_byte_length(grammar, a, memo, stack) for a in node.alternatives
        }
        return lengths.pop() if len(lengths) == 1 else None
    if isinstance(node, Repetition):
        if node._max is None or node.min != node._max:
            return None
        inner = _node_byte_length(grammar, node.node, memo, stack)
        return None if inner is None else inner * node.min
    children = node.children()
    if not children:
        return None
    total = 0
    for child in children:
        length = _node_byte_length(grammar, child, memo, stack)
        if length is None:
            return None
        total += length
    return total


def _symbol_byte_length(
    grammar: Grammar, symbol: NonTerminal, memo: dict[Any, Any], stack: frozenset[Any]
) -> int | None:
    if symbol not in grammar.rules or symbol in stack or symbol in grammar.generators:
        return None  # unknown, recursive, or computed by a `:=` generator
    if symbol not in memo:
        memo[symbol] = _node_byte_length(
            grammar, grammar.rules[symbol], memo, stack | {symbol}
        )
    length: int | None = memo[symbol]
    return length


def fixed_lengths(
    grammar: Grammar, singletons: set[NonTerminal]
) -> dict[NonTerminal, int]:
    """Singleton fields of a byte grammar whose every derivation has one byte length."""
    memo: dict[Any, Any] = {}
    lengths = {
        s: _symbol_byte_length(grammar, s, memo, frozenset()) for s in singletons
    }
    return {s: n for s, n in lengths.items() if n is not None}


def _node_literals(
    grammar: Grammar, node: Node, memo: dict[Any, Any], stack: frozenset[Any], most: int
) -> frozenset[Any] | None:
    """The strings `node` derives if they are at most `most` literals, else None."""
    if isinstance(node, TerminalNode):
        value = node.symbol._value
        if node.symbol.is_regex or value.is_type(TreeValueType.TRAILING_BITS_ONLY):
            return (
                None  # a regex, or bits that are not a string until joined with others
            )
        return frozenset(
            {
                value.to_bytes()
                if value.is_type(TreeValueType.BYTES)
                else value.to_string()
            }
        )
    if isinstance(node, NonTerminalNode):
        symbol = node.symbol
        if (
            symbol not in grammar.rules
            or symbol in stack
            or symbol in grammar.generators
        ):
            return None
        if symbol not in memo:
            memo[symbol] = _node_literals(
                grammar, grammar.rules[symbol], memo, stack | {symbol}, most
            )
        literals: frozenset[Any] | None = memo[symbol]
        return literals
    if isinstance(node, Alternative):
        values: set[Any] = set()
        for alternative in node.alternatives:
            inner = _node_literals(grammar, alternative, memo, stack, most)
            if inner is None or len(values | inner) > most:
                return None
            values |= inner
        return frozenset(values)
    if isinstance(node, Repetition):
        if node._max is None or node.min != node._max:
            return None
        parts = [node.node] * node.min
    else:
        parts = node.children()
    if not parts:
        return None
    values = {None}
    for part in parts:
        inner = _node_literals(grammar, part, memo, stack, most)
        if inner is None or len(values) * len(inner) > most:
            return None
        values = {
            value if prefix is None else _join(prefix, value)
            for prefix in values
            for value in inner
        }
        if None in values:
            return None
    return frozenset(values)


def _join(prefix: bytes | str, value: bytes | str) -> bytes | str | None:
    return prefix + value if type(prefix) is type(value) else None  # type: ignore[operator]


def literal_values(
    grammar: Grammar, singletons: set[NonTerminal], most: int
) -> dict[NonTerminal, list[Any]]:
    """Singleton fields that derive at most `most` literal strings (a directory's attribute
    field of four constants), with those strings. A subexpression that reads such a
    field folds when it takes one value on every one of them (`_Folder`), as in the case
    analysis of category-partition testing: an opaque helper (`is_directory(...)`) is then
    decided inside the class although it cannot be read."""
    memo: dict[Any, Any] = {}
    found = {}
    for symbol in singletons:
        if symbol not in grammar.rules or symbol in grammar.generators:
            continue
        values = _node_literals(
            grammar, grammar.rules[symbol], memo, frozenset({symbol}), most
        )
        # A field whose alternatives mix text and byte literals is not folded: its values
        # do not compare (and the field is not one category of like values).
        if (
            values is not None
            and len(values) >= 2
            and len({type(v) for v in values}) == 1
        ):
            found[symbol] = sorted(values)
    return found


def _singletons(grammar: Grammar, start: NonTerminal) -> set[NonTerminal]:
    """Nonterminals occurring exactly once in every derivation of `start`."""
    from fandango.evolution.algorithm.tablao.inference import _most

    most = {start: 1.0, **_most(grammar, start)}
    least = _min_occurrences(grammar, start)
    return {s for s, count in most.items() if count == 1.0 and least.get(s, 0.0) == 1.0}


def fixed_fields(
    grammar: Grammar, start: NonTerminal, singletons: set[NonTerminal] | None = None
) -> dict[NonTerminal, DerivationTree]:
    """Nonterminals with one occurrence and one value in every derivation, with that value.

    Symbols defined through a `:=` generator are excluded (their value is computed, not
    derived from their rule).
    """
    fixed: set[NonTerminal] = set()
    changed = True
    while changed:
        changed = False
        for symbol, node in grammar.rules.items():
            if symbol in fixed or symbol in grammar.generators:
                continue
            if _fixed_node(grammar, node, fixed):
                fixed.add(symbol)
                changed = True
    if singletons is None:
        singletons = _singletons(grammar, start)
    once = [s for s in fixed if s in singletons]
    if not once:
        return {}
    state = random.getstate()  # the fixed values do not depend on the draw
    try:
        return {symbol: grammar.fuzz(symbol, max_nodes=1) for symbol in once}
    finally:
        random.setstate(state)


class _Pinned:
    """A field's value as fixed by a pinning equality (`bytes(<x>) == b'...'`).

    Only that serialization is exposed (`bytes(...)` for a bytes value, `str(...)` for a
    string); any other use raises, so an expression reading anything else stays unfolded.
    """

    __slots__ = ("_value",)
    __hash__ = None  # type: ignore[assignment]

    def __init__(self, value: bytes | str) -> None:
        self._value = value

    def __bytes__(self) -> bytes:
        if isinstance(self._value, bytes):
            return self._value
        raise TypeError("pinned field has no bytes serialization here")

    def __str__(self) -> str:
        if isinstance(self._value, str):
            return self._value
        raise TypeError("pinned field has no string serialization here")

    def __eq__(self, other: object) -> bool:
        raise TypeError("a pinned field is not compared directly")

    def __getattr__(self, name: str) -> Any:
        raise TypeError(f"pinned field has no attribute {name!r} here")


_PIN_WRAPPERS = {"bytes": bytes, "str": str}


def _pin(
    constraint: Constraint, singletons: set[NonTerminal]
) -> tuple[NonTerminal, _Pinned] | None:
    """`(field, value)` if `constraint` is `bytes(<x>) == literal` (or `str(...)`) for a
    singleton field `<x>`."""
    if (
        not isinstance(constraint, ComparisonConstraint)
        or constraint._operator != Comparison.EQUAL
    ):
        return None
    sides = [
        (
            constraint._left,
            constraint._left_searches,
            constraint._right,
            constraint._right_searches,
        ),
        (
            constraint._right,
            constraint._right_searches,
            constraint._left,
            constraint._left_searches,
        ),
    ]
    for source, searches, other, other_searches in sides:
        if len(searches) != 1 or other_searches:
            continue
        ((name, search),) = searches.items()
        if type(search) is not RuleSearch or search.symbol not in singletons:
            continue
        try:
            call = ast.parse(source, mode="eval").body
            value = ast.literal_eval(other)
        except (SyntaxError, ValueError):
            continue
        if (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id in _PIN_WRAPPERS
            and len(call.args) == 1
            and not call.keywords
            and isinstance(call.args[0], ast.Name)
            and call.args[0].id == name
            and isinstance(value, _PIN_WRAPPERS[call.func.id])
        ):
            return search.symbol, _Pinned(value)
    return None


def _length_pin(
    constraint: Constraint, singletons: set[NonTerminal]
) -> tuple[NonTerminal, int] | None:
    """`(field, n)` if `constraint` is `len(bytes(<x>)) == n` for a singleton field `<x>`."""
    if (
        not isinstance(constraint, ComparisonConstraint)
        or constraint._operator != Comparison.EQUAL
    ):
        return None
    sides = [
        (
            constraint._left,
            constraint._left_searches,
            constraint._right,
            constraint._right_searches,
        ),
        (
            constraint._right,
            constraint._right_searches,
            constraint._left,
            constraint._left_searches,
        ),
    ]
    for source, searches, other, other_searches in sides:
        if len(searches) != 1 or other_searches:
            continue
        ((name, search),) = searches.items()
        if type(search) is not RuleSearch or search.symbol not in singletons:
            continue
        try:
            call = ast.parse(source, mode="eval").body
            value = ast.literal_eval(other)
        except (SyntaxError, ValueError):
            continue
        inner = (
            call.args[0] if isinstance(call, ast.Call) and len(call.args) == 1 else None
        )
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "len"
            and not call.keywords
            and isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Name)
            and inner.func.id == "bytes"
            and len(inner.args) == 1
            and not inner.keywords
            and isinstance(inner.args[0], ast.Name)
            and inner.args[0].id == name
        ):
            return search.symbol, value
    return None


def _byte_length(
    side: str | ast.expr, searches: dict[Any, Any], lengths: dict[NonTerminal, int]
) -> int | None:
    """The byte length every value of a comparison side has, if it is a concatenation of byte
    literals, `bytes(<x>)` of fixed-length fields and `.to_bytes(n, ...)` calls; else None."""
    node = ast.parse(side, mode="eval").body if isinstance(side, str) else side

    def length(n: ast.AST) -> int | None:
        if isinstance(n, ast.Constant) and isinstance(n.value, bytes):
            return len(n.value)
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
            a, b = length(n.left), length(n.right)
            return None if a is None or b is None else a + b
        if (
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == "bytes"
            and len(n.args) == 1
            and not n.keywords
            and isinstance(n.args[0], ast.Name)
        ):
            search = searches.get(n.args[0].id)
            if type(search) is RuleSearch:
                return lengths.get(search.symbol)
            return None
        if (
            isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "to_bytes"
            and n.args
            and isinstance(n.args[0], ast.Constant)
            and isinstance(n.args[0].value, int)
        ):
            return n.args[0].value
        return None

    return length(node)


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _literal(value: Any) -> bool:
    if isinstance(value, float) and not math.isfinite(value):
        return False  # `inf`/`nan` do not round-trip through source text
    return isinstance(value, _LITERAL_TYPES)


class _Folder(ast.NodeTransformer):
    """Replaces maximal subexpressions over fixed placeholders by their values, `len(bytes(x))`
    of a fixed-length field by its length, and a conditional expression whose test folded to a
    constant by the branch it takes."""

    def __init__(
        self,
        placeholders: set[str],
        fixed: set[str],
        env: dict[str, Any],
        lengths: dict[str, int] | None = None,
        cases: dict[str, list[Any]] | None = None,
    ) -> None:
        self._placeholders = placeholders
        self._fixed = fixed
        self._env = env
        self._lengths = lengths or {}
        # Placeholders of fields with a few literal values (`literal_values`), with them.
        self._cases = cases or {}
        self._made: set[int] = set()  # constants this folder produced

    def _evaluate_cases(self, node: ast.expr, names: list[str]) -> Any:
        """The value `node` takes on every combination of the literal values of `names`, if it
        is one value; a combination it cannot be evaluated on leaves it unfolded."""
        combinations = math.prod(len(self._cases[name]) for name in names)
        if combinations > _MAX_CASES:
            return _UNFOLDED
        code = compile(ast.Expression(body=node), "<fold>", "eval")
        values: list[Any] = []
        for combination in itertools.product(*(self._cases[name] for name in names)):
            try:
                value = eval(
                    code, {**self._env, **dict(zip(names, combination, strict=False))}
                )  # noqa: S307
            except Exception:
                return _UNFOLDED
            if not _literal(value) or (
                values and (type(value) is not type(values[0]) or value != values[0])
            ):
                return _UNFOLDED
            values.append(value)
        return values[0] if values else _UNFOLDED

    def _constant(self, value: Any, node: ast.AST) -> ast.Constant:
        constant = ast.copy_location(ast.Constant(value=value), node)
        self._made.add(id(constant))
        return constant

    def _evaluate(self, node: ast.expr) -> Any:
        try:
            value = eval(  # noqa: S307 -- the spec's own constraint expression
                compile(ast.Expression(body=node), "<fold>", "eval"), dict(self._env)
            )
        except Exception:
            return _UNFOLDED
        return value if _literal(value) else _UNFOLDED

    def _length_of(self, node: ast.AST) -> int | None:
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "len"
            and len(node.args) == 1
            and not node.keywords
            and isinstance(node.args[0], ast.Call)
            and isinstance(node.args[0].func, ast.Name)
            and node.args[0].func.id == "bytes"
            and len(node.args[0].args) == 1
            and not node.args[0].keywords
            and isinstance(node.args[0].args[0], ast.Name)
        ):
            return self._lengths.get(node.args[0].args[0].id)
        return None

    def visit(self, node: ast.AST) -> ast.AST:
        if not isinstance(node, ast.expr) or isinstance(
            node, (ast.Lambda, ast.Starred, ast.Constant)
        ):
            return self.generic_visit(node)
        length = self._length_of(node)
        if length is not None:
            return self._constant(length, node)
        used = _names(node) & self._placeholders
        if used and used <= self._fixed:
            value = self._evaluate(node)
            if value is not _UNFOLDED:
                return self._constant(value, node)
        elif used and used <= self._fixed | set(self._cases):
            value = self._evaluate_cases(node, sorted(used - self._fixed))
            if value is not _UNFOLDED:
                return self._constant(value, node)
        node = self.generic_visit(node)
        if isinstance(node, ast.IfExp) and isinstance(node.test, ast.Constant):
            return node.body if node.test.value else node.orelse
        if (
            not isinstance(node, ast.Constant)
            and not (_names(node) & self._placeholders)
            and any(id(n) in self._made for n in ast.walk(node))
        ):  # all its fields folded away (`768 == 768`)
            value = self._evaluate(cast(ast.expr, node))
            if value is not _UNFOLDED:
                return self._constant(value, node)
        return node


def _simplify_condition(body: ast.expr) -> ast.expr:
    """Drop constant operands of a top-level `and`/`or` (the constraint's truth value is all
    that is read there, so `x and True` may become `x`)."""
    while isinstance(body, ast.BoolOp):
        neutral = isinstance(
            body.op, ast.And
        )  # True is neutral in `and`, False in `or`
        values = []
        for value in body.values:
            if isinstance(value, ast.Constant):
                if bool(value.value) != neutral:
                    return ast.Constant(
                        value=not neutral
                    )  # decides the whole operation
                continue
            values.append(value)
        if not values:
            return ast.Constant(value=neutral)
        if len(values) == len(body.values):
            return body
        body = values[0] if len(values) == 1 else ast.BoolOp(op=body.op, values=values)
    return body


_AST_COMPARISON = {
    ast.Eq: Comparison.EQUAL,
    ast.NotEq: Comparison.NOT_EQUAL,
    ast.Lt: Comparison.LESS,
    ast.Gt: Comparison.GREATER,
    ast.LtE: Comparison.LESS_EQUAL,
    ast.GtE: Comparison.GREATER_EQUAL,
}


_UNFOLDED = object()


def _fold_source(
    source: str,
    searches: dict[Any, Any],
    fixed: dict[NonTerminal, Any],
    constraint: Constraint,
    condition: bool = False,
    lengths: dict[NonTerminal, int] | None = None,
    cases: dict[NonTerminal, list[Any]] | None = None,
) -> tuple[str | ast.expr, dict[Any, Any], Any]:
    """Fold one expression (`condition`: read only for its truth value).

    Returns (source, remaining searches, value): the source unchanged if nothing folded, the
    folded expression's AST otherwise, and its value when it folded to a constant.
    """
    bindings = {
        name: fixed[search.symbol]
        for name, search in searches.items()
        if type(search) is RuleSearch and search.symbol in fixed
    }
    # A field with a few literal values exposes each of them as its pinning would (`_Pinned`).
    options = {
        name: [_Pinned(value) for value in cases[search.symbol]]
        for name, search in searches.items()
        if cases
        and type(search) is RuleSearch
        and search.symbol in cases
        and search.symbol not in fixed
    }
    if not searches:
        # A side with no nonterminal at all (`'a'`, or a `1` left by an earlier pass).
        try:
            value = eval(  # noqa: S307 -- the spec's own constraint expression
                source, {**constraint.global_variables, **constraint.local_variables}
            )
        except Exception:
            return source, searches, _UNFOLDED
        return source, searches, value if _literal(value) else _UNFOLDED
    sized = {
        name: lengths[search.symbol]
        for name, search in searches.items()
        if lengths and type(search) is RuleSearch and search.symbol in lengths
    }
    if not bindings and not sized and not options:
        return source, searches, _UNFOLDED
    env = {**constraint.global_variables, **constraint.local_variables, **bindings}
    tree = ast.parse(source, mode="eval")
    folder = _Folder(set(searches), set(bindings), env, sized, options)
    body = cast(ast.expr, folder.visit(tree.body))
    if (
        isinstance(body, ast.expr)
        and not isinstance(body, ast.Constant)
        and not (_names(body) & set(searches))
    ):
        try:  # every field it read folded away
            value = eval(
                compile(ast.Expression(body=body), "<fold>", "eval"), dict(env)
            )  # noqa: S307
        except Exception:
            value = _UNFOLDED
        if value is not _UNFOLDED and _literal(value):
            body = ast.Constant(value=value)
    if condition:
        body = _simplify_condition(body)
    remaining = _names(body) & set(searches)
    if not remaining and isinstance(body, ast.Constant):
        return body, {}, body.value
    return body, {name: searches[name] for name in remaining}, _UNFOLDED


def _node_child_count(node: Node) -> int | None:
    """The number of children `node` gives a tree node in every derivation, or None."""
    if isinstance(node, (NonTerminalNode, TerminalNode)):
        return 1
    if isinstance(node, Alternative):
        counts = {_node_child_count(alternative) for alternative in node.alternatives}
        return counts.pop() if len(counts) == 1 else None
    if isinstance(node, Repetition):
        if (
            node.bounds_constraint is not None
            or node._max is None
            or node.min != node._max
        ):
            return None
        inner = _node_child_count(node.node)
        return None if inner is None else inner * node.min
    if isinstance(node, Concatenation):
        total = 0
        for child in node.children():
            count = _node_child_count(child)
            if count is None:
                return None
            total += count
        return total
    return None


def child_counts(grammar: Grammar) -> dict[NonTerminal, int]:
    """The nonterminals whose every node has the same number of children in `grammar`."""
    counts: dict[NonTerminal, int] = {}
    for symbol, rule in grammar.rules.items():
        if symbol in grammar.generators:
            continue  # its children are what its generator's output parses to
        count = _node_child_count(rule)
        if count is not None:
            counts[symbol] = count
    return counts


class _ChildCount(ast.NodeTransformer):
    """Replaces `len(x)` of the placeholders `names` by `count`."""

    def __init__(self, names: set[str], count: int) -> None:
        self._names = names
        self._count = count

    def visit_Call(self, node: ast.Call) -> ast.AST:
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "len"
            and len(node.args) == 1
            and not node.keywords
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id in self._names
        ):
            return ast.copy_location(ast.Constant(value=self._count), node)
        return self.generic_visit(node)


def _by_child_count(
    constraint: ForallConstraint, counts: dict[NonTerminal, int]
) -> bool | None:
    """Whether the statement of `forall <v> in <symbol>: ...` holds on every node of
    `<symbol>`, if it reads `<v>` through `len(<v>)` alone and every such node has the same
    number of children; None otherwise."""
    search, statement = constraint.search, constraint.statement
    if not isinstance(search, RuleSearch) or type(search) is not RuleSearch:
        return None
    if search.symbol not in counts:
        return None
    if isinstance(statement, ComparisonConstraint):
        sides = [
            (statement._left, statement._left_searches),
            (statement._right, statement._right_searches),
        ]
    elif isinstance(statement, ExpressionConstraint):
        sides = [(statement.expression, statement.searches)]
    else:
        return None
    bound = (
        constraint.bound
        if isinstance(constraint.bound, str)
        else constraint.bound.name()
    )
    env = {**statement.global_variables, **statement.local_variables}
    values = []
    for source, searches in sides:
        if any(
            not isinstance(found, RuleSearch)
            or type(found) is not RuleSearch
            or found.symbol.name() != bound
            for found in searches.values()
        ):
            return None
        body = _ChildCount(set(searches), counts[search.symbol]).visit(
            ast.parse(source, mode="eval").body
        )
        if _names(body) & set(searches):
            return None  # the node is read in another way as well
        try:
            values.append(
                eval(  # noqa: S307 -- the spec's own constraint expression
                    compile(
                        ast.fix_missing_locations(ast.Expression(body=body)),
                        "<fold>",
                        "eval",
                    ),
                    dict(env),
                )
            )
        except Exception:
            return None
    try:
        if isinstance(statement, ComparisonConstraint):
            return bool(_COMPARE[statement._operator.value](*values))
        return bool(values[0])
    except Exception:
        return None


def fold_constraint(
    constraint: Constraint,
    fixed: dict[NonTerminal, Any],
    lengths: dict[NonTerminal, int] | None = None,
    cases: dict[NonTerminal, list[Any]] | None = None,
    ranges: dict[NonTerminal, tuple[int, int | float]] | None = None,
    children: dict[NonTerminal, int] | None = None,
    present: set[NonTerminal] | None = None,
) -> Constraint | bool:
    """The constraint folded over the class's fixed fields (and, with `cases`, fields with a
    few literal values), or its truth value if constant. With `ranges`, a comparison of a
    field's length with a constant is decided when every length the field can have decides it
    alike. With `children` (`child_counts`), a quantified constraint over the number of
    children of a symbol's nodes is decided: True if it holds on every node, False if it fails
    on every node and the symbol is in `present`, the symbols every input holds."""
    if isinstance(constraint, ForallConstraint):
        holds = _by_child_count(constraint, children) if children else None
        if holds:
            return True
        search = constraint.search
        if (
            holds is False
            and present is not None
            and isinstance(search, RuleSearch)
            and search.symbol in present
        ):
            return False
        return constraint
    common = dict(
        local_variables=constraint.local_variables,
        global_variables=constraint.global_variables,
    )
    left: str | ast.expr
    right: str | ast.expr
    if isinstance(constraint, ExpressionConstraint):
        body, searches, value = _fold_source(
            constraint.expression,
            constraint.searches,
            fixed,
            constraint,
            condition=True,
            lengths=lengths,
            cases=cases,
        )
        if value is not _UNFOLDED:
            return bool(value)
        if isinstance(body, str):
            return constraint
        if (
            isinstance(body, ast.Compare)
            and len(body.ops) == 1
            and type(body.ops[0]) in _AST_COMPARISON
        ):
            # A folded conditional often leaves one comparison (`len(<data>) >= 1`): as a
            # comparison constraint the planner can fill it constructively.
            left, right = body.left, body.comparators[0]
            decided = _decided_by_range(
                _AST_COMPARISON[type(body.ops[0])], left, right, searches, ranges
            )
            if decided is not None:
                return decided
            return ComparisonConstraint(
                _AST_COMPARISON[type(body.ops[0])],
                ast.unparse(left),
                ast.unparse(right),
                left_searches={n: searches[n] for n in _names(left) & set(searches)},
                right_searches={n: searches[n] for n in _names(right) & set(searches)},
                **common,
            )
        return ExpressionConstraint(ast.unparse(body), searches=searches, **common)
    if isinstance(constraint, ComparisonConstraint):
        left, left_searches, left_value = _fold_source(
            constraint._left,
            constraint._left_searches,
            fixed,
            constraint,
            lengths=lengths,
            cases=cases,
        )
        right, right_searches, right_value = _fold_source(
            constraint._right,
            constraint._right_searches,
            fixed,
            constraint,
            lengths=lengths,
            cases=cases,
        )
        if left_value is not _UNFOLDED and right_value is not _UNFOLDED:
            try:
                return bool(
                    _COMPARE[constraint._operator.value](left_value, right_value)
                )
            except Exception:
                pass  # values that cannot be compared: not decided here
        if constraint._operator in (Comparison.EQUAL, Comparison.NOT_EQUAL):
            # Two byte strings of different, known lengths are never equal:
            # `b'' == b'\x01\x02' + bytes(<crc>) + ...` cannot hold whatever <crc> is.
            sizes = [
                _byte_length(side, searches, lengths or {})
                for side, searches in (
                    (left, constraint._left_searches),
                    (right, constraint._right_searches),
                )
            ]
            if None not in sizes and sizes[0] != sizes[1]:
                return constraint._operator == Comparison.NOT_EQUAL
        decided = _decided_by_range(
            constraint._operator,
            left,
            right,
            {**constraint._left_searches, **constraint._right_searches},
            ranges,
        )
        if decided is not None:
            return decided
        if isinstance(left, str) and isinstance(right, str):
            return constraint
        left = left if isinstance(left, str) else ast.unparse(left)
        right = right if isinstance(right, str) else ast.unparse(right)
        return ComparisonConstraint(
            constraint._operator,
            left,
            right,
            left_searches=left_searches,
            right_searches=right_searches,
            **common,
        )
    return constraint


def _length_field(side: str | ast.expr, searches: dict[Any, Any]) -> NonTerminal | None:
    """The field `<x>` if `side` is `len(bytes(<x>))` over a plain search."""
    node = ast.parse(side, mode="eval").body if isinstance(side, str) else side
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "len"
        and len(node.args) == 1
        and not node.keywords
        and isinstance(node.args[0], ast.Call)
        and isinstance(node.args[0].func, ast.Name)
        and node.args[0].func.id == "bytes"
        and len(node.args[0].args) == 1
        and not node.args[0].keywords
        and isinstance(node.args[0].args[0], ast.Name)
    ):
        search = searches.get(node.args[0].args[0].id)
        if type(search) is RuleSearch:
            return search.symbol
    return None


def _decided_by_range(
    operator_: Comparison,
    left: str | ast.expr,
    right: str | ast.expr,
    searches: dict[Any, Any],
    ranges: dict[NonTerminal, tuple[int, int | float]] | None,
) -> bool | None:
    """The truth value of `len(bytes(<x>)) op c` (either side) if it is the same for every
    byte length `<x>` can have (`len(bytes(<payload>)) <= 0` once a directory's attributes
    fold the bound to 0, with `<payload>` at least one byte long); else None."""
    if not ranges:
        return None
    for side, other, flipped in ((left, right, False), (right, left, True)):
        symbol = _length_field(side, searches)
        if symbol is None or symbol not in ranges:
            continue
        try:
            node = (
                ast.parse(other, mode="eval").body if isinstance(other, str) else other
            )
            bound = ast.literal_eval(node)
        except (SyntaxError, ValueError):
            continue
        if not isinstance(bound, int) or isinstance(bound, bool):
            continue
        low, high = ranges[symbol]
        compare = _COMPARE[operator_.value]
        if operator_ in (Comparison.EQUAL, Comparison.NOT_EQUAL):
            if bound < low or bound > high:
                return operator_ == Comparison.NOT_EQUAL
            continue
        results = {
            compare(bound, n) if flipped else compare(n, bound) for n in (low, high)
        }
        if len(results) == 1:
            decided: bool = results.pop()
            return decided
    return None


def _node_byte_range(
    grammar: Grammar, node: Node, memo: dict[Any, Any], stack: frozenset[Any]
) -> tuple[int, int | float] | None:
    """The least and most bytes a derivation of `node` has (None if it is not bytes)."""
    high: int | float
    if isinstance(node, TerminalNode):
        value = node.symbol._value
        if not value.is_type(TreeValueType.BYTES):
            return None
        if not node.symbol.is_regex:
            return len(value.to_bytes()), len(value.to_bytes())
        try:
            low, high = regex_width(value.to_bytes())
        except Exception:
            return None
        return low, (math.inf if high >= _regex_parser.MAXREPEAT else high)
    if isinstance(node, NonTerminalNode):
        symbol = node.symbol
        if symbol not in grammar.rules:
            return None
        if symbol in stack:
            return 0, math.inf  # recursion: no bound from this path
        if symbol not in memo:
            # A `:=` generator's value is still derived by the symbol's rule.
            memo[symbol] = _node_byte_range(
                grammar, grammar.rules[symbol], memo, stack | {symbol}
            )
        known: tuple[int, int | float] | None = memo[symbol]
        return known
    if isinstance(node, Alternative):
        found = [_node_byte_range(grammar, a, memo, stack) for a in node.alternatives]
        if not found or None in found:
            return None
        return min(r[0] for r in found), max(r[1] for r in found)  # type: ignore[index]
    if isinstance(node, Repetition):
        inner = _node_byte_range(grammar, node.node, memo, stack)
        if inner is None:
            return None
        most = math.inf if node._max is None else node._max
        return inner[0] * node.min, (0 if inner[1] == 0 else inner[1] * most)
    children = node.children()
    if not children:
        return None
    low, high = 0, 0.0
    for child in children:
        inner = _node_byte_range(grammar, child, memo, stack)
        if inner is None:
            return None
        low, high = low + inner[0], high + inner[1]
    return low, high


def byte_ranges(
    grammar: Grammar, singletons: set[NonTerminal]
) -> dict[NonTerminal, tuple[Any, ...]]:
    """The least and most bytes of each singleton field of a byte grammar."""
    memo: dict[Any, Any] = {}
    found = {}
    for symbol in singletons:
        if symbol in grammar.rules:
            bounds = _node_byte_range(
                grammar, grammar.rules[symbol], memo, frozenset({symbol})
            )
            if bounds is not None:
                found[symbol] = bounds
    return found


def _nullable(grammar: Grammar) -> set[NonTerminal]:
    """Nonterminals that may derive the empty string (unknown shapes count as nullable)."""

    def nullable_node(node: Node, known: set[NonTerminal]) -> bool:
        if isinstance(node, TerminalNode):
            try:
                value = node.symbol._value
                text = (
                    value.to_bytes()
                    if value.is_type(TreeValueType.BYTES)
                    else value.to_string()
                )
                if not node.symbol.is_regex:
                    return len(text) == 0
                return regex_width(text)[0] == 0
            except Exception:
                return True
        if isinstance(node, NonTerminalNode):
            return node.symbol in known
        if isinstance(node, Alternative):
            return any(nullable_node(a, known) for a in node.alternatives)
        if isinstance(node, Repetition):
            return node.min == 0 or nullable_node(node.node, known)
        try:
            children = node.children()
        except Exception:
            return True
        return all(nullable_node(child, known) for child in children)

    known: set[NonTerminal] = set()
    changed = True
    while changed:
        changed = False
        for symbol, node in grammar.rules.items():
            if symbol not in known and nullable_node(node, known):
                known.add(symbol)
                changed = True
    return known


def _reachable(
    grammar: Grammar, start: NonTerminal, blocked: NonTerminal
) -> set[NonTerminal]:
    """Nonterminals reachable from `start` without expanding `blocked` (generator sources
    included)."""
    from fandango.evolution.algorithm.tablao.inference import _generator_sources

    seen = {start}
    frontier = [start]
    while frontier:
        symbol = frontier.pop()
        if symbol == blocked or symbol not in grammar.rules:
            continue
        found: list[NonTerminal] = list(_generator_sources(grammar, symbol))
        stack = [grammar.rules[symbol]]
        while stack:
            node = stack.pop()
            if isinstance(node, NonTerminalNode):
                found.append(node.symbol)
            stack.extend(node.children())
        for nested in found:
            if nested not in seen:
                seen.add(nested)
                frontier.append(nested)
    return seen


def _reads(constraint: Constraint) -> set[NonTerminal] | None:
    """The fields a quantifier-free constraint reads through plain searches, or None."""
    if isinstance(constraint, ComparisonConstraint):
        searches = list(constraint._left_searches.values()) + list(
            constraint._right_searches.values()
        )
    elif isinstance(constraint, ExpressionConstraint):
        searches = list(constraint.searches.values())
    else:
        return None
    if not searches or any(type(search) is not RuleSearch for search in searches):
        return None
    return {search.symbol for search in searches if isinstance(search, RuleSearch)}


def _without_absent(
    grammar: Grammar,
    start: NonTerminal,
    singletons: set[NonTerminal],
    constraints: list[Constraint],
) -> list[Constraint]:
    """The constraints without those that read a field the mode leaves out of every input.

    A mode that pins a singleton's length to zero (`len(bytes(<pixel_runs>)) == 0` in BMP's
    uncompressed classes) leaves out every field that occurs only inside it and cannot derive
    the empty string (`<rle_stream>`). A constraint reading such a field has no combination of
    matches to evaluate in any input of the mode, and Fandango counts it as satisfied, so it
    is dropped instead of coupling the fields it reads with the absent one.
    """
    empty = {
        pin[0]
        for pin in (_length_pin(c, singletons) for c in constraints)
        if pin is not None and pin[1] == 0
    }
    if not empty:
        return constraints
    every = _reachable(grammar, start, NonTerminal("<__none__>"))
    nullable = _nullable(grammar)
    absent: set[NonTerminal] = set()
    for container in empty:
        confined = every - _reachable(grammar, start, container)
        absent |= {symbol for symbol in confined if symbol not in nullable}
    if not absent:
        return constraints
    kept = []
    for constraint in constraints:
        read = _reads(constraint) if isinstance(constraint, Constraint) else None
        if read is not None and read & absent:
            continue
        kept.append(constraint)
    return kept


def _rules_out(constraint: Constraint, present: set[NonTerminal]) -> bool:
    """Whether a constraint that folds to False rules out its mode. Fandango evaluates a
    constraint on every combination of the nodes it reads, so it holds on an input that lacks one
    of them (BMP's `len(bytes(<rle_data>)) == ... and u(<biCompression>) > 0` in an uncompressed
    class whose inputs may leave `<rle_data>` out): the mode is ruled out only if every field the
    constraint reads occurs in every input."""
    read = _reads(constraint)
    return read is None or read <= present


def fold_mode(
    mode: Mode, grammar: Grammar, start: NonTerminal, cases: bool = False
) -> Mode | None:
    """`mode` folded inside the class grammar `grammar`; None if it cannot hold there. A
    constraint that folds to False but may hold vacuously is kept as it is. With `cases`, a
    subexpression over fields with a few literal values folds when it takes one value on all of
    them (`literal_values`)."""
    singletons = _singletons(grammar, start)
    fixed = fixed_fields(grammar, start, singletons)
    lengths = {
        s: n for s, n in fixed_lengths(grammar, singletons).items() if s not in fixed
    }
    literals = (
        literal_values(grammar, singletons - set(fixed), _MAX_CASES) if cases else {}
    )
    ranges = byte_ranges(grammar, singletons - set(fixed)) if cases else {}
    present = {start} | {
        s for s, n in _min_occurrences(grammar, start).items() if n >= 1
    }
    children = child_counts(grammar)
    constraints: list[Constraint] = []
    for constraint in mode.constraints:
        folded = (
            fold_constraint(
                constraint, fixed, lengths, literals, ranges, children, present
            )
            if isinstance(constraint, Constraint)
            else constraint
        )
        if folded is False:
            if _rules_out(constraint, present):
                return None
            folded = constraint
        if folded is not True:
            constraints.append(folded)
    # Propagate values the mode pins, never into the pinning constraint itself, until no new pin
    # appears (`bytes(<colour_type>) == b'\x03'` turns a conditional into the pin
    # `bytes(<pixel>) == b'\x00'`, which then decides `len(bytes(<pixel>)) == 1`).
    pinned: set[NonTerminal] = set()
    while True:
        pins: list[Any] = [(c, _pin(c, singletons)) for c in constraints]
        pins = [(c, pin) for c, pin in pins if pin is not None and pin[0] not in fixed]
        if {pin[0] for _c, pin in pins} <= pinned:
            break
        pinned |= {pin[0] for _c, pin in pins}
        propagated: list[Constraint] = []
        for constraint in constraints:
            values = {**fixed, **{s: v for c, (s, v) in pins if c is not constraint}}
            folded = fold_constraint(constraint, values, lengths, literals, ranges)
            if folded is False:
                if _rules_out(constraint, present):
                    return None
                folded = constraint
            if folded is not True:
                propagated.append(folded)
        constraints = propagated
    # Propagate lengths the mode pins, never into the pinning constraint itself, until no new
    # length appears (`len(<c>) == len(<b>)` after `len(<b>) == len(<a>)` after `len(<a>) == 6`).
    applied: set[NonTerminal] = set()
    while True:
        length_pins: dict[NonTerminal, tuple[Constraint, int]] = {}
        for constraint in constraints:
            pin = _length_pin(constraint, singletons)
            if pin is not None and pin[0] not in lengths and pin[0] not in fixed:
                length_pins.setdefault(pin[0], (constraint, pin[1]))
        if set(length_pins) <= applied:
            break
        applied |= set(length_pins)
        propagated = []
        for constraint in constraints:
            known = {
                **lengths,
                **{s: n for s, (c, n) in length_pins.items() if c is not constraint},
            }
            folded = fold_constraint(constraint, fixed, known, literals, ranges)
            if folded is False:
                if _rules_out(constraint, present):
                    return None
                folded = constraint
            if folded is not True:
                propagated.append(folded)
        constraints = propagated
    constraints = _without_absent(grammar, start, singletons, constraints)
    if len(constraints) == len(mode.constraints) and all(
        a is b for a, b in zip(constraints, mode.constraints, strict=False)
    ):
        return mode
    return Mode(
        constraints=tuple(constraints),
        soft=mode.soft,
        nonterminals=frozenset(
            nt.name() for c in constraints for nt in c.get_access_points()
        ),
        signature=mode.signature,
    )
