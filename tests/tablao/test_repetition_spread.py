"""
Repetition counts do not collapse to MIN.

A known concern was that heavy repeated elements collapse to their minimum repetition (a
single element), since the grammar's default fuzz budget caps node count. The varied
per-output fuzz budget (`producer.fuzz_budget`) mitigates this: the sampler should exhibit
a *spread* of repetition counts, not a spike at the minimum. These tests guard that the
collapse stays fixed (they assert diversity, not exact counts, to stay deterministic-seed
robust).
"""

import random
from collections import Counter

from fandango.evolution.algorithm.tablao.sampler import PartitionSampler
from fandango.language.parse.parse import parse
from fandango.language.symbols.non_terminal import NonTerminal

_D = '<d> ::= "0"|"1"|"2"|"3"|"4"|"5"|"6"|"7"|"8"|"9"\n'


def _counts(spec, field, n=200, seed=0):
    random.seed(seed)
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    hard = [c for c in constraints if hasattr(c, "check")]
    gen = PartitionSampler(grammar, hard)
    counter: Counter = Counter()
    for tree in gen.generate(n):
        counter[len(tree.find_all_nodes(NonTerminal(field)))] += 1
    return counter


def test_heavy_element_repetition_does_not_collapse_to_min():
    """A list of heavy records spreads across several repetition counts, not all at the min."""
    spec = (
        "<start> ::= <records>\n"
        "<records> ::= <record>+\n"
        "<record> ::= <blk><blk><blk><blk>\n"
        "<blk> ::= <d><d><d><d>\n" + _D
    )
    counts = _counts(spec, "<record>")
    distinct = set(counts)
    assert len(distinct) >= 3  # several different lengths appear
    assert max(distinct) >= 3  # not pinned to the 1-element minimum
    # The minimum-length bucket is not an overwhelming majority of the stream.
    total = sum(counts.values())
    assert counts[min(distinct)] < 0.7 * total


def test_constrained_collection_repetition_spreads():
    """A uniqueness-constrained collection still varies its element count widely."""
    spec = (
        "<start> ::= <xs>\n"
        '<xs> ::= <x>(","<x>)*\n'
        "<x> ::= <d><d>\n"
        + _D
        + "where len({int(x) for x in *<x>}) == len([int(x) for x in *<x>])\n"
    )
    counts = _counts(spec, "<x>")
    assert len(set(counts)) >= 4  # a broad spread of collection sizes
    assert max(counts) >= 5
