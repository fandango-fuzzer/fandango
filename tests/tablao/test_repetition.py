"""
Repetition counts as categories inside a class.

With `use_repetitions`, a bounded repetition's count is drawn uniformly from its bounds
whatever the node budget of the draw, except where a residual constraint reads it.
"""

from __future__ import annotations

import random
from typing import Any

from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.planner import Planner
from fandango.evolution.algorithm.tablao.repetition import (
    CountedRepetition,
    residual_scope,
    stratify_counts,
)
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler

from .fixtures import parse

_BYTE = "<byte> ::= rb'[\\x00-\\xff]'\n"
# One to three items, each an 'a' or a 'b' record.
ITEMS = "<start> ::= <item>{1,3}\n<item> ::= b'a' <byte> | b'b' <byte>\n" + _BYTE
# Zero to four records.
RECORDS = "<start> ::= b'R' <record>{0,4}\n<record> ::= b'r' <byte>\n" + _BYTE


def _spec(text: str):
    return parse(text, use_stdlib=False, use_cache=False)


def _kinds(raw: bytes) -> set[int]:
    return {raw[i] for i in range(0, len(raw), 2)}


# Members of over a hundred derivation-tree nodes each: Fandango's node budget stops the
# repetition at one member.
LARGE = (
    "<start> ::= <member>{1,4}\n<member> ::= b'M' <body>\n<body> ::= <byte>{100}\n"
    + _BYTE
)


def _counts(stratify: bool, seed: int = 3, draws: int = 90) -> list[int]:
    grammar, constraints = _spec(LARGE)
    random.seed(seed)
    generator = PartitionSampler(grammar, constraints, use_repetitions=stratify)
    return [len(generator.step().to_bytes()) // 101 for _ in range(draws)]


def test_counts_are_drawn_from_the_bounds_whatever_the_budget(monkeypatch):
    # A budget that does not grow with the smallest derivation (`producer.fuzz_budget`).
    monkeypatch.setattr(
        "fandango.evolution.algorithm.tablao.producer.fuzz_budget",
        lambda *_args: random.randint(32, 200),
    )
    plain = _counts(False)
    counted = _counts(True)
    assert plain.count(1) > 0.9 * len(plain)
    for count in range(1, 5):
        assert 0.1 < counted.count(count) / len(counted) < 0.4


# A run-length line whose run counts must add up to the width, stated only by a helper
# function: the constraint is residual, and it reads the repetition of runs.
RUNS = (
    "<start> ::= <width> <runs>\n<width> ::= <byte>\n"
    "<runs> ::= <run>{1,4}\n<run> ::= <n> <v>\n<n> ::= <byte>\n<v> ::= <byte>\n"
    + _BYTE
    + "where int.from_bytes(bytes(<width>), 'little') >= 1\n"
    "where int.from_bytes(bytes(<width>), 'little') <= 6\n"
    "where run_total(bytes(<runs>)) == int.from_bytes(bytes(<width>), 'little')\n"
    "def run_total(s):\n"
    "    counts = s[0::2]\n"
    "    return sum(counts) if all(counts) else None\n"
)


def _counted(grammar) -> list[str]:
    found = []

    def visit(node):
        if isinstance(node, CountedRepetition):
            element: Any = node.node
            found.append(element.symbol.name())
        for child in node.children():
            visit(child)

    for rule in grammar.rules.values():
        visit(rule)
    return found


def test_a_repetition_that_a_residual_constraint_reads_keeps_fandangos_count():
    grammar, constraints = _spec(RUNS)
    hard = [c for c in constraints if isinstance(c, Constraint)]
    plan = Planner(grammar).create_plans(
        ConstraintAnalyzer(constraints).detect_modes()
    )[0]
    scope = residual_scope(grammar, plan)
    assert {"<runs>", "<run>"} <= scope
    assert _counted(stratify_counts(grammar, hard)) == ["<run>"]
    assert _counted(stratify_counts(grammar, hard, scope)) == []


def test_stratified_counts_are_reproducible_per_seed():
    assert _counts(True, seed=5, draws=20) == _counts(True, seed=5, draws=20)


# Chunks whose length field a constraint without a quantifier relates to their body: Fandango
# checks it on every pair of a length and a body, so two chunks of different bodies fail it.
CHUNKS = (
    "<start> ::= b'C' <chunk>{0,3}\n<chunk> ::= <size> <body>\n<size> ::= <byte>\n"
    "<body> ::= <byte>{1,4}\n"
    + _BYTE
    + "where bytes(<size>) == len(bytes(<body>)).to_bytes(1, 'little')\n"
)


def test_a_repetition_of_coupled_elements_draws_at_most_one():
    grammar, constraints = _spec(CHUNKS)
    hard = [c for c in constraints if isinstance(c, Constraint)]
    counted = stratify_counts(grammar, hard)
    rule = counted.rules[next(s for s in counted.rules if s.name() == "<start>")]
    repetition = next(n for n in rule.children() if isinstance(n, CountedRepetition))
    assert (repetition.min, repetition.largest, repetition._max) == (0, 1, 3)
