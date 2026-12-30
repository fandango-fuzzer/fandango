"""
Compute a field's value from its sources.

The DerivedResolver realizes the correct-by-construction core: for a constraint like
`int(<len>) == len(str(<data>))`, it evaluates the *other* side against the already-filled
source fields and assigns the result to the target (inverting the target's wrapper). No
search, no checking: the result satisfies the constraint by construction.

It generalizes Fandango's `EqualComparisonSuggestion` past the bare-`==` case to the
bounded invertible-wrapper whitelist (`int`, `str`, `float`, `bytes`, bare) shared with the
dependency analyzer.

Binary derivations (length/checksum/offset fields, e.g. `<len> == len(bytes(<data>))
.to_bytes(4, 'big')` or `<crc> == zlib.crc32(bytes(<data>)).to_bytes(4, 'big')`) work the
same way: the source is bound as a value that coerces with `bytes()`/`int()`/`str()`/`len()`
exactly like a `DerivationTree`, and a `bytes` result is returned as raw bytes, which
`set_field` parses into the byte field.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

from fandango.constraints.comparison import ComparisonConstraint
from fandango.evolution.algorithm.tablao.classifier import FieldClass
from fandango.evolution.algorithm.tablao.dependencies import (
    _INVERTIBLE_WRAPPERS,
    _single_nt_side,
)
from fandango.evolution.algorithm.tablao.resolvers.base import (
    GenerationContext,
    Resolver,
    align_sources,
)
from fandango.language.tree import DerivationTree


class _SourceValue:
    """A resolved field's value bound into a derivation's eval, coercible like a tree node.

    A `DerivationTree` source supports `bytes()`/`int()`/`str()`/`len()` directly, so a free
    source is bound as its node. An *already resolved* source (a derived chain, or the string
    fast-path where the node is not rewritten) only has a recorded string or bytes value; this
    adapter wraps it so the same coercions work, converting between the two with Fandango's
    byte<->string mapping (latin-1). A
    specification function that walks the source's tree (WAV's `has(<FORMATCHUNK>,
    '<padding>')`) reads the live node, which `node` returns when it is first needed.
    """

    __slots__ = ("_v", "_node")

    def __init__(self, v: str | bytes, node: Callable[[], Any] | None = None) -> None:
        self._v = v
        self._node = node

    def __getattr__(self, name: str) -> Any:
        node = self._node() if self._node is not None else None
        if node is None:
            raise AttributeError(name)
        return getattr(node, name)

    def __str__(self) -> str:
        v = self._v
        return v.decode("latin-1") if isinstance(v, (bytes, bytearray)) else v

    def __bytes__(self) -> bytes:
        v = self._v
        return bytes(v) if isinstance(v, (bytes, bytearray)) else v.encode("latin-1")

    def __int__(self) -> int:
        return int(str(self))

    def __float__(self) -> float:
        return float(str(self))

    def __index__(self) -> int:
        return int(str(self))

    def __len__(self) -> int:
        # The length of a tree is the number of its children, not that of its value.
        node = self._node() if self._node is not None else None
        return len(self._v if node is None else node)

    def __getitem__(self, item: Any) -> Any:
        node = self._node() if self._node is not None else None
        return (self._v if node is None else node)[item]


class DerivedResolver(Resolver):
    """Computes a derived field's value by evaluating the constraint's other side.

    Responsibility: evaluate the non-target side of an `==` constraint against the current
    tree's source fields and return the string the target must take. Assumes the target is
    a single nonterminal with an invertible wrapper (guaranteed by the classifier).

    Example:
        # int(<len>) == len(str(<data>)), <data> already "xxyy" -> returns "4"
        DerivedResolver(field_class).value(ctx, "<len>")
    """

    def __init__(self, field_class: FieldClass) -> None:
        """Initialize with the DERIVED-classified field (its deriving constraint)."""
        if not field_class.constraints:
            raise ValueError("DerivedResolver requires a deriving constraint")
        self._fc = field_class

    def value(self, ctx: GenerationContext, field: str) -> str | bytes | None:
        """Compute the target field's value from the other side of its constraint.

        Returns:
            The string to assign, or None if the constraint shape is unexpectedly not a
            derivable comparison (sound fallback: leave the field fuzzed). A `bytes` result
            (binary length/checksum/offset) is returned as raw bytes so the byte field's
            symbol parses it as bytes and round-trips exactly.
        """
        constraint = self._fc.constraints[0]
        if not isinstance(constraint, ComparisonConstraint):
            return None

        other_expr, other_searches = self._other_side(constraint, field)
        if other_expr is None:
            return None

        local_vars = dict(constraint.local_variables)
        for placeholder, search in other_searches.items():
            access_points = search.get_access_points()
            if not access_points:
                return None
            source = access_points[0].name()
            # Bind the source so the expression's coercions (`bytes()`/`int()`/`str()`/`len()`)
            # behave as in a real constraint evaluation. An already-resolved source (derived
            # chain, or the string fast-path where the node is not rewritten) is the source of
            # truth, wrapped so bytes/int/str all work; a free source binds its tree node
            # directly (a DerivationTree already supports those coercions). So does a bit
            # field that does not fill whole bytes: it has no string or bytes value, and what
            # is recorded for it is its tree.
            resolved = ctx.resolved_value(source)
            if resolved is not None and not isinstance(resolved, DerivationTree):
                local_vars[placeholder] = _SourceValue(
                    resolved,
                    cast(Any, lambda source=source: ctx.node_of(source)),
                )
            else:
                node = ctx.node_of(source)
                if node is None:
                    return None
                local_vars[placeholder] = node

        value = constraint.eval(other_expr, constraint.global_variables, local_vars)
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
        return str(value)

    def align(self, ctx: GenerationContext, field: str) -> bool:
        """`align_sources` for the field's constraint."""
        constraint = self._fc.constraints[0]
        if not isinstance(constraint, ComparisonConstraint):
            return False
        expression, searches = self._other_side(constraint, field)
        return expression is not None and align_sources(
            ctx, constraint, field, expression, searches
        )

    @staticmethod
    def _other_side(
        constraint: ComparisonConstraint, field: str
    ) -> tuple[str | None, dict[Any, Any]]:
        """Return the (expression, searches) of the side NOT being derived.

        Identifies which side is the invertible single-nonterminal target matching
        `field`, and returns the opposite side to evaluate.
        """
        left = _single_nt_side(constraint._left, constraint._left_searches)
        right = _single_nt_side(constraint._right, constraint._right_searches)

        left_is_target = (
            left is not None and left[0] == field and left[1] in _INVERTIBLE_WRAPPERS
        )
        right_is_target = (
            right is not None and right[0] == field and right[1] in _INVERTIBLE_WRAPPERS
        )
        if left_is_target:
            return constraint._right, constraint._right_searches
        if right_is_target:
            return constraint._left, constraint._left_searches
        return None, {}
