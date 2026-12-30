"""
Local search for residual constraints.

Branch distances are zero exactly when a constraint holds and fall as a tree comes closer to
it, also through an opaque helper function. The local search meets constraints that the
re-fuzzing residual solver misses: a run-length total stated only by a helper function, and a
divisibility constraint over a repetition (the WAVE-style case), with the
fields derived from the searched ones recomputed afterwards. Outputs are reproducible per seed.
"""

from __future__ import annotations

import copy
import math
import random
from typing import Any

import pytest

from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.distance import (
    comparison_distance,
    constraint_distance,
    squash,
    value_distance,
)
from fandango.evolution.algorithm.tablao.inference import infer_partition
from fandango.evolution.algorithm.tablao.planner import Planner
from fandango.evolution.algorithm.tablao.producer import Producer
from fandango.evolution.algorithm.tablao.resolvers.local import (
    LocalSearchSolver,
    _containing_names,
)
from fandango.evolution.algorithm.tablao.sampler import _reads_place

from .fixtures import parse

_BYTE = "<byte> ::= rb'[\\x00-\\xff]'\n"

# A run-length line: the counts of the runs must add up to the width, which only a helper
# function states (as BMP's `rle_line_widths`); a zero count makes the line malformed.
RUNS = (
    "<start> ::= <size> <width> <runs>\n<size> ::= <byte>\n<width> ::= <byte>\n"
    "<runs> ::= <run>{1,4}\n<run> ::= <n> <v>\n<n> ::= <byte>\n<v> ::= <byte>\n"
    + _BYTE
    + "where int.from_bytes(bytes(<width>), 'little') >= 1\n"
    "where int.from_bytes(bytes(<width>), 'little') <= 6\n"
    "where run_total(bytes(<runs>)) == int.from_bytes(bytes(<width>), 'little')\n"
    "where bytes(<size>) == len(bytes(<runs>)).to_bytes(1, 'little')\n"
    "def run_total(s):\n"
    "    counts = s[0::2]\n"
    "    return sum(counts) if all(counts) else None\n"
)

# Sample data whose length must be a multiple of the block size (channels times sample
# width), with a size field derived from the data.
DIVISIBLE = (
    "<start> ::= <channels> <width> <size> <data>\n<channels> ::= b'\\x01' | b'\\x02'\n"
    "<width> ::= <byte>\n<size> ::= <byte>\n<data> ::= <byte>{0,40}\n"
    + _BYTE
    + "where int.from_bytes(bytes(<width>), 'little') >= 1\n"
    "where int.from_bytes(bytes(<width>), 'little') <= 4\n"
    "where bytes(<size>) == len(bytes(<data>)).to_bytes(1, 'little')\n"
    "where len(bytes(<data>)) % (bytes(<channels>)[0] * int.from_bytes(bytes(<width>), "
    "'little')) == 0\n"
)


def _parsed(text: str):
    grammar, constraints = parse(text, use_stdlib=False, use_cache=False)
    hard = [c for c in constraints if isinstance(c, Constraint)]
    plan = Planner(grammar).create_plans(
        ConstraintAnalyzer(constraints).detect_modes()
    )[0]
    return grammar, hard, plan


def _valid_share(
    text: str, local_search: bool, count: int = 40, seed: int = 0
) -> float:
    grammar, hard, plan = _parsed(text)
    random.seed(seed)
    producer = Producer(grammar, plan, local_search=local_search)
    trees = [producer.produce_one() for _ in range(count)]
    return sum(all(c.check(t) for c in hard) for t in trees) / count


def test_nothing_is_remembered_of_a_grammar_that_is_gone():
    # Python gives a new object the address of one that is gone.
    specs = [
        parse(
            f"<start> ::= <a> <b>\n<a> ::= {a}\n<b> ::= {b}\n<x> ::= '1' | '2'\n"
            "def helper(x): return len(x)\n"
            f"where forall <e> in <x>: {call}(str(<e>)) == 1\n",
            use_stdlib=False,
            use_cache=False,
        )
        for a, b, call in (("<x>", "'-'", "len"), ("'-'", "<x>", "helper"))
    ]
    addresses = set()
    for turn in range(40):
        grammar, (constraint,) = specs[turn % 2]
        grammar, constraint = copy.copy(grammar), copy.copy(constraint)
        addresses |= {id(grammar), id(constraint)}
        holder = ("<a>", "<b>")[turn % 2]
        assert _containing_names(grammar, "<x>") == {"<x>", holder, "<start>"}
        assert _reads_place(constraint) is bool(turn % 2)
        del grammar, constraint
    assert len(addresses) < 80


def test_values_whose_comparison_raises_are_unrelated():
    class Raises:
        def __eq__(self, other: object) -> bool:
            raise ValueError("ambiguous")

    assert value_distance(Raises(), 1) == value_distance("a", 1) == 1.0


