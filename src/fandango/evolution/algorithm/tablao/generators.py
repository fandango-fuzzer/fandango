"""
Recompute `:=` generator outputs after resolution.

A bidirectional generator field encodes its value from a source subtree, e.g.

    <idat_data> ::= rb'[\\x00-\\xff]*' := zlib.compress(bytes(<scanlines>))
    <scanlines> ::= <scanline>+        := zlib.decompress(bytes(<idat_data>))

At fuzz time the generator output is computed from a freshly fuzzed source. When a resolver
then edits a field *inside* that source (a per-class pixel width, any constrained sub-field),
the already-emitted output is stale: it still encodes the old source. This module re-derives
each generator-use node's output from its current source and rewrites its children, so the
serialized bytes match the resolved source.

It is a strict no-op for generator-free specs (the common case): callers pass an empty symbol
set and the function returns immediately, leaving their decode path unchanged.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from fandango.evolution.algorithm.tablao.ladder import known
from fandango.evolution.algorithm.tablao.resolvers.base import GenerationContext
from fandango.language.grammar.grammar import Grammar
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.tree import DerivationTree, SourceStep


def _serialized(children: Sequence[Any], node: DerivationTree) -> str | bytes:
    """The serialization of `children` as `node` would hold them."""
    if node.contains_bytes():
        return b"".join(bytes(child) for child in children)
    return "".join(str(child) for child in children)


def generator_symbols(grammar: Grammar) -> tuple[NonTerminal, ...]:
    """Return the grammar's defined generator (`:=`) nonterminals."""
    return tuple(nt for nt, gen in grammar.generators.items() if gen is not None)


def _replace_output(
    grammar: Grammar,
    tree: DerivationTree,
    node: DerivationTree,
    replacement: DerivationTree,
) -> DerivationTree:
    """`tree` with the generator-use node `node` replaced, the sources of `node` kept.

    `DerivationTree.replace` derives the sources of the new node again, by parsing its output.
    An ambiguous source can come back split differently from the one the output was just
    computed from (the 14 zero bytes of an interlaced blank PNG image as 13 bytes of image rows
    and one of passes), and constraints a search had just met fail.
    """
    path = node.get_choices_path()
    # The sources are at hand: deriving them would take a parse, or fail for a generator
    # without an inverse (`<gif_out> ::= <gif_file> := consistent(<gif>)`).
    replacement.sources = node.sources
    known(grammar, replacement)
    tree = tree.replace(grammar, node, replacement)
    placed = tree
    for step in path:
        nodes = placed.sources if isinstance(step, SourceStep) else placed.children
        placed = nodes[step.index]
    placed.sources = [source.deepcopy(copy_parent=False) for source in node.sources]
    return tree


def refresh_generators(
    grammar: Grammar,
    ctx: GenerationContext,
    symbols: Sequence[NonTerminal],
    resolve_post: Callable[[], None] | None = None,
) -> None:
    """Re-derive every generator-use node's output from its current source subtree.

    Args:
        grammar: The spec grammar (owns the generators and the forward derivation).
        ctx: The generation context whose tree is rewritten in place.
        symbols: The generator nonterminals to refresh (empty -> immediate no-op).
        resolve_post: Called once after any output changed, to recompute the DERIVED /
            REFERENCE fields that read a generator's bytes (length / CRC / offset). Skipped
            when nothing changed.

    Sound: a generator whose source was untouched re-derives the identical output, and a
    node whose source cannot be evaluated this decode is left as is (validity then surfaces
    it) rather than raising.
    """
    if not symbols:
        return

    changed = False
    for gen_symbol in symbols:
        if not grammar.generator_dependencies(gen_symbol):
            # A generator that reads no field (`:= random.randint(...)`) encodes nothing:
            # running it again draws a new value instead of re-deriving the same one.
            continue
        # Re-find use-nodes after each replace: `tree.replace` is functional, so a node
        # captured before a rewrite is stale.
        index = 0
        while True:
            nodes = [
                n
                for n in ctx.tree.find_all_nodes(gen_symbol)
                if grammar.is_use_generator(n)
            ]
            if index >= len(nodes):
                break
            node = nodes[index]
            index += 1
            try:
                new_children = grammar.derive_generator_output(node)
            except Exception:
                continue  # malformed source this decode; leave the field, stay sound
            if _serialized(new_children, node) == _serialized(node.children, node):
                # Already current: rebuilding a tree over an edited source regenerates the
                # output. Replacing the node anyway would derive its sources anew by parsing the
                # output, which can split an ambiguous source differently (PNG scanlines of the
                # right total length, but not one per image row).
                ctx.record(gen_symbol.name(), bytes(node))
                changed = True
                continue
            replacement = node.deepcopy(copy_parent=False)
            replacement.set_children(list(new_children))
            ctx.tree = _replace_output(grammar, ctx.tree, node, replacement)
            # Record the regenerated bytes so a DERIVED field reading this generator
            # (length / CRC) sees the new output, not the stale value recorded at fuzz time.
            ctx.record(gen_symbol.name(), bytes(replacement))
            changed = True

    if changed and resolve_post is not None:
        resolve_post()
