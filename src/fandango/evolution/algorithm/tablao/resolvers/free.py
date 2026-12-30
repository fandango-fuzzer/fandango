"""The no-op resolver for unconstrained fields."""

from __future__ import annotations

from fandango.evolution.algorithm.tablao.resolvers.base import (
    GenerationContext,
    Resolver,
)


class FreeResolver(Resolver):
    """Leaves a field at its freely-fuzzed value.

    Free fields carry no constraint, so the skeleton tree's fuzzed value is already valid.
    Returning None tells the producer to keep it (and record it, so downstream derived /
    reference fields can read it).
    """

    def value(self, ctx: GenerationContext, field: str) -> str | None:
        """Always None: keep the fuzzed value."""
        return None