def test_value_distance_is_zero_only_for_equal_values():
    assert value_distance([3, 3], [3, 3]) == 0.0
    assert value_distance(5, 2) == 3.0
    assert value_distance(b"\x00\x01", b"\x00\x02") == squash(1)
    assert value_distance([4], [4, 4]) == 1.0
    assert value_distance(None, [1]) == math.inf
    # Closer lists are nearer: one wrong width, then two.
    assert value_distance([3, 4], [3, 3]) < value_distance([5, 4], [3, 3])


def test_comparison_distances_follow_the_operator():
    assert comparison_distance("<", 3, 5) == 0.0
    assert comparison_distance("<", 5, 3) == 3.0  # misses by 5 - 3 + 1
    assert comparison_distance(">=", 2, 7) == 5.0
    assert comparison_distance("in", 7, [1, 5]) == 2.0
    assert comparison_distance("!=", 1, 1) == 1.0


def test_constraint_distance_is_zero_exactly_when_the_constraint_holds():
    grammar, hard, plan = _parsed(RUNS)
    random.seed(3)
    for _ in range(30):
        tree = grammar.fuzz()
        for constraint in hard:
            distance = constraint_distance(constraint, tree)
            assert (distance == 0.0) == constraint.check(tree)
            assert distance >= 0.0


def test_an_opaque_helper_is_solved_by_local_search_and_missed_by_refuzzing():
    assert _valid_share(RUNS, local_search=True) == 1.0
    assert _valid_share(RUNS, local_search=False) < 0.2


def test_a_divisibility_constraint_is_met_and_its_derived_size_recomputed():
    # Re-fuzzing changes the data after its size was derived; the local search leaves the size
    # to the producer, which recomputes it after the search.
    assert _valid_share(DIVISIBLE, local_search=True) == 1.0
    assert _valid_share(DIVISIBLE, local_search=False) < 1.0


def test_the_search_leaves_derived_constraints_to_the_producer():
    grammar, _hard, plan = _parsed(DIVISIBLE)
    residual = tuple(
        c for name in plan.residual_fields for c in plan.field_classes[name].constraints
    )
    solver = LocalSearchSolver(grammar, plan, residual)
    texts = [c.format_as_spec() for c in solver._objective]
    assert not any(text.startswith("bytes(<size>)") for text in texts)
    assert any("%" in text for text in texts)


def test_local_search_outputs_are_reproducible_per_seed():
    def run(seed: int) -> list[bytes]:
        grammar, _hard, plan = _parsed(RUNS)
        random.seed(seed)
        producer = Producer(grammar, plan, local_search=True)
        return [producer.produce_one().to_bytes() for _ in range(10)]

    assert run(5) == run(5)
    assert run(5) != run(6)


def test_inference_keeps_a_class_that_only_local_search_can_build():
    # Each class of the choice needs the opaque run total, which only a search meets.
    text = RUNS.replace(
        "<start> ::= <size> <width> <runs>",
        "<start> ::= <tag> <size> <width> <runs>\n<tag> ::= b'a' | b'b'",
    )
    grammar, constraints = parse(text, use_stdlib=False, use_cache=False)
    random.seed(0)
    classes, report = infer_partition(grammar, constraints, local_search=True)
    assert len(classes) == 2 and not report.infeasible


@pytest.mark.parametrize("art", [False, True])
def test_a_class_draws_again_while_every_residual_search_failed(art):
    from fandango.evolution.algorithm.tablao.sampler import (
        _UNSOLVED_RETRIES,
        PartitionSampler,
    )

    grammar, constraints = parse(RUNS, use_stdlib=False, use_cache=False)
    random.seed(1)
    generator = PartitionSampler(grammar, constraints, use_art=art)
    draws = []

    def failing(draw, solved_after):
        def wrapped():
            tree = draw()
            draws.append(tree)
            tree.unsolved = len(draws) <= solved_after
            return tree

        return wrapped

    producer: Any = generator._classes[0].producer
    original = producer.produce_one
    producer.produce_one = failing(original, solved_after=3)
    tree: Any = generator.step()
    assert not tree.unsolved and len(draws) >= 4
    # When every draw fails, the class stops after the extra draws and emits a failed one.
    draws.clear()
    producer.produce_one = failing(original, solved_after=10_000)
    tree = generator.step()
    assert (
        tree.unsolved and _UNSOLVED_RETRIES < len(draws) <= 2 * _UNSOLVED_RETRIES + 10
    )


def test_a_tree_that_misses_a_domain_constraint_is_marked():
    # A rule over the whole input that no draw meets (as CBOR's distinct map keys when a key
    # field resolved later repeats another): the producer marks the tree instead of passing it
    # on unnoticed. Without local search nothing is marked.
    text = (
        "<start> ::= <a> <b>\n<a> ::= <byte>\n<b> ::= <byte>\n"
        + _BYTE
        + "where never(bytes(<start>))\n"
        "def never(s):\n"
        "    return False\n"
    )
    grammar, _hard, plan = _parsed(text)
    random.seed(0)
    assert getattr(
        Producer(grammar, plan, local_search=True).produce_one(), "unsolved", False
    )
    assert not hasattr(Producer(grammar, plan).produce_one(), "unsolved")
