"""Refreshing a generator's output keeps the source it was computed from."""

from typing import cast

from fandango.evolution.algorithm.tablao.generators import (
    generator_symbols,
    refresh_generators,
)
from fandango.evolution.algorithm.tablao.resolvers.base import GenerationContext
from fandango.language.parse.parse import parse
from fandango.language.symbols import NonTerminal
from fandango.language.tree import DerivationTree

# The zero bytes of <body> can be read as rows or as passes: only the parse that <blob> is made
# from says which. The decoder reads as many rows as it can.
SPEC = r"""
<start> ::= <head> <blob>
<head> ::= b'H'
<blob> ::= rb'[\x00-\xff]+' := b'#' + bytes(<body>)
<body> ::= <rows> <passes> := bytes(<blob>)[1:]
<rows> ::= <zero>{0,16}
<passes> ::= <zero>*
<zero> ::= b'\x00'
"""


def _sizes(tree):
    return [
        len(bytes(tree.find_all_nodes(NonTerminal(name))[0]))
        for name in ("<rows>", "<passes>")
    ]


def test_refresh_keeps_the_split_of_an_ambiguous_source():
    grammar, _constraints = parse(SPEC, use_stdlib=False, use_cache=False)
    assert grammar is not None
    tree = grammar.parse(b"H#\x00\x00\x00")
    assert tree is not None
    grammar.populate_sources(tree)
    rows = tree.find_all_nodes(NonTerminal("<rows>"))[0]
    passes = tree.find_all_nodes(NonTerminal("<passes>"))[0]
    zero = NonTerminal("<zero>")
    # As a search does: the source is edited in place, and the output is stale until refreshed.
    rows.set_children([])
    passes.set_children(
        [cast(DerivationTree, grammar.parse(b"\x00", start=zero)) for _ in range(5)]
    )
    assert _sizes(tree) == [0, 5] and len(bytes(tree)) == 5

    ctx = GenerationContext(grammar, tree)
    refresh_generators(grammar, ctx, generator_symbols(grammar))

    assert bytes(ctx.tree) == b"H#" + 5 * b"\x00"
    assert _sizes(ctx.tree) == [0, 5]
    blob = ctx.tree.find_all_nodes(NonTerminal("<blob>"))[0]
    assert all(source.parent is blob for source in blob.sources)
