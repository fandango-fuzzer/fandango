"""
Map a classified field to its resolver.

Selection is pure: it allocates a fresh resolver per call and holds no state. DERIVED, DOMAIN,
REFERENCE, UNIQUENESS, ELEMENT_DERIVE and CARDINALITY fields get their dedicated resolver;
FREE and RESIDUAL fields (RESIDUAL is handled by the search after the field pass) keep the
field's current value, so the shared `FreeResolver` is returned.
"""

from __future__ import annotations

from fandango.evolution.algorithm.tablao.classifier import FieldClass, FieldKind
from fandango.evolution.algorithm.tablao.resolvers.aggregate import UniquenessResolver
from fandango.evolution.algorithm.tablao.resolvers.base import Resolver
from fandango.evolution.algorithm.tablao.resolvers.cardinality import (
    CardinalityResolver,
    LengthResolver,
)
from fandango.evolution.algorithm.tablao.resolvers.derived import DerivedResolver
from fandango.evolution.algorithm.tablao.resolvers.domain import DomainResolver
from fandango.evolution.algorithm.tablao.resolvers.element import ElementDeriveResolver
from fandango.evolution.algorithm.tablao.resolvers.free import FreeResolver
from fandango.evolution.algorithm.tablao.resolvers.reference import ReferenceResolver

# FREE and RESIDUAL fields keep their current value here (RESIDUAL is fixed later by the
# ResidualSolver post-pass), so a single shared no-op resolver is enough for both.
_FREE = FreeResolver()


def resolver_for(field_class: FieldClass, *, weighted: bool = False) -> Resolver:
    """Return the resolver that fills `field_class`.

    With `weighted`, a CARDINALITY field chooses among its rule's alternatives in proportion
    to the strings of the required length they derive (`counting.py`).
    """
    kind = field_class.kind
    if kind is FieldKind.DERIVED:
        return DerivedResolver(field_class)
    if kind is FieldKind.DOMAIN:
        return DomainResolver(field_class)
    if kind is FieldKind.REFERENCE:
        return ReferenceResolver(field_class)
    if kind is FieldKind.UNIQUENESS:
        return UniquenessResolver(field_class)
    if kind is FieldKind.ELEMENT_DERIVE:
        return ElementDeriveResolver(field_class)
    if kind is FieldKind.CARDINALITY:
        # A single constant bound on the field's serialized length keeps the value-based
        # resolver. Bounds over other fields, child counts (`len(<x>)`) and containers of other
        # bounded fields are fitted per occurrence on the tree.
        if (
            field_class.sources
            or field_class.cardinality is None
            or field_class.nested_bounds
            or any(bound.wrapper == "len(X)" for bound in field_class.length_bounds)
        ):
            return LengthResolver(field_class, weighted=weighted)
        return CardinalityResolver(field_class, weighted=weighted)
    return _FREE
