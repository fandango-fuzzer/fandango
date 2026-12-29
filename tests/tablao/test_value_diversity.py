"""
Diversity inside a class.

The value profile aligns terminal values by position, including the sources of a generator;
the profile distance is zero for equal inputs and grows with value and size differences.
Adaptive random testing (`use_art`) spreads a class's outputs over values, reproducibly per
seed. Count weighting (`use_count_weights`) chooses among the alternatives of a field of fixed
length in proportion to the strings they derive, so a literal alternative that another
alternative also derives no longer takes half of the draws.
"""

from __future__ import annotations

import logging
import random
import statistics

from fandango.api import Fandango
from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.counting import count_strings, weighted_index
from fandango.evolution.algorithm.tablao.diversity import (
    profile_distance,
    value_profile,
)
from fandango.evolution.algorithm.tablao.planner import Planner
from fandango.evolution.algorithm.tablao.producer import Producer
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler
from fandango.language.parse.parse import parse
from fandango.language.symbols.non_terminal import NonTerminal
from tests.utils import RESOURCES_ROOT

_BYTE = "<byte> ::= rb'[\\x00-\\xff]'\n"
TWO_BYTES = "<start> ::= <v> <w>\n<v> ::= <byte>\n<w> ::= <byte>\n" + _BYTE
ROW = (
    "<start> ::= <tag> <row>\n<tag> ::= <byte>\n<row> ::= b'\\x00\\x00' | <byte>{2,8}\n"
    + _BYTE
    + "where len(bytes(<row>)) == 2\n"
)


def _spec(text: str):
    return parse(text, use_stdlib=False, use_cache=False)


def _nearest(outputs: list[bytes]) -> float:
    """Mean distance from each two-byte output to its nearest other output."""
    return statistics.mean(
        min(
            abs(a[0] - b[0]) + abs(a[1] - b[1]) for j, b in enumerate(outputs) if j != i
        )
        for i, a in enumerate(outputs)
    )


def _generate(text: str, seed: int, count: int, **options) -> list[bytes]:
    grammar, constraints = _spec(text)
    random.seed(seed)
    generator = PartitionSampler(grammar, constraints, **options)
    return [tree.to_bytes() for tree in generator.generate(count)]


def test_profile_distance_is_zero_for_equal_values_and_grows_with_differences():
    grammar, _constraints = _spec(TWO_BYTES)
    low = grammar.parse(b"\x00\x00")
    near = grammar.parse(b"\x00\x10")
    far = grammar.parse(b"\xff\xff")
    a, b, c = value_profile(low), value_profile(near), value_profile(far)
    assert profile_distance(a, a) == 0.0
    assert 0.0 < profile_distance(a, b) < profile_distance(a, c) <= 1.0
    assert profile_distance(a, c) == profile_distance(c, a)


def test_a_missing_position_counts_as_a_full_difference():
    grammar, _constraints = _spec("<start> ::= <byte>+\n" + _BYTE)
    short = value_profile(grammar.parse(b"\x05"))
    long = value_profile(grammar.parse(b"\x05\x05\x05\x05"))
    assert profile_distance(short, long) == 0.75


def test_the_profile_includes_the_sources_of_a_generator():
    with (RESOURCES_ROOT / "png25.fan").open() as source:
        fan = Fandango(source, logging_level=logging.CRITICAL, use_cache=False)
    random.seed(0)
    tree = fan.grammar.fuzz(NonTerminal("<start>"))
    chains = {chain for chain, _rank in value_profile(tree)}
    assert any("<row1_pixels>" in chain for chain in chains)


def test_art_spreads_the_outputs_of_a_class_over_values():
    for seed in range(3):
        plain = _nearest(_generate(TWO_BYTES, seed, 40, use_art=False))
        spread = _nearest(_generate(TWO_BYTES, seed, 40))
        assert spread > plain + 5


def test_art_outputs_are_reproducible_per_seed():
    assert _generate(TWO_BYTES, 7, 20, use_art=True) == _generate(
        TWO_BYTES, 7, 20, use_art=True
    )


def test_strings_are_counted_per_alternative_and_length():
    grammar, _constraints = _spec(ROW)
    alternatives = grammar.rules[NonTerminal("<row>")].alternatives
    assert [count_strings(grammar, a, 2, True) for a in alternatives] == [1, 256**2]
    assert [count_strings(grammar, a, 3, True) for a in alternatives] == [0, 256**3]
    random.seed(0)
    draws = [weighted_index([1, 3]) for _ in range(400)]
    assert 0.65 < draws.count(1) / 400 < 0.85


def test_count_weights_stop_a_literal_alternative_from_taking_half_the_rows():
    grammar, constraints = _spec(ROW)
    plan = Planner(grammar).create_plans(
        ConstraintAnalyzer(constraints).detect_modes()
    )[0]

    def zero_rows(count_weights: bool) -> int:
        random.seed(1)
        producer = Producer(grammar, plan, count_weights=count_weights)
        rows = [producer.produce_one().to_bytes()[1:] for _ in range(100)]
        assert all(len(row) == 2 for row in rows)
        return sum(row == b"\x00\x00" for row in rows)

    assert zero_rows(False) > 40
    assert zero_rows(True) < 3


def test_a_profile_holds_at_most_the_first_terminals():
    from fandango.evolution.algorithm.tablao import diversity

    grammar, _constraints = _spec("<start> ::= <byte>+\n" + _BYTE)
    profile = value_profile(grammar.parse(bytes(range(256)) * 4))
    assert len(profile) == diversity._PROFILE_TERMINALS
