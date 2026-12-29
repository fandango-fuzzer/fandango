"""
Compile modes into GenerationPlans.

The planner sits between analysis and production: for each class (mode) it classifies the
fields and computes a generation order in which every field is filled after the fields it
depends on. Derived/reference fields therefore always see their sources already resolved.

Ordering uses iterative dependency peeling (a Kahn-style pass): fields whose sources are
all placed are appended next. Residual cycles cannot be peeled; their fields are emitted
together at the end of their component (the residual solver re-solves them jointly, so
their relative order does not matter for correctness).

The planner holds the grammar to validate that referenced fields exist and to find the fields
nested inside other fields. It generates nothing itself.
"""

from __future__ import annotations

import dataclasses

from fandango.evolution.algorithm.tablao.analyzer import Mode
from fandango.evolution.algorithm.tablao.classifier import (
    FieldClass,
    FieldClassifier,
    FieldKind,
)
from fandango.evolution.algorithm.tablao.dependencies import DependencyGraph
from fandango.evolution.algorithm.tablao.plan import GenerationPlan
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode


class Planner:
    """Compiles modes into executable generation plans.

    Responsibility: classification + dependency ordering per class. Pure planning; no
    generation. Validates that every referenced field exists in the grammar.

    Example:
        planner = Planner(grammar)
        plan = planner.create_plan(mode)
        plan.order  # ('<data>', '<len>')  -- source before derived
    """

    def __init__(self, grammar: Grammar) -> None:
        """Initialize with the spec grammar.

        Args:
            grammar: The grammar the modes were derived from.
        """
        self._grammar = grammar
        self._grammar_fields = {nt.name() for nt in grammar.rules}
        self._reached: dict[tuple[str, frozenset[str]], frozenset[str]] = {}

    def create_plan(self, mode: Mode) -> GenerationPlan:
        """Compile one mode into a GenerationPlan.

        Args:
            mode: A disjunctive mode from `ConstraintAnalyzer`.

        Returns:
            A `GenerationPlan` with classified fields and a dependency-respecting order.

        Raises:
            ValueError: If a constraint references a nonterminal absent from the grammar.
        """
        graph = DependencyGraph(mode.constraints)
        classes = FieldClassifier(mode.constraints, graph=graph).classify()

        unknown = set(classes) - self._grammar_fields
        if unknown:
            raise ValueError(
                f"constraints reference unknown nonterminals: {sorted(unknown)}"
            )

        classes = self._nest_lengths(classes)
        extra_deps, live_sources = self._composite_sources(classes)
        nesting = self._nesting(classes)
        for name, before in self._length_sources(classes).items():
            extra_deps[name] = extra_deps.get(name, frozenset()) | before
        order = _dependency_order(classes, extra_deps, nesting)
        for name, before in nesting.items():
            placed = {f for f in before if order.index(f) < order.index(name)}
            if placed:
                extra_deps[name] = extra_deps.get(name, frozenset()) | placed
        residual = frozenset(
            name for name, fc in classes.items() if fc.kind.name == "RESIDUAL"
        )
        return GenerationPlan(
            constraints=mode.constraints,
            soft=mode.soft,
            field_classes=classes,
            order=order,
            residual_fields=residual,
            nonterminals=mode.nonterminals,
            signature=mode.signature,
            extra_dependencies=extra_deps,
            live_sources=live_sources,
        )

    def create_plans(self, modes: list[Mode]) -> list[GenerationPlan]:
        """Compile every mode into a plan (one class each)."""
        return [self.create_plan(mode) for mode in modes]

    def _composite_sources(
        self, classes: dict[str, FieldClass]
    ) -> tuple[dict[str, frozenset[str]], frozenset[str]]:
        """Extra ordering edges and live-read sources from deriving over a COMPOSITE source.

        A derivation like `<crc> == crc32(bytes(<chunk>))` lists `<chunk>` as its source, but
        if another resolved field is a LEAF *inside* `<chunk>` (`<ctype>` under it), two things
        must hold: the CRC must be ordered (and re-decoded) after that leaf, and `<chunk>` must
        be read from the live tree when the CRC is computed (a value recorded for `<chunk>`
        before `<ctype>` was rewritten is stale). The dependency graph only sees the
        constraint's direct references, so we expand each source to the resolved fields
        reachable beneath it in the grammar.

        Returns:
            `(extra, live)` where `extra` maps a derived field -> the leaf fields it must be
            ordered after (besides its own `FieldClass.sources`), and `live` is the set of
            composite source fields to read live (never from a recording). Both empty when no
            source is a composite containing another resolved field.
        """
        extra: dict[str, frozenset[str]] = {}
        live: set[str] = set()
        universe = frozenset(classes)
        for name, fc in classes.items():
            added: set[str] = set()
            for source in fc.sources:
                leaves = {
                    leaf
                    for leaf in self._reachable_fields(source, universe)
                    if leaf != name
                }
                if leaves:
                    added |= leaves
                    live.add(source)
            if added:
                extra[name] = frozenset(added)
        return extra, frozenset(live)

    def _nest_lengths(self, classes: dict[str, FieldClass]) -> dict[str, FieldClass]:
        """Attach to each CARDINALITY field the length bounds of the fields nested in it.

        A field whose length bound reads a field nested inside it cannot be built before that
        field is known, so it becomes RESIDUAL (and so does a field whose bound reads it).
        """
        universe = frozenset(classes)
        result = dict(classes)
        changed = True
        while changed:
            changed = False
            for name, fc in result.items():
                if fc.kind is not FieldKind.CARDINALITY:
                    continue
                inside = self._reachable_fields(name, universe)
                if any(
                    source in inside
                    or (source in result and result[source].kind is FieldKind.RESIDUAL)
                    for source in fc.sources
                ):
                    result[name] = FieldClass(
                        field=name,
                        kind=FieldKind.RESIDUAL,
                        constraints=fc.constraints,
                        sources=fc.sources,
                    )
                    changed = True
        for name, fc in result.items():
            if fc.kind is not FieldKind.CARDINALITY:
                continue
            inside = self._reachable_fields(name, universe)
            nested = tuple(
                bound
                for inner in sorted(inside)
                if result[inner].kind is FieldKind.CARDINALITY
                for bound in result[inner].length_bounds
                if not (bound.sources & (inside | {name}))
            )
            if nested:
                result[name] = dataclasses.replace(fc, nested_bounds=nested)
        return result

    def _length_sources(
        self, classes: dict[str, FieldClass]
    ) -> dict[str, frozenset[str]]:
        """Ordering edges: a CARDINALITY field follows the fields read by its nested bounds,
        which give the lengths of its elements (except fields nested inside it)."""
        universe = frozenset(classes)
        extra: dict[str, frozenset[str]] = {}
        for name, fc in classes.items():
            if fc.kind is not FieldKind.CARDINALITY or not fc.nested_bounds:
                continue
            inside = self._reachable_fields(name, universe)
            before = frozenset(
                source
                for bound in fc.nested_bounds
                for source in bound.sources
                if source in universe and source not in inside and source != name
            )
            if before:
                extra[name] = before
        return extra

    def _nesting(self, classes: dict[str, FieldClass]) -> dict[str, frozenset[str]]:
        """Containment edges: field -> the constructed fields whose subtree contains it.

        Filling a field rewrites its whole subtree, so a field nested inside a constructed
        field is filled after it (a presence wrapper `<palette> ::= <plte>?` before the
        palette's length and CRC). FREE and RESIDUAL fields rewrite nothing during the field
        pass and add no edge.
        """
        universe = frozenset(classes)
        writers = (FieldKind.FREE, FieldKind.RESIDUAL)
        nesting: dict[str, set[str]] = {}
        for name, fc in classes.items():
            if fc.kind in writers:
                continue
            for inner in self._reachable_fields(name, universe):
                if inner != name:
                    nesting.setdefault(inner, set()).add(name)
        return {name: frozenset(outer) for name, outer in nesting.items()}

    def _reachable_fields(self, root: str, universe: frozenset[str]) -> frozenset[str]:
        """Names in `universe` reachable beneath `root`'s grammar subtree (excludes `root`).

        Walks the grammar node graph from `root`'s rule, expanding each nonterminal once
        (cycle-safe for recursive grammars), and collects the nonterminal names that are also
        resolved fields. Used to turn a composite derivation source into leaf ordering edges.
        """
        if root not in self._grammar_fields:
            return frozenset()
        # The orderings ask for the same field several times a plan (ICC: 4,191 walks of
        # the grammar at start-up, a tenth of it).
        known = self._reached.get((root, universe))
        if known is not None:
            return known
        result: set[str] = set()
        expanded = {root}
        stack = [self._grammar[root]]
        while stack:
            node = stack.pop()
            for child in node.descendents(self._grammar):
                if isinstance(child, NonTerminalNode):
                    cname = child.symbol.name()
                    if cname in universe:
                        result.add(cname)
                    if cname not in expanded:
                        expanded.add(cname)
                        stack.append(child)
                else:
                    stack.append(child)
        result.discard(root)
        self._reached[(root, universe)] = frozenset(result)
        return self._reached[(root, universe)]


