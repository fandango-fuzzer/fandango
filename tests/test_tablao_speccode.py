"""The lines and branches of a specification's own code that an output runs
(`tablao/speccode.py`), and their part in what an output brings."""

import itertools
import sys

import pytest

from fandango.evolution.algorithm.tablao.sampler import TablaoAlgorithm
from fandango.language.parse.parse import parse

pytestmark = pytest.mark.skipif(
    not hasattr(sys, "monitoring"), reason="sys.monitoring is new in Python 3.12")

# One derivation, two values, and a helper that takes a branch for each.
BRANCHING = r"""
def kind(node):
    if str(node) == 'a':
        return 1
    return 2

<start> ::= <x>
<x> ::= r'[ab]'
where kind(<x>) > 0
"""


def _lines(goals):
    return {goal[2] for goal in goals if goal[0] == "l"}


def test_check_of_an_output_records_the_code_it_runs():
    grammar, constraints = parse(BRANCHING, use_cache=False, use_stdlib=False)
    algorithm = TablaoAlgorithm(grammar, constraints)
    first, second = grammar.parse("a"), grammar.parse("b")
    # The two outputs take the same of the grammar.
    assert algorithm._goals.of(first) == algorithm._goals.of(second)
    # Outside `watched` nothing is recorded.
    assert algorithm._passes(first)
    assert algorithm._taken_by(first) == algorithm._goals.of(first)
    with algorithm._watch.watched():
        assert algorithm._watch.active
        assert algorithm._passes(first) and algorithm._passes(second)
        ran_first = algorithm._taken_by(first) - algorithm._goals.of(first)
        ran_second = algorithm._taken_by(second) - algorithm._goals.of(second)
    assert not algorithm._watch.active
    assert ran_first and ran_second
    assert all(goal[1].startswith("kind:") for goal in ran_first | ran_second)
    # Both run the test of the value; each runs a `return` of its own.
    assert _lines(ran_first) & _lines(ran_second)
    assert _lines(ran_first) - _lines(ran_second)
    assert _lines(ran_second) - _lines(ran_first)
    # And each takes a branch the other does not.
    branches = [{goal for goal in ran if goal[0] == "b"} for ran in (ran_first, ran_second)]
    assert branches[0] - branches[1] and branches[1] - branches[0]


def test_each_check_records_every_place_it_runs_again():
    """A place reports once and is switched off until the next check begins: the second
    output of a kind records what the first did."""
    grammar, constraints = parse(BRANCHING, use_cache=False, use_stdlib=False)
    algorithm = TablaoAlgorithm(grammar, constraints)
    first, again = grammar.parse("a"), grammar.parse("a")
    with algorithm._watch.watched():
        assert algorithm._passes(first) and algorithm._passes(again)
        assert algorithm._taken_by(first) == algorithm._taken_by(again)
        assert _lines(algorithm._taken_by(again))


def test_output_that_runs_new_code_goes_out_before_one_that_does_not():
    grammar, constraints = parse(BRANCHING, use_cache=False, use_stdlib=False)
    algorithm = TablaoAlgorithm(grammar, constraints)
    trees = [grammar.parse(word) for word in ("a", "a", "b")]
    number = {id(tree): at for at, tree in enumerate(trees, 1)}
    with algorithm._watch.watched():
        for tree in trees:
            assert algorithm._passes(tree)
        out = [number[id(tree)] for tree in itertools.islice(
            algorithm._ordered(iter(trees), 100, lambda: 0.0), 3)]
    # The second repeats the first in every way; the third takes the other branch.
    assert out == [1, 3, 2]


def test_failed_check_leaves_nothing():
    grammar, constraints = parse(
        BRANCHING + "where str(<x>) != 'b'\n", use_cache=False, use_stdlib=False)
    algorithm = TablaoAlgorithm(grammar, constraints)
    tree = grammar.parse("b")
    with algorithm._watch.watched():
        assert not algorithm._passes(tree)
        assert algorithm._taken_by(tree) == algorithm._goals.of(tree)
