"""
Fill a field to a constrained LENGTH.

A `len(<f>) OP n` constraint pins a field's byte/char length (equivalently, the cardinality
of a single-unit repetition). Domain value-sampling cannot satisfy it, so the classifier
routes such a field to CARDINALITY and this resolver produces a value of the right length by
harvesting freely-fuzzed elements of the field until the total reaches the target.

This is the constructive form of "repetition cardinality as a first-class variable": it makes
fixed-size binary fields (a 4-byte checksum, a 16-byte identifier) and structural-length
constraints (`len(<input>) > 1000`) correct by construction instead of left to residual search.

Soundness: if the field's elements cannot be assembled to the exact target length (variable
unit sizes that never sum exactly, or a >=1 repetition asked for length 0), the resolver
returns None and the field falls back to the residual solver. It never emits a wrong length.
"""

from __future__ import annotations

import functools
import importlib
import itertools
import random
from typing import Any

from fandango.evolution.algorithm.tablao.classifier import FieldClass
from fandango.evolution.algorithm.tablao.counting import count_strings, weighted_index
from fandango.evolution.algorithm.tablao.dependencies import LengthBound
from fandango.evolution.algorithm.tablao.resolvers.base import (
    CollectionResolver,
    GenerationContext,
    Resolver,
    _unaligned,
    align_sources,
)
from fandango.language.grammar import regex_sampler
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.concatenation import Concatenation
from fandango.language.grammar.nodes.node import Node
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.repetition import Repetition
from fandango.language.grammar.nodes.terminal import TerminalNode
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.symbols.terminal import Terminal
from fandango.language.tree import DerivationTree
from fandango.language.tree_value import TreeValueType

# Python's own parser of regular expressions has no types.
_regex_parser: Any = importlib.import_module("re._parser")

# Bounded attempts to assemble the exact target length before giving up (residual fallback).
_MAX_ATTEMPTS = 2000
# Extra draws after the first fitting candidate, when the field's rule is an alternative, to see
# which alternatives can fit before choosing among them (see `CardinalityResolver.value`).
_SHAPE_DRAWS = 8

# Widths of regular expressions from here on mean "without an upper bound".
_UNBOUNDED = 2**31


def _shape(tree: DerivationTree) -> tuple[str, ...]:
    """Which alternative a fuzzed field took: its children's symbols (terminals as `T`)."""
    return tuple(
        child.nonterminal.name() if child.symbol.is_non_terminal else "T"
        for child in tree.children
    )


def _satisfies_length(length: int, op: str, n: int) -> bool:
    return {
        "==": length == n,
        ">=": length >= n,
        ">": length > n,
        "<=": length <= n,
        "<": length < n,
        "!=": length != n,
    }.get(op, False)


def _target_length(op: str, n: int) -> int | None:
    """The smallest valid length satisfying `len OP n`, or None if unsatisfiable."""
    if op == "==" or op == ">=":
        return n
    if op == ">":
        return n + 1
    if op == "<=":
        return n
    if op == "<":
        return max(0, n - 1)
    if op == "!=":
        return n + 1
    return None


