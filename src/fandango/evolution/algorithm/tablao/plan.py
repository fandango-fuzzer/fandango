"""
The compiled GenerationPlan for one class.

A `GenerationPlan` is the analysis output the producer executes: per-field resolver
classifications plus a dependency-respecting order in which to fill them. One plan per
class (mode). It is a plain value object; it holds no grammar and runs nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from fandango.constraints.constraint import Constraint
from fandango.constraints.soft import SoftValue
from fandango.evolution.algorithm.tablao.classifier import FieldClass, FieldKind


@dataclass
class GenerationPlan:
    """A dependency-ordered generation plan for one class.

    Attributes:
        constraints: The class's hard constraints (its mode).
        soft: Soft objectives, shared across classes.
        field_classes: field name -> `FieldClass` for every constrained field.
        order: Field names in an order where each field appears after all the fields it
            depends on (its sources). Fields in a residual cycle are grouped at the end of
            their component. Only constrained fields appear; unconstrained grammar fields
            are FREE and filled wherever the producer meets them.
        residual_fields: Fields assigned to the residual solver.
        nonterminals: All nonterminals referenced by the class's constraints.
        signature: The mode's canonical signature (class identity).
        extra_dependencies: Ordering-only edges (field -> fields it must follow / be
            recomputed after) beyond each field's own `FieldClass.sources`. Holds the leaf
            fields nested under a composite derivation source (`<crc>` over `bytes(<chunk>)`
            must follow every resolved field inside `<chunk>`). Used for generation ordering
            and the incremental-redecode dependents map; never read by a resolver to fetch a
            value.
        live_sources: Composite source fields that must always be read from the live tree,
            never from a recorded value. A composite recorded before a nested leaf is rewritten
            goes stale; flagging it here suppresses the recording so derived fields read the
            up-to-date subtree.
    """

    constraints: tuple[Constraint, ...]
    soft: tuple[SoftValue, ...]
    field_classes: Mapping[str, FieldClass]
    order: tuple[str, ...]
    residual_fields: frozenset[str]
    nonterminals: frozenset[str]
    signature: tuple[str, ...] = field(default=())
    extra_dependencies: Mapping[str, frozenset[str]] = field(default_factory=dict)
    live_sources: frozenset[str] = frozenset()

    def kind_of(self, field_name: str) -> FieldKind:
        """Return the resolver kind for a field (FREE if unconstrained)."""
        fc = self.field_classes.get(field_name)
        return fc.kind if fc is not None else FieldKind.FREE

    @property
    def is_all_free(self) -> bool:
        """True if no field is constrained (the plan is plain grammar fuzzing)."""
        return not self.field_classes
