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
)
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.concatenation import Concatenation
from fandango.language.grammar.nodes.node import Node
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.repetition import Repetition
from fandango.language.grammar.nodes.terminal import TerminalNode
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.tree import DerivationTree
from fandango.language.tree_value import TreeValueType

# Python's own parser of regular expressions has no types.
_regex_parser: Any = importlib.import_module("re._parser")

# Bounded attempts to assemble the exact target length before giving up (residual fallback).
_MAX_ATTEMPTS = 2000
# Extra draws after the first fitting candidate, when the field's rule is an alternative, to see
# which alternatives can fit before choosing among them (see `CardinalityResolver.value`).
_SHAPE_DRAWS = 8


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


def _terminal_length(node: TerminalNode, as_bytes: bool) -> int | None:
    value = node.symbol._value
    if not value.is_type(TreeValueType.BYTES if as_bytes else TreeValueType.STRING):
        return None
    text = value.to_bytes() if as_bytes else value.to_string()
    if not node.symbol.is_regex:
        return len(text)
    try:
        low, high = _regex_parser.parse(text).getwidth()
    except Exception:
        return None
    return low if low == high else None


def _fixed_length(
    grammar: Grammar,
    node: Node,
    known: dict[str, int],
    as_bytes: bool,
    stack: frozenset[Any] = frozenset(),
) -> int | None:
    """The length every derivation of `node` has once the `known` fields have their lengths,
    or None if it varies or is unknown."""
    if isinstance(node, TerminalNode):
        return _terminal_length(node, as_bytes)
    if isinstance(node, NonTerminalNode):
        name = node.symbol.name()
        if name in known:
            return known[name]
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
        if _fill(grammar, alternative, holder, target, {}, as_bytes, weighted=True):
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
    fields have their lengths; False (with `parent` possibly extended) if it cannot.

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
            _weighted_order(grammar, alternatives, target, as_bytes)
            if weighted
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


def _length(tree: DerivationTree, wrapper: str, known: dict[str, int]) -> int:
    """The length a bound measures, counting each `known` field at its known length."""
    if wrapper == "len(X)":
        return len(tree.children)
    as_bytes = wrapper == "len(bytes(X))"

    def measure(node: DerivationTree) -> int:
        symbol = node.symbol
        if (
            symbol.is_non_terminal
            and node is not tree
            and node.nonterminal.name() in known
        ):
            return known[node.nonterminal.name()]
        if not node.children:
            return len(bytes(node)) if as_bytes else len(str(node))
        return sum(measure(child) for child in node.children)

    return measure(tree)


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
    instead of holding a wrong length unnoticed.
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
            target,
            known,
            wrapper == "len(bytes(X))",
            weighted,
        ):
            return candidate
        return None