class CardinalityResolver(Resolver):
    """Fills a field with a value of a constraint-mandated length.

    Responsibility: pick a length satisfying the field's `len() OP n` bound and build a value
    of exactly that length out of the field's own fuzzed elements (so it parses back into the
    field's symbol). Byte vs string is taken from the field's current subtree.

    Example:
        # len(bytes(<rdata>)) == 4  ->  returns 4 random bytes
        CardinalityResolver(field_class).value(ctx, "<rdata>")
    """

    def __init__(self, field_class: FieldClass, *, weighted: bool = False) -> None:
        """Initialize with the classified field (its `(op, n)` length bound).

        With `weighted`, an exact length is built from an alternative of the field's
        rule chosen in proportion to the strings of that length it derives (`counting.py`).
        """
        if field_class.cardinality is None:
            raise ValueError("CardinalityResolver requires a cardinality bound")
        self._fc = field_class
        self._weighted = weighted

    def value(self, ctx: GenerationContext, field: str) -> str | bytes | None:
        """Return a value of the constrained length, or None to fall back to residual."""
        assert self._fc.cardinality is not None  # checked in __init__
        op, n = self._fc.cardinality
        target = _target_length(op, n)
        if target is None:
            return None

        symbol = NonTerminal(field)
        sample = ctx.node_of(field) or ctx.grammar.fuzz(symbol)
        # Bytes vs text is a property of the field's grammar, not of one sample: an empty
        # repetition (`<rbyte>*` with no children) holds no terminal, and treating it as text
        # re-encoded bytes >= 0x80 as UTF-8 (a 4-byte field became 8 bytes).
        is_bytes = sample.contains_bytes() or ctx.grammar.contains_bytes(start=symbol)
        empty: Any = b"" if is_bytes else ""
        if self._weighted and op == "==":
            built = _weighted_value(ctx.grammar, symbol, target, is_bytes)
            if built is not None:
                return built
        # A whole grammar alternative can satisfy an inequality without having the
        # *smallest* numeric length.  For example ``b'' | <15-byte PLTE chunk>``
        # satisfies ``len(<plte>) > 0`` only at length 15.  Trying to assemble a
        # one-byte value would fail even though the grammar has a valid alternative.
        # Rejection sampling over whole fuzzes is biased toward alternatives that fit the length
        # more often: for `<pixel> ::= b'\x00' | <byte>{1,4}` with length 1 it chose the literal
        # 80% of the time, and PNG's images lost their diversity. When the field's rule is an
        # alternative, gather fitting candidates by shape and choose a shape uniformly, as the
        # grammar would choose among alternatives without the length constraint.
        stratify = isinstance(ctx.grammar.rules.get(symbol), Alternative)
        by_shape: dict[tuple[str, ...], list[str | bytes]] = {}
        first_fit: int | None = None
        for attempt in range(32):
            candidate = sample if attempt == 0 else ctx.grammar.fuzz(symbol)
            value = bytes(candidate) if is_bytes else str(candidate)
            if _satisfies_length(len(value), op, n):
                if not stratify:
                    return value
                by_shape.setdefault(_shape(candidate), []).append(value)
                first_fit = attempt if first_fit is None else first_fit
            if first_fit is not None and attempt - first_fit >= _SHAPE_DRAWS:
                break
        if by_shape:
            return random.choice(random.choice(list(by_shape.values())))
        if target == 0:
            nothing: str | bytes = empty
            return nothing

        parts: list[str | bytes] = []
        total = 0
        for _ in range(_MAX_ATTEMPTS):
            # Harvest elements from a fresh fuzz of the field; this respects the grammar's
            # element alphabet exactly (each child re-parses into the field's symbol later).
            for child in ctx.grammar.fuzz(symbol).children:
                unit = bytes(child) if is_bytes else str(child)
                if unit and total + len(unit) <= target:
                    parts.append(unit)
                    total += len(unit)
                    if total == target:
                        joined: str | bytes = empty.join(parts)
                        return joined
        return None  # could not hit the exact length; residual solver takes over


# Fresh fuzzes of a field tried per occurrence when its length cannot be built structurally.
_SAMPLES = 32
# Combinations of source occurrences evaluated for one bound; a bound that reads repeated
# fields must take one value over all of them, as the constraint compares every combination.
_MAX_COMBINATIONS = 64
# Node budget of the freely fuzzed parts of a built subtree.
_BUILD_NODES = 100


def _evaluate(ctx: GenerationContext, bound: LengthBound) -> int | None:
    """The bound's value on the current tree, or None if it has no single integer value."""
    if bound.const is not None:
        return bound.const
    constraint = bound.constraint
    choices: list[tuple[str, list[DerivationTree]]] = []
    for placeholder, search in bound.searches.items():
        access_points = search.get_access_points()
        if len(access_points) != 1:
            return None
        nodes = ctx.nodes_of(access_points[0].name())
        if not nodes:
            return None
        choices.append((placeholder, nodes))
    values: set[int] = set()
    for combination in itertools.islice(
        itertools.product(*(nodes for _placeholder, nodes in choices)),
        _MAX_COMBINATIONS,
    ):
        local_vars = dict(constraint.local_variables)
        local_vars.update(
            (placeholder, node)
            for (placeholder, _nodes), node in zip(choices, combination, strict=False)
        )
        try:
            value = constraint.eval(
                bound.expression, constraint.global_variables, local_vars
            )
        except Exception:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        values.add(value)
    return values.pop() if len(values) == 1 else None


