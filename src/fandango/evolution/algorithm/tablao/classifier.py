"""
Assign each field a resolver kind within a mode.

The classifier turns dependency facts into a per-field decision: how will the producer
fill this nonterminal? Each field is assigned a `FieldKind` and the supporting data the
planner/resolver needs.

Kinds:
  FREE      -- no direct constraint; fuzz from the grammar (also pure derivation sources).
  DOMAIN    -- single-field non-deriving constraint(s) only (`int(<x>) > 5`, `<m> in S`).
  DERIVED   -- the unique one-directional derive target of one constraint, with no other
               constraint touching it (`<len>` in `int(<len>) == len(<data>)`).
  REFERENCE -- a bare def-use link (`<use> == <decl>`); value copied from a partner field.
  RESIDUAL  -- everything else: cycles, opaque multi-field coupling, over-constrained
               fields, or links without a constructive resolver. Handled by the residual
               solver.

UNIQUENESS is assigned to a single repeated field constrained to have distinct and/or
sorted elements (`len(set(...)) == len(...)`, `[...] == sorted(...)`); a specialized
collection resolver fills it. ELEMENT_DERIVE is a repeated field whose every occurrence is
derived from its own siblings inside a `forall`, and CARDINALITY a field whose only
constraints bound its length. No field is classified AGGREGATE: a sum or count composition
falls through to RESIDUAL.

Soundness over completeness: any field whose satisfaction we cannot prove
with a fast resolver is RESIDUAL. We never assign a fast kind that might emit invalid
output. The cost of being wrong-conservative is speed, never validity.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.dependencies import (
    ConstraintDeps,
    DependencyGraph,
    LengthBound,
    length_bound,
)


class FieldKind(enum.Enum):
    """How the producer will fill a field. See module docstring."""

    FREE = "free"
    DOMAIN = "domain"
    DERIVED = "derived"
    REFERENCE = "reference"
    AGGREGATE = "aggregate"
    UNIQUENESS = "uniqueness"
    ELEMENT_DERIVE = "element_derive"
    CARDINALITY = "cardinality"
    RESIDUAL = "residual"


@dataclass(frozen=True)
class FieldClass:
    """The classification decision for one field.

    Attributes:
        field: The nonterminal name.
        kind: Its assigned `FieldKind`.
        constraints: Constraints relevant to filling this field (the deriving constraint
            for DERIVED, the link for REFERENCE, the domain constraints for DOMAIN, the
            coupled block for RESIDUAL). Empty for FREE.
        sources: Fields that must be filled before this one (its dependencies). For
            DERIVED, the fields read to compute the value; for REFERENCE, the partner.
        partner: For REFERENCE, the field this one copies from; otherwise None.
        collection_kind: For UNIQUENESS, the element shape to enforce ("uniqueness",
            "sortedness", or "unique_sorted"); otherwise None.
        cardinality: For CARDINALITY, the first constant `(op, n)` length bound (`len(<f>) op
            n`); None otherwise, and None when every bound is an expression.
        length_bounds: For CARDINALITY, every length bound on the field, constant or an
            expression over other fields (`len(bytes(<row>)) == f(<width>)`). An expression
            bound's fields are in `sources`, so they are filled first.
        nested_bounds: For CARDINALITY, the length bounds of the fields nested inside this one
            (set by the planner). A repetition whose elements contain them gets its element
            count from them, before the nested fields are filled.
    """

    field: str
    kind: FieldKind
    constraints: tuple[Constraint, ...] = ()
    sources: frozenset[str] = frozenset()
    partner: str | None = None
    collection_kind: str | None = None
    cardinality: tuple[str, int] | None = None
    length_bounds: tuple[LengthBound, ...] = ()
    nested_bounds: tuple[LengthBound, ...] = ()


def _merge_collection_kinds(kinds: Iterable[Any]) -> str:
    """Combine the collection kinds of several constraints on one field.

    Distinctness and ordering can be imposed by separate constraints on the same field;
    the resolver must honor both. Any "set" requirement plus any "sorted" requirement
    becomes "unique_sorted".
    """
    kind_set = set(kinds)
    wants_unique = bool(kind_set & {"uniqueness", "unique_sorted"})
    wants_sorted = bool(kind_set & {"sortedness", "unique_sorted"})
    if wants_unique and wants_sorted:
        return "unique_sorted"
    return "uniqueness" if wants_unique else "sortedness"


# Internal per-(constraint, field) role.
class _Role(enum.Enum):
    TARGET = "target"  # field is the one-directional derive target
    SOURCE = "source"  # field is read to derive another field
    SELF = "self"  # single-field non-deriving constraint on this field
    LINK = "link"  # field is a member of a bidirectional equality link
    COUPLED = "coupled"  # opaque multi-field constraint
    LENGTH = "length"  # field's length is bounded by an expression over other fields


class FieldClassifier:
    """Assigns a `FieldKind` to every field referenced in a mode.

    Responsibility: pure decision-making over dependency facts. Builds (or accepts) a
    `DependencyGraph`, then classifies each referenced field. Fields not referenced by any
    constraint are FREE and are left for the planner to add against the grammar.

    Example:
        classifier = FieldClassifier(mode.constraints)
        classes = classifier.classify()
        classes["<len>"].kind  # FieldKind.DERIVED
    """

    def __init__(
        self,
        constraints: tuple[Constraint, ...] | list[Constraint],
        *,
        graph: DependencyGraph | None = None,
    ) -> None:
        """Initialize the classifier.

        Args:
            constraints: The mode's hard constraints.
            graph: An optional prebuilt dependency graph (built from `constraints` if
                omitted). Allows reuse when the planner already has one.
        """
        self._constraints = tuple(constraints)
        self._graph = graph if graph is not None else DependencyGraph(constraints)

    def classify(self) -> dict[str, FieldClass]:
        """Classify every referenced field.

        Returns:
            A mapping field-name -> `FieldClass` for every field referenced by the mode's
            constraints. Unreferenced grammar fields are not included (they are FREE).
        """
        cyclic = self._graph.cyclic_fields()
        result: dict[str, FieldClass] = {}
        for field in self._graph.fields:
            result[field] = self._classify_field(field, cyclic)
        # A length bound read from a residual field is only known after the residual search,
        # which runs last, so a field bounded by one is residual too (to a fixed point).
        changed = True
        while changed:
            changed = False
            for field, fc in result.items():
                if fc.kind is FieldKind.CARDINALITY and any(
                    result[source].kind is FieldKind.RESIDUAL
                    for source in fc.sources
                    if source in result
                ):
                    roles = [
                        (self._role(dep, field), dep)
                        for dep in self._graph.deps
                        if field in dep.referenced
                    ]
                    result[field] = self._residual(field, roles)
                    changed = True
        return result

    def _classify_field(self, field: str, cyclic: frozenset[str]) -> FieldClass:
        """Decide the kind of a single field from its roles across all constraints."""
        roles: list[tuple[_Role, ConstraintDeps]] = [
            (self._role(dep, field), dep)
            for dep in self._graph.deps
            if field in dep.referenced
        ]
        role_set = {role for role, _dep in roles}

        # Cycles and opaque coupling are always residual (sound fallback).
        if field in cyclic or _Role.COUPLED in role_set:
            return self._residual(field, roles)

        # ELEMENT_DERIVE: a repeated field whose every occurrence is derived from its own
        # siblings (`forall <s> in <coll>: str(<s>.<this>) == EXPR(<s>.<src>)`). Detected
        # ahead of UNIQUENESS (which also carries a collection_kind) and DERIVED (this is a
        # per-occurrence derivation, not a single scalar value). The element resolver fills
        # each occurrence; its sibling sources stay FREE. A field read by another constraint
        # too (a TAR member's size, which the member's checksum covers) stays one.
        constraining = [(role, dep) for role, dep in roles if role is not _Role.SOURCE]
        element_deps = [
            dep
            for _role, dep in constraining
            if dep.collection_kind == "element_derive" and dep.collection_field == field
        ]
        if element_deps and len(constraining) == len(element_deps):
            return FieldClass(
                field=field,
                kind=FieldKind.ELEMENT_DERIVE,
                constraints=tuple(dep.constraint for dep in element_deps),
                sources=frozenset(
                    source for dep in element_deps for source in dep.sources_for(field)
                ),
            )

        # UNIQUENESS: a single repeated field constrained to distinct/sorted elements.
        # Detected ahead of DOMAIN because the shape (`len(set(<x>)) == len(<x>)`) looks
        # like a self-constraint but cannot be satisfied by domain sampling.
        collection_deps = [
            dep
            for _role, dep in roles
            if dep.collection_kind is not None and dep.collection_field == field
        ]
        if collection_deps and len(roles) == len(collection_deps):
            return FieldClass(
                field=field,
                kind=FieldKind.UNIQUENESS,
                constraints=tuple(dep.constraint for dep in collection_deps),
                collection_kind=_merge_collection_kinds(
                    dep.collection_kind for dep in collection_deps
                ),
            )

        # CARDINALITY: the field's only *constraining* roles pin its LENGTH (`len(<f>) op n`).
        # Detected ahead of DOMAIN because the shape is a self-constraint that domain value
        # sampling cannot satisfy (it must control the field's length, not its value). SOURCE
        # roles are ignored here: being read to derive another field (e.g. <rdata> feeding a
        # length <rdlen>) does not constrain this field's own length.
        # A bound may also be an expression over other fields filled first (`len(bytes(<row>))
        # == f(<width>)`); those fields are read, so their role is SOURCE.
        cardinality_deps = [
            dep
            for _role, dep in constraining
            if (dep.cardinality is not None and dep.cardinality[0] == field)
            or (dep.length is not None and dep.length.field == field)
        ]
        if cardinality_deps and len(constraining) == len(cardinality_deps):
            constant = next(
                (
                    dep.cardinality
                    for dep in cardinality_deps
                    if dep.cardinality is not None
                ),
                None,
            )
            bounds = tuple(
                bound
                for bound in (length_bound(dep.constraint) for dep in cardinality_deps)
                if bound is not None
            )
            return FieldClass(
                field=field,
                kind=FieldKind.CARDINALITY,
                constraints=tuple(dep.constraint for dep in cardinality_deps),
                sources=frozenset(
                    source for bound in bounds for source in bound.sources
                ),
                cardinality=None if constant is None else (constant[1], constant[2]),
                length_bounds=bounds,
            )
        if _Role.LENGTH in role_set:
            # An expression length bound together with another kind of constraint.
            return self._residual(field, roles)

        target_deps = [dep for role, dep in roles if role is _Role.TARGET]
        link_deps = [dep for role, dep in roles if role is _Role.LINK]
        self_deps = [dep for role, dep in roles if role is _Role.SELF]

        # DERIVED: the unique derive target of exactly one constraint, nothing else on it.
        if len(target_deps) == 1 and not link_deps and not self_deps:
            dep = target_deps[0]
            return FieldClass(
                field=field,
                kind=FieldKind.DERIVED,
                constraints=(dep.constraint,),
                sources=dep.sources_for(field),
            )

        # REFERENCE: a single equality link (def-use `str(<u>)==str(<d>)` or invertible
        # mirror `int(<a>)==int(<b>)`) and nothing else. One field becomes the anchor and
        # the other copies it; the producer's repair pass applies the constraint's
        # suggestion to make the equality hold structurally.
        if len(link_deps) == 1 and not target_deps and not self_deps:
            dep = link_deps[0]
            partner = next(iter(dep.derive_targets - {field}), None)
            return FieldClass(
                field=field,
                kind=FieldKind.REFERENCE,
                constraints=(dep.constraint,),
                sources=frozenset({partner}) if partner else frozenset(),
                partner=partner,
            )

        # DOMAIN: only single-field non-deriving constraints constrain this field.
        if self_deps and not target_deps and not link_deps:
            return FieldClass(
                field=field,
                kind=FieldKind.DOMAIN,
                constraints=tuple(dep.constraint for dep in self_deps),
            )

        # FREE: the field only ever appears as a derivation source (read, not constrained).
        if role_set <= {_Role.SOURCE}:
            return FieldClass(field=field, kind=FieldKind.FREE)

        # Anything else (over-constrained, unoptimized links) -> residual.
        return self._residual(field, roles)

    @staticmethod
    def _residual(field: str, roles: list[tuple[_Role, ConstraintDeps]]) -> FieldClass:
        """Build a RESIDUAL classification carrying every constraint touching the field."""
        constraints = tuple(dep.constraint for _role, dep in roles)
        sources = frozenset(
            src for _role, dep in roles for src in dep.referenced if src != field
        )
        return FieldClass(
            field=field,
            kind=FieldKind.RESIDUAL,
            constraints=constraints,
            sources=sources,
        )

    @staticmethod
    def _role(dep: ConstraintDeps, field: str) -> _Role:
        """Determine the role a field plays in one constraint."""
        if dep.opaque:
            return _Role.COUPLED
        if dep.length is not None:
            return _Role.LENGTH if field == dep.length.field else _Role.SOURCE
        if dep.is_link and field in dep.derive_targets:
            return _Role.LINK
        if not dep.is_link and len(dep.derive_targets) == 1:
            (target,) = tuple(dep.derive_targets)
            if field == target:
                return _Role.TARGET
            return _Role.SOURCE  # field is read to compute the target
        if not dep.derive_targets:
            if dep.referenced == {field}:
                return _Role.SELF
            return _Role.COUPLED
        return _Role.COUPLED
