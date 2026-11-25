"""Computed repetition counts and child-count constraints in the Tablao sampler."""

import random

from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.analyzer import Mode
from fandango.evolution.algorithm.tablao.fold import child_counts, fold_mode
from fandango.evolution.algorithm.tablao.inference import specialize
from fandango.evolution.algorithm.tablao.producer import repetition_bounds
from fandango.evolution.algorithm.tablao.sampler import (
    PartitionSampler,
    _EmptyCounts,
    _meets,
)
from fandango.language.grammar import nodes
from fandango.language.parse.parse import parse
from fandango.language.symbols.non_terminal import NonTerminal

# A length of two random bytes asks for 32,768 elements on average, more than a tree may hold.
LENGTH_PREFIXED = r"""
<start> ::= <block>{1,3}
<block> ::= <len> <data>
<len> ::= <byte>{2}
<data> ::= <byte>{int.from_bytes(bytes(<len>), 'little')}
<byte> ::= rb'[\x00-\xff]'
"""

COUNTED = r"""
<start> ::= <n> <item>{int(<n>)}
<n> ::= '0' | '2' | '3'
<item> ::= 'x' | 'y'
"""

HEADERS = r"""
<start> ::= <header> <body>
<header> ::= <a> <b> | <a> <b> <c>
<a> ::= 'a'
<b> ::= 'b' | 'B'
<c> ::= 'c' | 'C'
<body> ::= 'x' | 'y'
where forall <h> in <header>: len(<h>) == 2
"""


def _spec(text):
    return parse(text, use_cache=False, use_stdlib=False)


def _gate(grammar, constraints):
    hard = [c for c in constraints if isinstance(c, Constraint)]
    return hard + list(repetition_bounds(grammar)) + [_EmptyCounts(grammar)]


def test_counts_read_from_random_bytes_are_met():
    random.seed(7)
    grammar, constraints = _spec(LENGTH_PREFIXED)
    gate = _gate(grammar, constraints)
    sampler = PartitionSampler(grammar, constraints)
    valid = 0
    for tree in sampler.generate(12):
        assert tree.size() <= nodes.MAX_SAFE_NODES + 64
        if all(_meets(c, tree) for c in gate):
            valid += 1
            data = tree.to_bytes()
            at = 0
            while at < len(data):  # each block is its length and that many bytes
                at += 2 + int.from_bytes(data[at:at + 2], "little")
            assert at == len(data)
    # Fandango's repair alone refuses nearly every draw (a count under 5,000 has a chance
    # of one in thirteen per block).
    assert valid >= 10


def test_empty_repetition_is_filled_and_checked():
    random.seed(3)
    grammar, constraints = _spec(COUNTED)
    gate = _gate(grammar, constraints)
    sampler = PartitionSampler(grammar, constraints)
    texts = set()
    for tree in sampler.generate(30):
        assert all(_meets(c, tree) for c in gate)
        text = str(tree)
        assert len(text) == 1 + int(text[0])
        texts.add(text[0])
    assert texts == {"0", "2", "3"}


def test_count_of_an_empty_repetition_is_checked():
    random.seed(5)
    grammar, constraints = _spec(COUNTED)
    sampler = PartitionSampler(grammar, constraints)
    tree = next(t for t in sampler.generate(40) if str(t).startswith("2"))
    tree.set_children(tree.children[:1])  # "2" with no element
    assert str(tree) == "2"
    count = repetition_bounds(grammar)[0]
    count.cache.clear()
    assert count.check(tree)  # Fandango finds no element and takes the count as met
    assert not _EmptyCounts(grammar).check(tree)


def test_child_count_constraint_decides_a_class():
    grammar, constraints = _spec(HEADERS)
    start, header = NonTerminal("<start>"), NonTerminal("<header>")
    hard = tuple(c for c in constraints if isinstance(c, Constraint))
    mode = Mode(constraints=hard, soft=(), nonterminals=frozenset({"<header>"}), signature=())
    two, three = specialize(grammar, header, 0), specialize(grammar, header, 1)
    assert child_counts(two)[header] == 2
    assert child_counts(three)[header] == 3
    assert header not in child_counts(grammar)
    assert fold_mode(mode, three, start) is None  # no input of this class has two children
    folded = fold_mode(mode, two, start)
    assert folded is not None and not folded.constraints  # it holds on every input
    assert fold_mode(mode, grammar, start) is mode  # undecided while both alternatives remain


def test_infeasible_alternative_gets_no_class():
    random.seed(1)
    grammar, constraints = _spec(HEADERS)
    sampler = PartitionSampler(grammar, constraints)
    hard = [c for c in constraints if isinstance(c, Constraint)]
    for tree in sampler.generate(16):
        assert all(_meets(c, tree) for c in hard)
        assert len(str(tree)) == 3
    assert not any("<header>#1" in label for label in sampler.labels)
