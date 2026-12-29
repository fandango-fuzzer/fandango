"""Trees built without the parser for ladders and leaves (`tablao/ladder.py`)."""

import random

import pytest

from fandango import Fandango
from fandango.evolution.algorithm.tablao.ladder import built, direct, lookarounds
from fandango.evolution.algorithm.tablao.sampler import TablaoAlgorithm
from fandango.language.grammar.grammar import Grammar
from fandango.language.parse.parse import parse
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.symbols.terminal import Terminal
from fandango.language.tree import DerivationTree

# A payload kept in few nodes: chunks of four bytes, then single ones.
LADDER = r"""
<start> ::= <head> <fixed> <open> <digits> <word>
<head> ::= rb'[\x00-\xff]{2}'
<fixed> ::= <c4>{2} <c1>{1,3}
<open> ::= <c4>* <c1>*
<digits> ::= <d2>+
<word> ::= <mark> <c4>
<mark> ::= b'MK'
<c4> ::= rb'[\x00-\xff]{4}'
<c1> ::= rb'[\x00-\xff]'
<d2> ::= rb'[0-9]{2}'
"""


def _grammar():
    grammar, _constraints = parse(LADDER, use_cache=False, use_stdlib=False)
    assert grammar is not None
    return grammar


def _form(tree):
    """A tree without the numbers of its repetition instances, which differ by design."""
    if not tree.symbol.is_non_terminal:
        return bytes(tree)
    return (
        tree.symbol.name(),
        tuple((name, index) for name, _instance, index in tree.origin_repetitions),
        tuple(_form(child) for child in tree.children),
    )


@pytest.mark.parametrize(
    "symbol, value",
    [
        ("<head>", b"\x00\xff"),  # a leaf
        ("<fixed>", b"abcdefgh9"),  # two chunks, one byte
        ("<fixed>", b"abcdefgh901"),
        ("<digits>", b"0123"),
        ("<word>", b"MKabcd"),  # nonterminals that stand alone
        ("<mark>", b"MK"),
    ],
)
def test_tree_is_the_parsers(symbol, value):
    grammar = _grammar()
    mine = built(grammar, value, symbol)
    assert mine is not None
    theirs = grammar.parse(value, symbol)
    assert _form(mine) == _form(theirs)
    assert bytes(mine) == value
    # Each derivation of a repetition has a number of its own, as the parser gives it.
    numbers = {
        (name, instance)
        for child in mine.children
        for name, instance, _index in child.origin_repetitions
    }
    again = built(grammar, value, symbol)
    assert again is not None
    assert not numbers & {
        (name, instance)
        for child in again.children
        for name, instance, _index in child.origin_repetitions
    }


@pytest.mark.parametrize(
    "symbol, value",
    [
        ("<head>", b"\x00"),  # too short for the leaf
        ("<fixed>", b"abcdefg"),  # not two chunks of four
        ("<fixed>", b"abcdefgh"),  # no single byte, where one at least is asked for
        ("<fixed>", b"abcdefgh9012"),  # four single bytes, where three at most go
        ("<digits>", b"01a3"),  # a chunk that is not two digits
        ("<digits>", b"012"),  # a byte left over
        ("<word>", b"XXabcd"),
        ("<start>", b"anything"),  # a rule that is neither a ladder nor a leaf
    ],
)
def test_value_that_does_not_fit_is_left_to_the_parser(symbol, value):
    grammar = _grammar()
    assert built(grammar, value, symbol) is None
    with direct():
        assert grammar.parse(value, symbol) is None  # the parser's own answer


def test_each_repetition_takes_as_many_chunks_as_fit():
    """Where a value can be cut in several ways (27 for these ten bytes), the cut is the
    one the usual counts ask for: n // 4 chunks of four, then n % 4 single bytes."""
    grammar = _grammar()
    tree = built(grammar, b"0123456789", "<open>")
    assert tree is not None
    assert [child.nonterminal.name() for child in tree.children] == [
        "<c4>",
        "<c4>",
        "<c1>",
        "<c1>",
    ]
    assert [bytes(child) for child in tree.children] == [b"0123", b"4567", b"8", b"9"]
    assert [
        index
        for child in tree.children
        for _name, _instance, index in child.origin_repetitions
    ] == [0, 1, 0, 1]


