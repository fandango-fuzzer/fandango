"""
Fill a def-use field by copying its partner's value.

For an equality link `str(<use>) == str(<decl>)` (def-use) or `int(<a>) == int(<b>)`
(mirror), one field is the anchor (freely generated, the "definition") and the other copies
it (the "use"). The producer processes fields in plan order; whichever partner resolves
first is the anchor:
  - if the partner is already resolved, take its value (the equality then holds by
    construction, since the link compares values);
  - otherwise return None, leaving this field freely fuzzed (the anchor); the producer
    records its value for the partner to copy.

This is exactly where a GA is weakest (a random use almost never matches a random def) and
where constructive generation is trivial. Def-use inside nested scopes (each use matching
its own declaration) has no single partner and is left to the residual search.
"""

from __future__ import annotations

from fandango.evolution.algorithm.tablao.classifier import FieldClass
from fandango.evolution.algorithm.tablao.resolvers.base import (
    GenerationContext,
    Resolver,
)
from fandango.language.tree import DerivationTree


class ReferenceResolver(Resolver):
    """Copies a def-use/mirror field's value from its already-resolved partner.

    Example:
        # str(<use>) == str(<decl>): once <decl> resolves to "ab", returns "ab" for <use>.
        ReferenceResolver(field_class).value(ctx, "<use>")
    """

    def __init__(self, field_class: FieldClass) -> None:
        """Initialize with the classified field (carrying its partner)."""
        self._fc = field_class

    def value(
        self, ctx: GenerationContext, field: str
    ) -> str | bytes | DerivationTree | None:
        """Copy the partner's value (raw bytes for a byte field) if resolved; else None."""
        partner = self._fc.partner
        if partner is None:
            return None
        return ctx.resolved_value(partner)