def _known_lengths(
    ctx: GenerationContext, bounds: tuple[LengthBound, ...]
) -> dict[str, int]:
    """Byte lengths that the `==` bounds of nested fields give them on the current tree."""
    known: dict[str, int] = {}
    conflicting: set[str] = set()
    for bound in bounds:
        if bound.op != "==" or bound.wrapper != "len(bytes(X))":
            continue
        value = _evaluate(ctx, bound)
        if value is None:
            continue
        if known.get(bound.field, value) != value:
            conflicting.add(bound.field)
        known[bound.field] = value
    return {name: n for name, n in known.items() if name not in conflicting}


def _ascii(pattern: Any) -> bool:
    """Whether a parsed regular expression names only characters of one byte in UTF-8."""
    for op, arg in pattern:
        name = str(op)
        if name == "LITERAL":
            if arg >= 128:
                return False
        elif name == "IN":
            for kind, value in arg:
                if str(kind) == "LITERAL" and value < 128:
                    continue
                if str(kind) == "RANGE" and value[1] < 128:
                    continue
                return False
        elif name in ("MAX_REPEAT", "MIN_REPEAT"):
            if not _ascii(arg[2]):
                return False
        elif name == "SUBPATTERN":
            if not _ascii(arg[-1]):
                return False
        elif name == "BRANCH":
            if not all(_ascii(branch) for branch in arg[1]):
                return False
        elif name != "AT":
            return False
    return True


def _pattern(node: TerminalNode, as_bytes: bool) -> Any:
    """The parsed regular expression of a terminal, or None if the lengths of its strings
    in the unit asked for (bytes or characters) are not those of its matches."""
    value = node.symbol._value
    if value.is_type(TreeValueType.BYTES):
        return _parsed(value.to_bytes().decode("latin-1"), False)
    if not value.is_type(TreeValueType.STRING):
        return None
    return _parsed(value.to_string(), as_bytes)


@functools.lru_cache(maxsize=1024)
def _parsed(expression: str, ascii_only: bool) -> Any:
    """A parsed regular expression, or None if it does not parse, or if `ascii_only` and it
    names other characters. The result is shared: do not change it."""
    try:
        parsed = _regex_parser.parse(expression)
    except Exception:
        return None
    return parsed if not ascii_only or _ascii(parsed) else None


def _terminal_length(node: TerminalNode, as_bytes: bool) -> int | None:
    """Eight times the length of a terminal's strings, 1 for a bit; None if it varies."""
    value = node.symbol._value
    if value.is_type(TreeValueType.TRAILING_BITS_ONLY):
        return len(value.to_bits())
    if not node.symbol.is_regex:
        if value.is_type(TreeValueType.STRING) and not as_bytes:
            return 8 * len(value.to_string())
        return 8 * len(value.to_bytes())
    pattern = _pattern(node, as_bytes)
    if pattern is None:
        return None
    low, high = pattern.getwidth()
    return 8 * low if low == high else None


