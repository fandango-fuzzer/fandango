"""
Resolver interface and generation context.

`GenerationContext` holds the mutable derivation tree being produced and gives resolvers
the few operations they need: read a field's current string value and overwrite a field's
subtree(s) with a parsed value. It records resolved values so later resolvers (derived /
reference) can read upstream results.

`Resolver` is the abstract per-field strategy: `value(ctx, field)` returns the string (or raw
bytes) to place into the field, or None to keep the field's freely-fuzzed value.
"""

from __future__ import annotations

import abc
from typing import Any, cast

from fandango.language.grammar.grammar import Grammar
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.tree import DerivationTree


class GenerationContext:
    """Mutable tree state shared across resolvers during one output's production.

    Attributes (read-only intent):
        grammar: The spec grammar (for parsing values into subtrees).
        tree: The current derivation tree (rebound as fields are replaced).

    Example:
        ctx = GenerationContext(grammar, grammar.fuzz(NonTerminal("<start>")))
        ctx.value_of("<data>")          # current string of the <data> field
        ctx.set_field("<len>", "12")    # overwrite <len> with a parsed value
    """

    def __init__(
        self,
        grammar: Grammar,
        tree: DerivationTree,
        *,
        live_sources: frozenset[str] = frozenset(),
    ) -> None:
        """Initialize with the grammar and an initial (fully fuzzed) tree.

        Args:
            grammar: The spec grammar (for parsing values into subtrees).
            tree: The initial derivation tree.
            live_sources: Fields that must never be recorded, so derived fields reading them
                always see the live subtree. These are composite derivation sources whose
                nested leaves are rewritten after the composite would otherwise be cached
                (see `GenerationPlan.live_sources`).
        """
        self.grammar = grammar
        self.tree = tree
        self._live_sources = live_sources
        # Values are usually strings, but binary derivations (length/checksum/offset) carry
        # raw `bytes` so that high bytes round-trip exactly (a byte field's `bytes()` must
        # not re-encode a latin-1 string as UTF-8). `set_field` parses bytes as bytes.
        self._resolved: dict[str, str | bytes | DerivationTree] = {}

    def nodes_of(self, field: str) -> list[DerivationTree]:
        """Return all current nodes for a field (by nonterminal name)."""
        return self.tree.find_all_nodes(NonTerminal(field))

    def node_of(self, field: str) -> DerivationTree | None:
        """Return the first current node for a field, or None if absent."""
        nodes = self.nodes_of(field)
        return nodes[0] if nodes else None

    def value_of(self, field: str) -> str | bytes | DerivationTree | None:
        """Return the current value of a field's first node (bytes for a byte field), or None.

        A byte field's value stays raw bytes: recording `str(node)` (Latin-1 text) made a later
        copy (`bytes(<b>) == bytes(<a>)`) re-parse it through UTF-8, corrupting bytes >= 0x80.
        """
        node = self.node_of(field)
        if node is None:
            return None
        if _unaligned(node):
            # A bit field narrower than a byte has no string or byte form: keep the subtree,
            # which `set_field` takes as it is.
            return node.deepcopy(copy_parent=False)
        return bytes(node) if node.contains_bytes() else str(node)

    @property
    def resolved(self) -> dict[str, str | bytes | DerivationTree]:
        """The map of field -> resolved value (string, or bytes for binary fields)."""
        return self._resolved

    def resolved_value(self, field: str) -> str | bytes | DerivationTree | None:
        """The value recorded for a previously resolved field, if any."""
        return self._resolved.get(field)

    def record(self, field: str, value: str | bytes | DerivationTree) -> None:
        """Record the (free or computed) value a field ended up with.

        A `live_sources` field is never recorded: it is a composite whose nested leaves may
        still change, so any derived field that reads it must consult the live tree, not a
        value cached here.
        """
        if field in self._live_sources:
            return
        self._resolved[field] = value

    def forget(self, field: str) -> None:
        """Drop the value recorded for a field that is no longer in the tree."""
        self._resolved.pop(field, None)

    def set_field(self, field: str, value: str | bytes | DerivationTree) -> None:
        """Overwrite every node of `field` with `value`, parsed into the field's symbol (a
        tree of the field's symbol is used as it is: parsing a long, ambiguous field such as a
        TAR block can take gigabytes).

        Replaces each occurrence (parsing a fresh subtree per node so they do not share
        structure), rebinds `self.tree`, and records the value. A `bytes` value is parsed as
        bytes (yielding byte-typed terminals), so binary fields round-trip exactly.

        Args:
            field: The nonterminal name to overwrite.
            value: The string (or raw bytes) to parse into the field's symbol, or a tree
                of that symbol.

        Raises:
            ValueError: If `value` cannot be parsed into the field's symbol.
        """
        symbol = NonTerminal(field)
        tree_value = value if isinstance(value, DerivationTree) else None
        if tree_value is not None and _unaligned(tree_value):
            is_bytes = False
        elif tree_value is not None:
            is_bytes = self.grammar.contains_bytes(start=symbol)
            value = bytes(tree_value) if is_bytes else str(tree_value)
        else:
            is_bytes = isinstance(value, (bytes, bytearray))
            value = bytes(cast(bytes, value)) if is_bytes else value

        def current(node: DerivationTree) -> Any:
            return bytes(node) if is_bytes else str(node)

        wanted: Any = value
        if tree_value is not None and _unaligned(tree_value):
            # Compare bit fields by their bits; `value` stays the subtree.
            bits = tree_value.to_bits()
            value = tree_value
            current = lambda node: node.to_bits()  # noqa: E731
            wanted = bits
            if tree_value.symbol != symbol:
                tree_value = None  # a copy of another field: its bits are parsed

        # Every occurrence needing the new value is replaced in ONE `replace_multiple` pass
        # (distinct `get_choices_path`s -> distinct targets), so a K-occurrence field costs a
        # single functional whole-tree rebuild + rehash instead of K of them. One replace per
        # occurrence made this the decode throughput bottleneck (the rebuild and its hash/size
        # recomputation dominate). Parse once and deepcopy per extra target so occurrences
        # never share structure.
        targets = [n for n in self.tree.find_all_nodes(symbol) if current(n) != wanted]
        if targets:
            parsed = (
                tree_value
                if tree_value is not None
                else self.grammar.parse(value, start=symbol)
            )
            if parsed is None:
                raise ValueError(f"cannot parse {value!r} into {field}")
            replacements = [
                (t, parsed if i == 0 else parsed.deepcopy(copy_parent=False))
                for i, t in enumerate(targets)
            ]
            self.tree = self.tree.replace_multiple(self.grammar, replacements)
        self.record(field, value)

    def set_field_values(self, field: str, values: list[str]) -> None:
        """Overwrite each occurrence of `field` with the corresponding value.

        Unlike `set_field` (one value for every occurrence), this assigns the i-th node of
        `field` the i-th entry of `values`, so a repeated field's elements can differ (the
        collection resolvers' need). `values` must have exactly one entry per current
        occurrence. Each value is parsed into the field's symbol and all replacements are
        applied in a single `replace_multiple` pass (distinct paths -> distinct targets).

        Args:
            field: The repeated nonterminal name to overwrite.
            values: One string per current occurrence, in document order.

        Raises:
            ValueError: If `values` length differs from the occurrence count, or a value
                cannot be parsed into the field's symbol.
        """
        symbol = NonTerminal(field)
        nodes = self.tree.find_all_nodes(symbol)
        if len(values) != len(nodes):
            raise ValueError(
                f"{field}: got {len(values)} values for {len(nodes)} occurrences"
            )
        replacements: list[tuple[DerivationTree, DerivationTree]] = []
        for node, value in zip(nodes, values, strict=False):
            parsed = self.grammar.parse(value, start=symbol)
            if parsed is None:
                raise ValueError(f"cannot parse {value!r} into {field}")
            replacements.append((node, parsed))
        if replacements:
            self.tree = self.tree.replace_multiple(self.grammar, replacements)

    def apply_replacements(self, replacements: list[Any]) -> None:
        """Apply (target, source) subtree replacements to the tree (def-use / repair).

        Mirrors Fandango's own constraint-repair path (`replace_multiple`), the proven way
        to satisfy structural-equality constraints such as def-use.
        """
        if replacements:
            self.tree = self.tree.replace_multiple(self.grammar, replacements)


