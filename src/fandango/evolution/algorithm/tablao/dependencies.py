"""
Field dependency analysis within a mode.

Given the hard constraints of one class (mode), this builds the dependency structure
over the referenced nonterminals ("fields"): which field can be *derived* from which,
which pairs are *equality links* (the def-use signal), and whether the derived-from graph
has cycles. The planner turns this into a generation order; the classifier uses it to pick
a resolver per field.

Direction analysis reuses Fandango's own representation rather than re-parsing. A
`ComparisonConstraint` stores each side as a Python expression string with placeholder ids
plus a search map. We identify a side that is a single nonterminal optionally wrapped in a
**value-invertible** transform (from a small whitelist: bare, `int(...)`, `str(...)`,
`float(...)`, `bytes(...)`). Such a side can be *assigned* (the value computed from the
other side, then formatted/parsed into the field). For an `==` constraint:
  - exactly one side invertible-single-NT  -> that field is derived from the rest
    (e.g. `int(<len>) == len(str(<data>))` derives `<len>` from `<data>`, since `len(...)`
    is NOT invertible so `<data>` is the source);
  - both sides invertible-single-NT         -> an equality link (either may derive the
    other; the planner picks a free representative);
  - both sides BARE (`<a> == <b>`)          -> additionally a def-use link.
Non-`==` operators never derive a value (an inequality constrains, it does not assign).

`len(...)` is deliberately NOT invertible: deriving a field to a target *length* is
constructive generation, not value assignment, and belongs to the cardinality resolvers
(`resolvers/cardinality.py`, from the length bounds detected here).

Soundness: when in doubt we record NO derivation. Over-constraining the graph only pushes
a field toward domain sampling or the residual solver, never toward invalid output. The
invertibility whitelist is intentionally tiny and lives here so it can be extended in one
place.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Any

from fandango.constraints.comparison import ComparisonConstraint
from fandango.constraints.constraint import Constraint
from fandango.constraints.failing_tree import Comparison

# Placeholder marker used to normalize a comparison side into its wrapper shape.
_MARK = "X"

# Bounded whitelist of value-invertible single-nonterminal wrappers.
# A side matching one of these can be assigned a computed value. Extend here only.
# `bytes(X)` is invertible because a byte field's serialization IS its bytes content:
# assigning the computed bytes and parsing them back round-trips exactly. This makes
# binary discriminants (`bytes(<rtype>) == b'\x00\x01'`, a record-type class selector)
# and binary length fields (`bytes(<rdlen>) == len(bytes(<rdata>)).to_bytes(2,
# 'big')`) constructive derivations rather than RESIDUAL search.
_INVERTIBLE_WRAPPERS = frozenset({"X", "int(X)", "str(X)", "float(X)", "bytes(X)"})

# Single-nonterminal wrappers that measure a field's LENGTH (its byte/char count or its
# repetition cardinality) rather than its value. A comparison of one of these against a
# constant (`len(bytes(<rdata>)) == 4`) pins the field's length and is satisfied by the
# CardinalityResolver (emit a value of that length), not by value sampling.
_LENGTH_WRAPPERS = frozenset({"len(X)", "len(str(X))", "len(bytes(X))"})

# Comparison flips for normalizing `const OP len(field)` to `len(field) FLIP(OP) const`.
_FLIP_OP: dict[Comparison, Comparison] = {
    Comparison.EQUAL: Comparison.EQUAL,
    Comparison.NOT_EQUAL: Comparison.NOT_EQUAL,
    Comparison.LESS: Comparison.GREATER,
    Comparison.GREATER: Comparison.LESS,
    Comparison.LESS_EQUAL: Comparison.GREATER_EQUAL,
    Comparison.GREATER_EQUAL: Comparison.LESS_EQUAL,
}


def _const_int(expr: str) -> int | None:
    """Parse a comparison side as a constant integer, or None if it is not one."""
    try:
        return int(expr.strip())
    except (ValueError, TypeError):
        return None


@dataclass(frozen=True)
class LengthBound:
    """A length constraint `len(W(<field>)) OP bound`, normalized with the length on the left.

    Attributes:
        field: The nonterminal whose length is bounded.
        wrapper: The length wrapper, `len(X)` (the number of the field's children, as Fandango
            defines `len` of a derivation tree), `len(bytes(X))` or `len(str(X))`.
        op: The comparison symbol (``"=="``, ``"<="``, ...).
        const: The bound when it is an integer literal, else None.
        expression: The bound's expression (with placeholder ids).
        constraint: The constraint, whose variables the expression is evaluated with.
        searches: The bound's placeholder -> search map (empty for a constant).
        sources: The fields the bound reads (empty for a constant).
    """

    field: str
    wrapper: str
    op: str
    const: int | None
    expression: str
    constraint: Constraint = dataclasses.field(compare=False, hash=False, repr=False)
    searches: dict[Any, Any] = dataclasses.field(compare=False, hash=False, repr=False)
    sources: frozenset[str] = frozenset()


def length_bound(constraint: Constraint) -> LengthBound | None:
    """Detect a `len(<field>) OP bound` constraint whose bound does not read `<field>`.

    The bound is a constant or an expression over other fields (`len(bytes(<row>)) ==
    (int.from_bytes(bytes(<width>), 'big') * 3 + 7) // 8`). Returns None for anything else,
    including two length sides (`len(a) == len(b)`) and a bound that reads the field itself.
    """
    if not isinstance(constraint, ComparisonConstraint):
        return None
    left = _single_nt_side(constraint._left, constraint._left_searches)
    right = _single_nt_side(constraint._right, constraint._right_searches)
    if (
        left is not None
        and left[1] in _LENGTH_WRAPPERS
        and not (right is not None and right[1] in _LENGTH_WRAPPERS)
    ):
        (field, wrapper), op = left, constraint._operator
        expression, searches = constraint._right, constraint._right_searches
    elif (
        right is not None
        and right[1] in _LENGTH_WRAPPERS
        and not (left is not None and left[1] in _LENGTH_WRAPPERS)
    ):
        (field, wrapper), op = right, _FLIP_OP[constraint._operator]
        expression, searches = constraint._left, constraint._left_searches
    else:
        return None
    sources = frozenset(
        ap.name() for search in searches.values() for ap in search.get_access_points()
    )
    if field in sources:
        return None
    const = _const_int(expression) if not searches else None
    if not searches and const is None:
        return None
    return LengthBound(
        field, wrapper, op.value, const, expression, constraint, dict(searches), sources
    )


def _length_spec(constraint: Constraint) -> tuple[str, str, int] | None:
    """Detect a `len(<field>) OP const` length constraint.

    Returns `(field, op, n)` normalized so the length side is on the left (op is the
    comparison's symbol, e.g. ``"=="``/``">="``), or None if the constraint is not a single
    field's length compared to a constant. Sound: a `len(a) == len(b)` (two length sides) or
    a non-constant bound returns None and is handled elsewhere (`length_bound`).
    """
    bound = length_bound(constraint)
    if bound is None or bound.const is None:
        return None
    return bound.field, bound.op, bound.const


@dataclass(frozen=True)
class ConstraintDeps:
    """Dependency facts extracted from a single constraint.

    Attributes:
        constraint: The source constraint.
        referenced: Names of all nonterminals the constraint references.
        derive_targets: Fields this constraint could derive (write). Empty for
            inequalities, membership, and opaque multi-field constraints. One element for a
            one-directional derivation (`int(<len>) == len(<data>)`). Two for a link.
        is_link: True iff both sides are invertible single nonterminals, so either field
            may derive the other (bidirectional; no fixed edge direction).
        is_def_use: True iff both sides are *bare* nonterminals (`<a> == <b>`); the
            def-use shape handled by the reference resolver. Implies `is_link`.
        collection_kind: The collection-element shape this constraint imposes on a single
            repeated field, if any: ``"uniqueness"`` (all elements distinct),
            ``"sortedness"`` (elements ordered), ``"unique_sorted"`` (both), or
            ``"element_derive"`` (each element's `collection_field` is derived from its
            siblings, e.g. a sub-block's length byte). None for non-collection constraints.
            The uniqueness/sortedness shapes are detected from `set(` / `sorted(` markers in
            an equality over one repeated nonterminal; `element_derive` from a `forall` whose
            body derives one element field. All are satisfied by a specialized collection
            resolver, not by domain sampling.
        collection_field: The repeated nonterminal the `collection_kind` applies to (for
            `element_derive`, the per-element derive target), or None.
        opaque: True for a constraint we cannot satisfy constructively in closed form (e.g. a
            quantified `forall`/`exists` over a recursive collection). Its referenced fields
            are forced RESIDUAL so the ResidualSolver applies the constraint's own (per-binding,
            aggregated) suggestion repair, the path that fixes recursive def-use such as
            matched XML open/close tags.
    """

    constraint: Constraint
    referenced: frozenset[str]
    derive_targets: frozenset[str]
    is_link: bool
    is_def_use: bool
    collection_kind: str | None = None
    collection_field: str | None = None
    opaque: bool = False
    cardinality: tuple[str, str, int] | None = None
    """`(field, op, n)` if this constraint pins a field's length (`len(<f>) OP n`); else None."""
    length: LengthBound | None = None
    """The bound if this constraint bounds a field's length by an expression over other
    fields (`len(bytes(<row>)) == f(<width>)`); None otherwise, including constant bounds."""

    def sources_for(self, target: str) -> frozenset[str]:
        """Fields read when deriving `target` from this constraint (all others)."""
        return self.referenced - {target}


class DependencyGraph:
    """Field dependency graph for one mode's hard constraints.

    Responsibility: extract per-constraint dependency facts, expose directed
    derived-from edges, and find the fields on cycles. Pure analysis: it does not order
    fields (planner) or generate anything.

    Example:
        graph = DependencyGraph(mode.constraints)
        graph.edges()           # {('<len>', '<data>')}  -> <len> derived from <data>
        graph.cyclic_fields()   # frozenset()
    """

    def __init__(self, constraints: tuple[Constraint, ...] | list[Constraint]) -> None:
        """Build the graph from a mode's hard constraints.

        Args:
            constraints: The atomic hard constraints of one mode.
        """
        self._deps: tuple[ConstraintDeps, ...] = tuple(_analyze(c) for c in constraints)
        fields: set[str] = set()
        for dep in self._deps:
            fields.update(dep.referenced)
        self._fields: frozenset[str] = frozenset(fields)

    @property
    def deps(self) -> tuple[ConstraintDeps, ...]:
        """Per-constraint dependency facts, in input order."""
        return self._deps

    @property
    def fields(self) -> frozenset[str]:
        """All nonterminal names referenced by any constraint in this mode."""
        return self._fields

    def edges(self) -> set[tuple[str, str]]:
        """Directed derived-from edges as `(target, source)` (target derived from source).

        Only one-directional derivations and expression length bounds (the bounded field
        follows the fields its bound reads) contribute; bidirectional links do not.
        """
        result: set[tuple[str, str]] = set()
        for dep in self._deps:
            if dep.length is not None:
                result.update(
                    (dep.length.field, source) for source in dep.length.sources
                )
                continue
            if dep.is_link or len(dep.derive_targets) != 1:
                continue
            (target,) = tuple(dep.derive_targets)
            for source in dep.sources_for(target):
                result.add((target, source))
        return result

    def cyclic_fields(self) -> frozenset[str]:
        """All fields that lie on some derived-from cycle.

        Uses Kahn's algorithm: repeatedly remove nodes with no incoming edge; whatever
        cannot be removed is part of a cycle, so the classifier can mark every cyclic field
        residual.
        """
        edges = self.edges()
        nodes = set(self._fields)
        incoming: dict[str, int] = {n: 0 for n in nodes}
        outgoing: dict[str, set[str]] = {n: set() for n in nodes}
        for target, source in edges:
            outgoing[target].add(source)
            incoming[source] = incoming.get(source, 0) + 1

        queue = [n for n in nodes if incoming[n] == 0]
        removed: set[str] = set()
        while queue:
            node = queue.pop()
            removed.add(node)
            for source in outgoing[node]:
                incoming[source] -= 1
                if incoming[source] == 0:
                    queue.append(source)
        return frozenset(nodes - removed)


def _single_nt_side(
    expression: str, searches: dict[Any, Any]
) -> tuple[str, str] | None:
    """Return `(nonterminal_name, wrapper)` if a side is a single nonterminal.

    The wrapper is the side expression with the placeholder replaced by the marker `X`
    (e.g. `int(<len>)` -> `int(X)`, a bare `<a>` -> `X`).

    Args:
        expression: The side's Python expression string (with placeholder ids).
        searches: The side's placeholder -> NonTerminalSearch map.

    Returns:
        `(name, wrapper)` or None if the side is not a single nonterminal.
    """
    if len(searches) != 1:
        return None
    placeholder, search = next(iter(searches.items()))
    access_points = search.get_access_points()
    if len(access_points) != 1:
        return None
    wrapper = expression.strip().replace(placeholder, _MARK)
    return access_points[0].name(), wrapper


def _collection_kind(
    constraint: Constraint, referenced: frozenset[str]
) -> tuple[str | None, str | None]:
    """Detect a single-field collection-element shape (uniqueness / sortedness).

    Recognizes equalities that aggregate over the collection of matches of a single
    repeated nonterminal `<x>` (referenced via the star operator `*<x>` so the
    comprehension iterates the whole collection):
      - uniqueness: `len({... for x in *<x>}) == len([... for x in *<x>])` (a set
        comprehension on one side collapses duplicates -> all elements distinct);
      - sortedness: `[... for x in *<x>] == sorted(... for x in *<x>)` (elements ordered).
    `<x>` must be the only field referenced. Detection is purely structural (markers in the
    side expressions); we never split a shape we cannot see (soundness).

    Returns:
        `(kind, field)` where kind is "uniqueness", "sortedness", "unique_sorted", or
        None, and field is the repeated nonterminal (None when kind is None).
    """
    if not (
        isinstance(constraint, ComparisonConstraint)
        and constraint._operator == Comparison.EQUAL
        and len(referenced) == 1
    ):
        return None, None
    sides = f"{constraint._left} {constraint._right}"
    # A set comprehension `{ ... for ... }` on one side signals a distinctness check.
    has_set = "{" in sides and " for " in sides
    has_sorted = "sorted(" in sides
    if not (has_set or has_sorted):
        return None, None
    if has_set and has_sorted:
        kind = "unique_sorted"
    elif has_set:
        kind = "uniqueness"
    else:
        kind = "sortedness"
    return kind, next(iter(referenced))


def _quantified_referenced(constraint: Constraint) -> frozenset[str]:
    """Collect every leaf field referenced anywhere inside a quantified/compound constraint.

    A `ForallConstraint`/`ExistsConstraint` exposes no top-level access points (its references
    live in the scoped body `.statement`), and a conjunction/disjunction nests its operands in
    `.constraints`. This walks both so the body's value fields (e.g. the `<name>` matched by an
    XML open/close def-use) surface and can be routed to the residual solver.
    """
    names: set[str] = set()
    # `forall <h> in <ph>` binds `<h>` to each `<ph>`; `<h>` need not be a grammar
    # nonterminal, so a bound name stands for the nonterminals its quantifier searches.
    aliases: dict[str, set[str]] = {}
    seen: set[int] = set()
    stack: list[Constraint] = [constraint]
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        names.update(nt.name() for nt in node.get_access_points())
        bound, search = getattr(node, "bound", None), getattr(node, "search", None)
        if bound is not None and search is not None:
            bound_name = bound.name() if hasattr(bound, "name") else str(bound)
            aliases.setdefault(bound_name, set()).update(
                nt.name() for nt in search.get_access_points()
            )
        statement = getattr(node, "statement", None)
        if statement is not None:
            stack.append(statement)
        stack.extend(getattr(node, "constraints", ()) or ())
    return frozenset(_resolve_aliases(names, aliases))


def _resolve_aliases(names: set[str], aliases: dict[str, set[str]]) -> set[str]:
    """Replace quantifier-bound names by the nonterminals they range over (transitively)."""
    resolved: set[str] = set()
    stack = list(names)
    while stack:
        name = stack.pop()
        if name in resolved:
            continue
        targets = aliases.get(name)
        if targets and name not in targets:
            stack.extend(targets)
        else:
            resolved.add(name)
    return resolved


def _element_derive(constraint: Constraint) -> tuple[str, frozenset[str]] | None:
    """Detect a per-element derivation inside a `forall` over a collection.

    Recognizes `forall <s> in <coll>: <wrap>(<s>.<target>) == EXPR(<s>.<src>...)` where
    exactly ONE side is a single nonterminal in the invertible whitelist (the derive
    *target*, e.g. `str(<s>.<sb_len>)`) and the other side is a free expression over the
    element's remaining fields (e.g. `chr(len(bytes(<s>.<sb_data>)))`). Each collection
    element's target is then a pure function of its siblings, so it can be filled
    constructively per occurrence (the `ElementDeriveResolver`) instead of routing the whole
    quantifier to the residual hill-climb.

    The "exactly one invertible side" rule is what separates this from a per-element *link*
    (`str(<p>.<open>) == str(<p>.<close>)`, both sides invertible single-NTs -- matched XML
    tags), which has no fixed derive direction and stays on the residual path.

    Args:
        constraint: The constraint to inspect (any type; only `forall`s match).

    Returns:
        `(target_field, source_fields)` for a per-element derivation, else None.
    """
    statement = getattr(constraint, "statement", None)
    search = getattr(constraint, "search", None)
    if search is None or not isinstance(statement, ComparisonConstraint):
        return None
    if statement._operator != Comparison.EQUAL:
        return None

    left = _single_nt_side(statement._left, statement._left_searches)
    right = _single_nt_side(statement._right, statement._right_searches)
    left_inv = left is not None and left[1] in _INVERTIBLE_WRAPPERS
    right_inv = right is not None and right[1] in _INVERTIBLE_WRAPPERS
    if (
        left_inv == right_inv
    ):  # need EXACTLY one invertible target side (else: link/opaque)
        return None

    target = left[0] if left_inv else right[0]  # type: ignore[index]
    bound: Any = getattr(constraint, "bound", None)
    bound_name = bound.name() if hasattr(bound, "name") else str(bound)
    if target == bound_name:
        # `forall <i> in <x>: bytes(<i>) == fix(<i>, ...)` rewrites the bound element as a
        # whole: a per-binding repair, not a derivation from siblings.
        return None
    other_searches = statement._right_searches if left_inv else statement._left_searches
    sources = {
        ap.name()
        for search_ in other_searches.values()
        for ap in search_.get_access_points()
    }
    sources.discard(target)
    if bound_name in sources:
        # The expression reads the whole bound element (`fix_crc(<f>)`), which contains the
        # target: not a derivation from siblings. The quantified path repairs it per binding.
        return None
    return target, frozenset(sources)


def _analyze(constraint: Constraint) -> ConstraintDeps:
    """Extract dependency facts from a single constraint."""
    referenced = frozenset(nt.name() for nt in constraint.get_access_points())

    # Per-element derivation inside a `forall` (`str(<s>.<len>) == chr(len(bytes(<s>.<data>)))`):
    # the element's target is a closed-form function of its siblings, so it is filled
    # constructively per occurrence rather than searched. Detected ahead of the generic
    # opaque-quantifier fallback below, which would otherwise force these fields RESIDUAL.
    element = _element_derive(constraint)
    if element is not None:
        target, sources = element
        return ConstraintDeps(
            constraint=constraint,
            referenced=frozenset({target}) | sources,
            derive_targets=frozenset({target}),
            is_link=False,
            is_def_use=False,
            collection_kind="element_derive",
            collection_field=target,
        )

    # Quantified constraints (forall/exists) are not satisfiable in closed form here: surface
    # their body's fields and mark them opaque so they route to the ResidualSolver, whose
    # suggestion-repair applies the quantifier's aggregated per-binding fixes (recursive
    # def-use, e.g. matched XML tags). Detected structurally via a scoped `.statement`.
    if getattr(constraint, "statement", None) is not None:
        return ConstraintDeps(
            constraint=constraint,
            referenced=_quantified_referenced(constraint),
            derive_targets=frozenset(),
            is_link=False,
            is_def_use=False,
            opaque=True,
        )

    collection_kind, collection_field = _collection_kind(constraint, referenced)

    if isinstance(constraint, ComparisonConstraint) and (
        constraint._operator == Comparison.EQUAL
    ):
        left = _single_nt_side(constraint._left, constraint._left_searches)
        right = _single_nt_side(constraint._right, constraint._right_searches)
        left_inv = left is not None and left[1] in _INVERTIBLE_WRAPPERS
        right_inv = right is not None and right[1] in _INVERTIBLE_WRAPPERS

        targets: set[str] = set()
        if left is not None and left_inv:
            targets.add(left[0])
        if right is not None and right_inv:
            targets.add(right[0])

        if targets:
            is_link = left_inv and right_inv
            is_def_use = (
                left is not None
                and right is not None
                and left[1] == _MARK
                and right[1] == _MARK
            )
            return ConstraintDeps(
                constraint=constraint,
                referenced=referenced,
                derive_targets=frozenset(targets),
                is_link=is_link,
                is_def_use=is_def_use,
            )

    bound = length_bound(constraint)
    return ConstraintDeps(
        constraint,
        referenced,
        frozenset(),
        False,
        False,
        collection_kind=collection_kind,
        collection_field=collection_field,
        cardinality=_length_spec(constraint),
        length=bound if bound is not None and bound.sources else None,
    )