def _sized(node: TerminalNode, length: int, as_bytes: bool) -> Terminal | None:
    """A string of `length` that a regular expression matches, if its parts of varying length
    are repetitions of a part of fixed length (`[A-Z][a-z]{0,40}`); None otherwise.

    Drawn from the expression as it stands, a repetition takes at most 20 rounds
    (`regex_sampler.getone`), so some lengths never come.
    """
    pattern = _pattern(node, as_bytes)
    if pattern is None:
        return None
    items: list[Any] = list(pattern)
    widths = [_width([item]) for item in items]
    spare = length - sum(low for low, _high in widths)
    if spare < 0:
        return None
    order = [i for i, (low, high) in enumerate(widths) if low != high]
    random.shuffle(order)
    for at, i in enumerate(order):
        op, arg = items[i]
        if str(op) not in ("MAX_REPEAT", "MIN_REPEAT"):
            return None
        low, high, body = arg
        width, widest = _width(body)
        if width != widest or not width:
            return None
        # What the parts after this one can still take bounds this one's rounds from below.
        later = sum(widths[k][1] - widths[k][0] for k in order[at + 1 :])
        most = min(spare // width, high - low)
        least = max(0, -((later - spare) // width))
        if least > most:
            return None
        rounds = random.randint(least, most)
        spare -= rounds * width
        items[i] = (op, (low + rounds, low + rounds, body))
    if spare:
        return None
    try:
        made = regex_sampler.sample(items)
    except Exception:
        return None
    if made is None:
        return None
    text: str | bytes = made
    if node.symbol._value.is_type(TreeValueType.BYTES):
        text = made.encode("latin-1")
    return Terminal(text)


def _width(items: Any) -> tuple[int, int]:
    """The least and the greatest width of the matches of parsed items."""
    low, high = _regex_parser.SubPattern(_regex_parser.State(), list(items)).getwidth()
    return int(low), int(high)


def _fixed_length(
    grammar: Grammar,
    node: Node,
    known: dict[str, int],
    as_bytes: bool,
    stack: frozenset[Any] = frozenset(),
) -> int | None:
    """Eight times the length every derivation of `node` has once the `known` fields have
    their lengths (a single bit has no length of its own), or None if it varies or is
    unknown."""
    if isinstance(node, TerminalNode):
        return _terminal_length(node, as_bytes)
    if isinstance(node, NonTerminalNode):
        name = node.symbol.name()
        if name in known:
            return 8 * known[name]
        if (
            node.symbol not in grammar.rules
            or node.symbol in stack
            or node.symbol in grammar.generators
        ):
            return None
        return _fixed_length(
            grammar, grammar.rules[node.symbol], known, as_bytes, stack | {node.symbol}
        )
    if isinstance(node, Alternative):
        lengths = {
            _fixed_length(grammar, alternative, known, as_bytes, stack)
            for alternative in node.alternatives
        }
        return lengths.pop() if len(lengths) == 1 else None
    if isinstance(node, Repetition):
        if node._max is None or node.min != node._max:
            return None
        inner = _fixed_length(grammar, node.node, known, as_bytes, stack)
        return None if inner is None else inner * node.min
    if isinstance(node, Concatenation):
        total = 0
        for child in node.nodes:
            length = _fixed_length(grammar, child, known, as_bytes, stack)
            if length is None:
                return None
            total += length
        return total
    return None


def _weighted_order(
    grammar: Grammar, alternatives: list[Node], target: int, as_bytes: bool
) -> list[Node] | None:
    """The alternatives in random order, each next one drawn in proportion to the strings of
    length `target` it derives (`counting.py`); those that derive none come last. None
    if a count is unknown."""
    weights = [count_strings(grammar, a, target, as_bytes) for a in alternatives]
    if any(w is None for w in weights):
        return None
    remaining = [(a, w) for a, w in zip(alternatives, weights, strict=False) if w]
    order: list[Node] = []
    while remaining:
        index = weighted_index([w for _a, w in remaining])
        order.append(remaining.pop(index)[0])
    return order + [a for a, w in zip(alternatives, weights, strict=False) if not w]


def _weighted_value(
    grammar: Grammar, symbol: NonTerminal, target: int, as_bytes: bool
) -> str | bytes | None:
    """A value of exactly `target` length built from an alternative of `symbol`'s rule chosen
    in proportion to its strings of that length, or None."""
    rule = grammar.rules.get(symbol)
    if not isinstance(rule, Alternative):
        return None
    order = _weighted_order(grammar, rule.alternatives, target, as_bytes)
    if order is None:
        return None
    holder = DerivationTree(symbol, [])
    for alternative in order:
        if _fill(grammar, alternative, holder, 8 * target, {}, as_bytes, weighted=True):
            value: str | bytes = bytes(holder) if as_bytes else str(holder)
            if len(value) == target:
                return value
        holder.set_children([])
    return None


def _fill(
    grammar: Grammar,
    node: Node,
    parent: DerivationTree,
    target: int,
    known: dict[str, int],
    as_bytes: bool,
    weighted: bool = False,
) -> bool:
    """Fuzz `node` into `parent` so that what it adds has length `target` once the `known`
    fields have their lengths; False (with `parent` possibly extended) if it cannot. `target`
    is eight times the length, as in `_fixed_length`.

    Alternatives are tried in random order (with `weighted`, in proportion to the strings of
    the target length they derive), a repetition of fixed-length elements gets the element
    count the target needs, and a concatenation with one part of variable length gives that
    part the remainder. Parts of fixed length are fuzzed freely.
    """
    fixed = _fixed_length(grammar, node, known, as_bytes)
    if fixed is not None:
        if fixed != target:
            return False
        node.fuzz(parent, grammar, _BUILD_NODES)
        return True
    if isinstance(node, TerminalNode):
        made = (
            _sized(node, target // 8, as_bytes)
            if node.symbol.is_regex and target % 8 == 0
            else None
        )
        if made is None:
            return False
        parent.add_child(DerivationTree(made))
        return True
    if isinstance(node, NonTerminalNode):
        if node.symbol not in grammar.rules or node.symbol in grammar.generators:
            return False
        child: Any = DerivationTree(node.symbol, [])
        if not _fill(
            grammar,
            grammar.rules[node.symbol],
            child,
            target,
            known,
            as_bytes,
            weighted,
        ):
            return False
        parent.add_child(child)
        return True
    if isinstance(node, Alternative):
        alternatives = list(node.alternatives)
        order = (
            _weighted_order(grammar, alternatives, target // 8, as_bytes)
            if weighted and target % 8 == 0
            else None
        )
        if order is None:
            random.shuffle(alternatives)
        else:
            alternatives = order
        mark = len(parent.children)
        for alternative in alternatives:
            if _fill(grammar, alternative, parent, target, known, as_bytes, weighted):
                return True
            parent.set_children(parent.children[:mark])
        return False
    if isinstance(node, Repetition):
        element = _fixed_length(grammar, node.node, known, as_bytes)
        if element is None:
            return False
        if element == 0:
            count = node.min if target == 0 else -1
        else:
            count, remainder = divmod(target, element)
            if remainder:
                return False
        if count < node.min or (node._max is not None and count > node._max):
            return False
        # The base class's fuzz: the subclasses' random grammar mutations are not wanted here.
        Repetition.fuzz(
            node, parent, grammar, _BUILD_NODES, override_iterations_to_perform=count
        )
        return True
    if isinstance(node, Concatenation):
        lengths = [
            _fixed_length(grammar, child, known, as_bytes) for child in node.nodes
        ]
        open_parts = [i for i, length in enumerate(lengths) if length is None]
        if len(open_parts) != 1:
            return False
        rest = target - sum(length for length in lengths if length is not None)
        if rest < 0:
            return False
        for index, child in enumerate(node.nodes):
            if index == open_parts[0]:
                if not _fill(grammar, child, parent, rest, known, as_bytes, weighted):
                    return False
            else:
                child.fuzz(parent, grammar, _BUILD_NODES)
        return True
    return False


def length_range(
    grammar: Grammar, symbol: NonTerminal, as_bytes: bool
) -> tuple[int, int | None]:
    """Bounds on the length of a `symbol` in bytes (or characters); None if there is no upper
    one, as in a rule that derives itself. Bits are rounded outwards to whole bytes."""

    def measure(
        node: Node, above: frozenset[NonTerminal]
    ) -> tuple[int, int | None]:  # in eighths
        if isinstance(node, TerminalNode):
            fixed = _terminal_length(node, as_bytes)
            if fixed is not None:
                return fixed, fixed
            pattern = _pattern(node, as_bytes)
            if pattern is None:
                return 0, None
            low, high = pattern.getwidth()
            return 8 * low, 8 * high if high < _UNBOUNDED else None
        if isinstance(node, NonTerminalNode):
            if node.symbol in above or node.symbol not in grammar.rules:
                return 0, None
            return measure(grammar.rules[node.symbol], above | {node.symbol})
        parts = [measure(child, above) for child in node.children()]
        highs = [high for _low, high in parts if high is not None]
        bounded = len(highs) == len(parts)
        if isinstance(node, Alternative):
            return min(low for low, _high in parts), max(highs) if bounded else None
        if isinstance(node, Repetition):
            low = node.min * parts[0][0]
            return low, node._max * highs[0] if bounded and node._max else None
        if isinstance(node, Concatenation):
            return sum(low for low, _high in parts), sum(highs) if bounded else None
        return 0, None

    rule = grammar.rules.get(symbol)
    if rule is None:
        return 0, None
    low, high = measure(rule, frozenset({symbol}))
    return low // 8, None if high is None else -(-high // 8)


def built_to_length(
    grammar: Grammar, symbol: NonTerminal, length: int, as_bytes: bool
) -> DerivationTree | None:
    """A fresh `symbol` whose bytes (or characters) are `length` many, or None."""
    made = DerivationTree(symbol, [])
    rule = grammar.rules.get(symbol)
    if rule is None or not _fill(grammar, rule, made, 8 * length, {}, as_bytes):
        return None
    return made


def _length(tree: DerivationTree, wrapper: str, known: dict[str, int]) -> int:
    """The length a bound measures, counting each `known` field at its known length."""
    if wrapper == "len(X)":
        return len(tree.children)
    as_bytes = wrapper == "len(bytes(X))"

    def measure(node: DerivationTree) -> int:
        """Eight times the length of `node`: a single bit has no length of its own."""
        symbol = node.symbol
        if (
            symbol.is_non_terminal
            and node is not tree
            and node.nonterminal.name() in known
        ):
            return 8 * known[node.nonterminal.name()]
        if not node.children:
            if _unaligned(node):
                return len(node.to_bits())
            return 8 * (len(bytes(node)) if as_bytes else len(str(node)))
        return sum(measure(child) for child in node.children)

    return measure(tree) // 8


def _target(bounds: list[tuple[LengthBound, int]], wrapper: str) -> int | None:
    """The smallest length measured by `wrapper` that every bound on it allows, or None."""
    low, high = 0, None
    avoid: set[int] = set()
    exact: set[int] = set()
    for bound, n in bounds:
        if bound.wrapper != wrapper:
            continue
        if bound.op == "==":
            exact.add(n)
        elif bound.op == ">=":
            low = max(low, n)
        elif bound.op == ">":
            low = max(low, n + 1)
        elif bound.op == "<=":
            high = n if high is None else min(high, n)
        elif bound.op == "<":
            high = n - 1 if high is None else min(high, n - 1)
        elif bound.op == "!=":
            avoid.add(n)
    if len(exact) > 1:
        return None
    if exact:
        (n,) = exact
        return (
            n if n >= low and (high is None or n <= high) and n not in avoid else None
        )
    while low in avoid:
        low += 1
    return low if high is None or low <= high else None


class LengthResolver(CollectionResolver):
    """Fills every occurrence of a field to a length its bounds allow, each with its own value.

    A bound may be a constant or an expression over fields filled before this one
    (`len(bytes(<row>)) == (int.from_bytes(bytes(<width>), 'big') * 3 + 7) // 8`), evaluated on
    the tree as built so far. An occurrence keeps its fuzzed subtree if that already fits and
    otherwise gets a new one: built to the target length from the grammar (a repetition gets
    the element count the target needs, so the number of scanlines follows from the height), or
    else the first of several fresh fuzzes that fits. Subtrees are spliced, never parsed back, so
    a repetition keeps its element boundaries for the nested fields filled after it. Nested
    fields with their own `==` bounds (`FieldClass.nested_bounds`) count at that length, since
    they are filled next. `len(<x>)` counts the children of `<x>`, as Fandango defines it.

    An occurrence that cannot be fitted is left as fuzzed, so the output fails its check
    instead of holding a wrong length unnoticed, and `unfit` is set: the producer then looks
    for other values of the fields that state the length (`Producer._make_room`).
    """

    def __init__(self, field_class: FieldClass, *, weighted: bool = False) -> None:
        """Initialize with the classified field (its `length_bounds`).

        With `weighted`, alternatives are tried in proportion to the strings of the
        target length they derive (`counting.py`), and an occurrence whose rule is a choice
        under an `==` bound is built anew even if its fuzzed subtree fits: a literal
        alternative fits more often than a repetition, so keeping fitting subtrees favours it.
        """
        if not field_class.length_bounds:
            raise ValueError("LengthResolver requires length bounds")
        self._fc = field_class
        self._weighted = weighted
        self.unfit = False

    def align(self, ctx: GenerationContext, field: str) -> bool:
        """`align_sources` for each length that `field` must equal."""
        aligned = [
            align_sources(
                ctx, bound.constraint, field, bound.expression, dict(bound.searches)
            )
            for bound in self._fc.length_bounds
            if bound.op == "==" and bound.const is None
        ]
        return any(aligned)

    def apply(self, ctx: GenerationContext, field: str) -> None:
        """Fit every occurrence of `field` in `ctx.tree` to its bounds."""
        nodes = ctx.nodes_of(field)
        if not nodes:
            return
        bounds: list[tuple[LengthBound, int]] = []
        for bound in self._fc.length_bounds:
            value = _evaluate(ctx, bound)
            if value is None:
                return
            bounds.append((bound, value))
        known = _known_lengths(ctx, self._fc.nested_bounds)
        known.pop(field, None)
        wrapper = next(
            (bound.wrapper for bound, _n in bounds if bound.op == "=="),
            bounds[0][0].wrapper,
        )
        target = _target(bounds, wrapper)
        symbol = NonTerminal(field)
        rule = ctx.grammar.rules.get(symbol)

        def fits(tree: DerivationTree) -> bool:
            return all(
                _satisfies_length(_length(tree, bound.wrapper, known), bound.op, n)
                for bound, n in bounds
            )

        # The target is the one length an `==` bound allows, but only the least that
        # inequalities allow: rebuilding every occurrence to it would give a choice under
        # `len(<x>) >= n` its shortest alternative only (a part never with its optional
        # signature). Under inequalities a fitting fuzzed subtree is kept.
        rebuild = (
            self._weighted
            and isinstance(rule, Alternative)
            and target is not None
            and any(bound.op == "==" for bound, _n in bounds)
        )
        replacements: list[tuple[DerivationTree, DerivationTree]] = []
        for node in nodes:
            if ctx.grammar.is_use_generator(node) or (fits(node) and not rebuild):
                continue
            built = None
            if target is not None and rule is not None:
                built = self._build(
                    ctx, symbol, rule, target, wrapper, known, self._weighted
                )
                if built is not None and not fits(built):
                    built = None
            if built is None and fits(node):
                continue
            if built is None:
                for _ in range(_SAMPLES):
                    candidate = ctx.grammar.fuzz(symbol, max_nodes=_BUILD_NODES)
                    if fits(candidate):
                        built = candidate
                        break
            if built is not None:
                replacements.append((node, built))
            else:
                self.unfit = True
        ctx.apply_replacements(replacements)
        if len(nodes) == 1 and not self._fc.nested_bounds:
            current = ctx.value_of(field)
            if current is not None:
                ctx.record(field, current)

    @staticmethod
    def _build(
        ctx: GenerationContext,
        symbol: NonTerminal,
        rule: Node,
        target: int,
        wrapper: str,
        known: dict[str, int],
        weighted: bool = False,
    ) -> DerivationTree | None:
        """A fuzzed `symbol` of length `target`, built from its rule, or None."""
        candidate = DerivationTree(symbol, [])
        if wrapper == "len(X)":
            # The children of a repetition rule are its elements.
            if (
                not isinstance(rule, Repetition)
                or target < rule.min
                or (rule._max is not None and target > rule._max)
            ):
                return None
            Repetition.fuzz(
                rule,
                candidate,
                ctx.grammar,
                _BUILD_NODES,
                override_iterations_to_perform=target,
            )
            return candidate
        if _fill(
            ctx.grammar,
            rule,
            candidate,
            8 * target,
            known,
            wrapper == "len(bytes(X))",
            weighted,
        ):
            return candidate
        return None
