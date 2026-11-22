"""
Collection-element resolvers.

Some constraints do not fix one field's value but impose a *shape* on the elements of a
single repeated field: all elements distinct (`len({x for x in *<x>}) == len([x for x in
*<x>])`), elements ordered (`[...] == sorted(... for x in *<x>)`), or both. The star
operator `*<x>` exposes the whole collection of matches. These cannot be satisfied by scalar
domain sampling (every occurrence would get the same value, which is neither distinct nor a
useful ordering). `UniquenessResolver` fills such a field constructively: it generates one
value per occurrence, makes them distinct and/or sorts them as required, and assigns them
per-occurrence.

The aggregate *value* shapes `sum(...)`/`count(...)` in the free direction are already
handled by `DerivedResolver` (derive the total from freely-fuzzed items); a sum or count
pinned to a target has no resolver of its own and is left to the residual search.

Generality: the resolver reads the element field and its required shape from the
classifier's `FieldClass`; it never hardcodes a grammar or value set.
"""

from __future__ import annotations

from fandango.constraints.comparison import ComparisonConstraint
from fandango.evolution.algorithm.tablao.classifier import FieldClass
from fandango.evolution.algorithm.tablao.resolvers.base import (
    CollectionResolver,
    GenerationContext,
)
from fandango.language.symbols.non_terminal import NonTerminal


class UniquenessResolver(CollectionResolver):
    """Fills a repeated field so its elements are distinct and/or sorted.

    Responsibility: enforce element-level uniqueness/ordering on one collection field by
    generating per-occurrence values. Reads the required shape (`collection_kind`) and the
    constraints from a `FieldClass`. Holds no grammar state; operates on the context's tree.

    Example:
        resolver = UniquenessResolver(field_class)  # kind == UNIQUENESS
        resolver.apply(ctx, "<item>")  # every <item> occurrence now distinct
    """

    # Bounded attempts to fuzz distinct candidates before falling back to enumeration.
    _MIN_BUDGET = 64
    _PER_ELEMENT_BUDGET = 24

    def __init__(self, field_class: FieldClass) -> None:
        """Initialize from the field's classification.

        Args:
            field_class: The UNIQUENESS classification (carries `collection_kind` and the
                constraints to satisfy).
        """
        self._field_class = field_class
        kind = field_class.collection_kind or "uniqueness"
        self._distinct = "unique" in kind  # "uniqueness" or "unique_sorted"
        self._sorted = "sorted" in kind  # "sortedness" or "unique_sorted"
        self._numeric = self._sort_is_numeric(field_class)

    def apply(self, ctx: GenerationContext, field: str) -> None:
        """Assign distinct and/or sorted values to every occurrence of `field`.

        Best-effort for distinctness: if the element domain cannot supply enough distinct
        values, the field is left with the remaining duplicates (the output then fails its
        constraint, per the soundness fallback). On the satisfiable path
        the field becomes valid by construction.
        """
        nodes = ctx.nodes_of(field)
        count = len(nodes)
        if count == 0:
            return

        if self._distinct:
            values = self._distinct_values(ctx, field, count)
        else:
            values = [str(node) for node in nodes]

        if self._sorted:
            values = self._sort(values)

        # Only reassign if we have exactly one value per occurrence (best-effort guard).
        if len(values) == count:
            ctx.set_field_values(field, values)

    def _distinct_values(
        self, ctx: GenerationContext, field: str, count: int
    ) -> list[str]:
        """Produce up to `count` distinct values parseable into `field`.

        Fuzzes candidates first (respects the grammar's value distribution), then, if the
        sampler keeps colliding, enumerates integer strings as a deterministic fallback so
        digit-shaped fields always reach the target count when feasible.
        """
        symbol = NonTerminal(field)
        seen: list[str] = []
        seen_set: set[str] = set()
        budget = max(self._MIN_BUDGET, self._PER_ELEMENT_BUDGET * count)
        attempts = 0
        while len(seen) < count and attempts < budget:
            candidate = str(ctx.grammar.fuzz(symbol))
            attempts += 1
            if candidate not in seen_set:
                seen_set.add(candidate)
                seen.append(candidate)

        # Deterministic top-up: integer strings that parse into the field.
        k = 0
        limit = count * 100
        while len(seen) < count and k <= limit:
            candidate = str(k)
            k += 1
            if candidate in seen_set:
                continue
            if ctx.grammar.parse(candidate, start=symbol) is not None:
                seen_set.add(candidate)
                seen.append(candidate)
        return seen

    def _sort(self, values: list[str]) -> list[str]:
        """Return `values` ordered to match the constraint's sort (numeric or lexical)."""
        if self._numeric:
            try:
                return sorted(values, key=lambda v: float(v))
            except ValueError:
                pass  # not all numeric after all -> lexical
        return sorted(values)

    @staticmethod
    def _sort_is_numeric(field_class: FieldClass) -> bool:
        """Whether the sortedness constraint compares numeric casts (`int`/`float`)."""
        for constraint in field_class.constraints:
            if isinstance(constraint, ComparisonConstraint):
                sides = f"{constraint._left} {constraint._right}"
                if "int(" in sides or "float(" in sides:
                    return True
        return False