def test_direct_way_is_open_inside_its_blocks_only():
    grammar = _grammar()
    before = Grammar.parse
    with direct():
        inside = Grammar.parse
        assert inside is not before
        with direct():
            assert Grammar.parse is inside
        assert Grammar.parse is inside  # the outer block is still open
        tree = grammar.parse(b"0123456789", "<open>")
        assert [child.nonterminal.name() for child in tree.children] == [
            "<c4>",
            "<c4>",
            "<c1>",
            "<c1>",
        ]
        # A whole input still goes through the parser.
        whole = grammar.parse(b"hhabcdefgh9wxyz0101MKabcd", "<start>")
        assert whole is not None and bytes(whole) == b"hhabcdefgh9wxyz0101MKabcd"
    assert Grammar.parse is before
    with pytest.raises(RuntimeError):
        with direct():
            raise RuntimeError
    assert Grammar.parse is before


# A word is two letters and not "no", and only a negative lookahead says so. The empty one
# before the second "x" weighs the alternatives and excludes nothing.
NEGATED = r"""
<start> ::= <word> ' ' <word> <pad>
<word> ::= r'(?!no)[a-z]{2}'
<pad> ::= r'(?:x|(?!)x)?'
"""

# A third of what Fandango draws for a mark is the letter the lookahead excludes.
MARKS = r"""
<start> ::= <mark>{1,6}
<mark> ::= r'(?!a)[abc]'
"""


def test_output_with_a_leaf_off_its_lookaround_is_refused():
    """Fandango draws a regular expression's strings without its lookarounds, so a leaf
    can miss the expression it was drawn from (a PHP identifier that is a reserved word).
    No constraint says so and the output has no derivation: it does not go out."""
    grammar, constraints = parse(NEGATED, use_cache=False, use_stdlib=False)
    assert grammar is not None
    assert set(lookarounds(grammar)) == {NonTerminal("<word>")}
    algorithm = TablaoAlgorithm(grammar, constraints)
    tree = grammar.parse("ab cd")
    assert tree is not None
    assert algorithm._passes(tree)
    word = tree.children[0]
    assert word.symbol == NonTerminal("<word>")
    word.set_children([DerivationTree(Terminal("no"))])
    assert str(tree) == "no cd" and grammar.parse("no cd") is None
    assert not algorithm._passes(tree)
    word.set_children([DerivationTree(Terminal("on"))])
    assert algorithm._passes(tree)


def test_outputs_match_the_lookarounds_of_their_rules():
    fandango = Fandango(MARKS, use_cache=False, use_stdlib=False)
    solutions = fandango.fuzz(desired_solutions=4, algorithm="tablao", random_seed=1)
    assert len(solutions) == 4
    # Unchecked, a draw of n marks is free of the letter with probability (2 / 3) ** n.
    assert all(set(str(solution)) <= {"b", "c"} for solution in solutions)


# A value made from drawn parts by a generator, and the parts read back from it. The body's
# rule is ambiguous: a parse of "aab" may split it otherwise than it was drawn.
SOURCED = r"""
<start> ::= <mark>{1,3} <packed>
<mark> ::= '+' | '-'
<packed> ::= r'[a-c]+z' := pack(str(<body>))
<body> ::= <part>{1,4} := unpack(str(<packed>))
<part> ::= <letter>{1,3}
<letter> ::= 'a' | 'b' | 'c'

def pack(body):
    return body + 'z'

def unpack(packed):
    return packed[:-1]
"""


def test_a_copy_keeps_the_sources_of_a_generated_value():
    """A part that is replaced has its generated values' sources worked out again, by a parse
    that is slow and may differ; noted, they are the ones the value was made from."""
    from fandango.evolution.algorithm.tablao.ladder import known

    random.seed(4)
    grammar = Fandango(SOURCED, use_cache=False, use_stdlib=False).grammar
    packed = NonTerminal("<packed>")
    with direct():
        for _ in range(20):
            tree = grammar.fuzz()
            source = tree.find_all_nodes(packed)[0].sources[0]
            drawn = [str(part) for part in source.children]
            known(grammar, tree)
            whole = tree.deepcopy(
                copy_children=True, copy_parent=False, copy_params=False
            )
            copy_ = tree.replace_multiple(grammar, [(tree, whole)])
            again = copy_.find_all_nodes(packed)[0]
            assert str(copy_) == str(tree) and again.sources[0] is not source
            assert [str(part) for part in again.sources[0].children] == drawn
            assert again.sources[0].parent is again
    # Outside the block Fandango derives them itself, and nothing noted is left.
    from fandango.evolution.algorithm.tablao import ladder

    assert not ladder._sources and Grammar.derive_sources is not ladder._derive_sources
