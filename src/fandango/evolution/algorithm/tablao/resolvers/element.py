"""
Per-element derivation inside a `forall`.

Some constraints do not derive one scalar field but derive a field of *every element* of a
repeated collection from that element's own siblings. The canonical shape is a data
sub-block's length byte:

    forall <s> in <subblock>:
        str(<s>.<sb_len>) == chr(len(bytes(<s>.<sb_data>)))

Each `<subblock>`'s `<sb_len>` is a closed-form function of that same block's `<sb_data>`, so
the whole quantifier is satisfiable by construction: walk the collection, evaluate the
non-target side against each element, and assign the result to that element's target field.
This replaces the residual hill-climb (which re-fuzzes one occurrence at a time and rarely
frames every block correctly) with a single constructive pass.

`ElementDeriveResolver` reuses `DerivedResolver`'s evaluation machinery (`_SourceValue`,
`_INVERTIBLE_WRAPPERS`) but binds the sources *per element*, with the quantifier's bound
variable in scope, and rewrites that element's target node directly.

Generality: the target field, the bound variable, the collection search, and the deriving
expression are all read from the constraint; no grammar or value set is hardcoded.
"""

from __future__ import annotations

from typing import Any

from fandango.constraints.comparison import ComparisonConstraint
from fandango.evolution.algorithm.tablao.classifier import FieldClass
from fandango.evolution.algorithm.tablao.dependencies import (
    _INVERTIBLE_WRAPPERS,
    _single_nt_side,
)
from fandango.evolution.algorithm.tablao.resolvers.base import (
    CollectionResolver,
    GenerationContext,
    _unaligned,
)
from fandango.evolution.algorithm.tablao.resolvers.derived import _SourceValue
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.tree import DerivationTree


class ElementDeriveResolver(CollectionResolver):
    """Derives a per-element field of every collection occurrence from its siblings.

    Responsibility: satisfy a `forall <s> in <coll>: <wrap>(<s>.<target>) == EXPR(<s>.<src>)`
    constructively. For each element matched by the quantifier's search, it evaluates the
    non-target side with that element in scope and assigns the value to the element's target
    node. Reads the target field, bound variable, search, and expression from the forall
    constraint carried on its `FieldClass`; holds no grammar state.

    Example:
        resolver = ElementDeriveResolver(field_class)  # kind == ELEMENT_DERIVE
        resolver.apply(ctx, "<sb_len>")  # every sub-block's length byte now matches its data
    """

    def __init__(self, field_class: FieldClass) -> None:
        """Initialize from the field's classification.

        Each element's target node takes the derived subtree's children in place, so the
        elements are quantified once and no replacement copies the whole tree.

        Args:
            field_class: The ELEMENT_DERIVE classification, carrying the `forall` constraint
                as its single relevant constraint.

        Raises:
            ValueError: If the classification carries no constraint.
        """
        if not field_class.constraints:
            raise ValueError("ElementDeriveResolver requires the forall constraint")
        self._forall = field_class.constraints[0]

    def apply(self, ctx: GenerationContext, field: str) -> None:
        """Fill every occurrence of `field` by deriving it from that element's siblings.

        Best-effort and sound: an element whose sources cannot be bound, or whose derived
        value cannot be parsed into the target symbol, is left unchanged, so a malformed body
        never raises.
        """
        body = getattr(self._forall, "statement", None)
        search = getattr(self._forall, "search", None)
        bound = getattr(self._forall, "bound", None)
        if (
            not isinstance(body, ComparisonConstraint)
            or search is None
            or bound is None
        ):
            return

        target_searches, other_expr, other_searches = self._split_body(body, field)
        if other_expr is None:
            return

        symbol = NonTerminal(field)
        for container in search.quantify(ctx.tree):
            scope = {bound: container.evaluate()}
            value = self._derive(body, other_expr, other_searches, ctx.tree, scope)
            if value is None:
                continue
            target_node = self._scoped_node(target_searches, ctx.tree, scope)
            if target_node is None or target_node.read_only:
                continue
            parsed = ctx.grammar.parse(value, start=symbol)
            if parsed is None:
                continue
            target_node.set_children(list(parsed.children))

    @staticmethod
    def _split_body(
        body: ComparisonConstraint, field: str
    ) -> tuple[dict[Any, Any], str | None, dict[Any, Any]]:
        """Return the target side's searches, and the other side's (expression, searches).

        Identifies which side of the body is the single invertible nonterminal matching
        `field` (the derive target) and returns the opposite side to evaluate.
        """
        left = _single_nt_side(body._left, body._left_searches)
        right = _single_nt_side(body._right, body._right_searches)
        left_is_target = (
            left is not None and left[0] == field and left[1] in _INVERTIBLE_WRAPPERS
        )
        right_is_target = (
            right is not None and right[0] == field and right[1] in _INVERTIBLE_WRAPPERS
        )
        if left_is_target:
            return body._left_searches, body._right, body._right_searches
        if right_is_target:
            return body._right_searches, body._left, body._left_searches
        return {}, None, {}

    @staticmethod
    def _derive(
        body: ComparisonConstraint,
        other_expr: str,
        other_searches: dict[Any, Any],
        tree: DerivationTree,
        scope: dict[Any, Any],
    ) -> str | bytes | None:
        """Evaluate the non-target side for one element, returning the target's value.

        Binds each source placeholder to the element's matching node (found with the bound
        variable in scope), then evaluates the expression exactly as the constraint would. A
        `bytes` result (binary length/checksum) is returned raw so the byte field round-trips.
        """
        local_vars = dict(body.local_variables)
        for placeholder, search in other_searches.items():
            found = search.find(tree, scope=scope)
            if not found:
                return None
            node = found[0].evaluate()
            # Bits that do not fill whole bytes have no string or byte form: the node itself.
            local_vars[placeholder] = (
                node if _unaligned(node) else _SourceValue(_node_value(node))
            )

        value = body.eval(other_expr, body.global_variables, local_vars)
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
        return str(value)

    @staticmethod
    def _scoped_node(
        target_searches: dict[Any, Any], tree: DerivationTree, scope: dict[Any, Any]
    ) -> Any:
        """Return the live target node for the element currently in `scope`, or None."""
        for search in target_searches.values():
            found = search.find(tree, scope=scope)
            if found:
                return found[0].evaluate()
        return None


def _node_value(node: Any) -> str | bytes:
    """Read an element source node as bytes if byte-typed, else as its string.

    A byte field (e.g. binary `<sb_data>`) must be bound as
    `bytes` so `len(bytes(...))` / `bytes(...)` in the deriving expression behave as in a real
    constraint evaluation, rather than re-encoding high bytes through UTF-8.
    """
    return bytes(node) if node.contains_bytes() else str(node)