class Resolver(abc.ABC):
    """Abstract per-field value strategy.

    A resolver decides the string value a field should take given the current context.
    Returning None means "leave the freely-fuzzed value as is".
    """

    @abc.abstractmethod
    def value(
        self, ctx: GenerationContext, field: str
    ) -> str | bytes | DerivationTree | None:
        """Compute the value for `field` (a string, bytes or a tree of the field's symbol), or
        None to keep its fuzzed value.

        Args:
            ctx: The current generation context.
            field: The nonterminal name being filled.

        Returns:
            The string (or raw bytes, for binary fields) to place into the field, or None to
            keep the fuzzed value.
        """
        raise NotImplementedError


class CollectionResolver(Resolver):
    """A resolver that fills a *repeated* field by mutating its occurrences directly.

    Scalar resolvers return one string applied to the whole field. Collection shapes
    (uniqueness, sortedness, per-element derivations, fitted lengths) instead assign
    per-occurrence values, so they override `apply` and mutate the context's tree. `value`
    returns None so the producer never treats them as scalar.
    """

    def value(self, ctx: GenerationContext, field: str) -> str | None:
        """Collection resolvers do their work in `apply`; the scalar path is a no-op."""
        return None

    @abc.abstractmethod
    def apply(self, ctx: GenerationContext, field: str) -> None:
        """Fill every occurrence of `field` in `ctx.tree` so its constraint holds.

        Args:
            ctx: The current generation context (its tree is mutated in place).
            field: The repeated nonterminal name being filled.
        """
        raise NotImplementedError