def _dependency_order(
    classes: dict[str, FieldClass],
    extra_sources: dict[str, frozenset[str]] | None = None,
    nesting: dict[str, frozenset[str]] | None = None,
) -> tuple[str, ...]:
    """Order fields so each appears after all of its in-set sources.

    Args:
        classes: field -> FieldClass (carries `.sources`).
        extra_sources: ordering-only edges (field -> fields it must follow) beyond each
            field's own `.sources`, e.g. the leaf fields nested under a composite derivation
            source. Never read by resolvers; used purely to break stale-derivation ties.
        nesting: containment edges (field -> constructed fields containing it). Each is kept
            unless it closes a cycle with the edges above and the containment edges kept
            before it (a container derived from a field inside it is filled after that field).

    Returns:
        A tuple of field names. Sources precede dependents; unpeelable cyclic fields are
        appended in sorted order at the end.
    """
    extra_sources = extra_sources or {}
    fields = set(classes)
    edges: dict[str, set[str]] = {
        name: (set(classes[name].sources) | set(extra_sources.get(name, frozenset())))
        & fields
        for name in fields
    }

    def reaches(start: str, goal: str) -> bool:
        """Whether `start` must follow `goal` through the current edges."""
        stack, seen = [start], {start}
        while stack:
            node = stack.pop()
            if node == goal:
                return True
            for nxt in edges[node] - seen:
                seen.add(nxt)
                stack.append(nxt)
        return False

    for inner in sorted(nesting or {}):
        if inner not in fields:
            continue
        assert nesting is not None  # it names `inner`
        for outer in sorted(nesting[inner]):
            if (
                outer in fields
                and outer not in edges[inner]
                and not reaches(outer, inner)
            ):
                edges[inner].add(outer)

    def sources_of(name: str) -> set[str]:
        return edges[name]

    placed: list[str] = []
    placed_set: set[str] = set()
    remaining = set(fields)

    while remaining:
        ready = sorted(name for name in remaining if sources_of(name) <= placed_set)
        if not ready:
            # The rest form a dependency cycle (all residual); append deterministically.
            placed.extend(sorted(remaining))
            break
        for name in ready:
            placed.append(name)
            placed_set.add(name)
            remaining.discard(name)

    return tuple(placed)