def _unaligned(node: DerivationTree) -> bool:
    """True for a subtree of bits that do not fill whole bytes (no string or byte form)."""
    return node.contains_bits() and len(node.to_bits()) % 8 != 0


def align_sources(
    ctx: GenerationContext,
    constraint: Any,
    field: str,
    expression: str,
    searches: dict[Any, Any],
) -> bool:
    """Make every occurrence of the fields that `expression` reads give it one value; True
    if one was changed.

    A constraint without a quantifier compares every occurrence of `field` with every
    occurrence of the fields its other side reads (MP3's `<id3_fsize> ==
    len(bytes(<id3_fcontent>))...` over three frames or more), so an equality holds only if
    all of them give the same value. One that gives another value than the first occurrence
    becomes a copy of the first.
    """
    found = {
        placeholder: [match.evaluate() for match in search.find(ctx.tree)]
        for placeholder, search in searches.items()
    }
    if not any(len(nodes) > 1 for nodes in found.values()) or not all(
        nodes and all(isinstance(node, DerivationTree) for node in nodes)
        for nodes in found.values()
    ):
        return False
    first = {placeholder: nodes[0] for placeholder, nodes in found.items()}
    target = NonTerminal(field)
    replacements: list[tuple[DerivationTree, DerivationTree]] = []
    try:
        for placeholder, nodes in found.items():
            model = nodes[0]
            if len(nodes) < 2 or model.find_all_nodes(target):
                continue  # one that holds the field itself is not copied
            values = [
                constraint.eval(
                    expression,
                    constraint.global_variables,
                    {**constraint.local_variables, **first, placeholder: node},
                )
                for node in nodes
            ]
            replacements += [
                (node, model.deepcopy(copy_parent=False))
                for node, value in zip(nodes, values, strict=True)
                if value != values[0]
                and node.symbol == model.symbol
                and not node.read_only
            ]
        if not replacements or constraint.check(ctx.tree):
            return False
    except Exception:
        return False  # an expression these values break
    ctx.apply_replacements(replacements)
    return True
