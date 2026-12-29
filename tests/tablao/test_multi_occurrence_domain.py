"""
A bounded DOMAIN field that appears more than once must be repaired on EVERY occurrence.

A bare `<dim>` in `int(<dim>) <= N` binds every occurrence (PDF's MediaBox is `[0 0 <dim>
<dim>]`). The DomainResolver applies one resolved value to all occurrences (`set_field`), so
its candidate check must also verify against ALL occurrences. Verifying against a single
occurrence while a sibling kept its (out-of-domain) fuzzed value wrongly rejected a valid
candidate, fell into a doomed rejection-sampling storm, and LEFT THE FIELD UNREPAIRED: both a
throughput sink and a correctness bug. These tests pin the all-occurrence repair.
"""

import random

from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler
from fandango.language.parse.parse import parse

# `<dim>` is an unbounded-length decimal, so free fuzzing frequently exceeds the bound and the
# resolver must repair it; it appears twice, so a single-occurrence check would miss a sibling.
_SPEC = (
    "<start> ::= '[' <dim> ' ' <dim> ']'\n"
    "<dim> ::= <onenine> <digits> | <onenine>\n"
    "<digits> ::= <digit> | <digit> <digits>\n"
    "<onenine> ::= '1' | '2' | '3' | '4' | '5' | '6' | '7' | '8' | '9'\n"
    "<digit> ::= '0' | '1' | '2' | '3' | '4' | '5' | '6' | '7' | '8' | '9'\n"
    "where int(<dim>) <= 100\n"
)
_BOUND = 100


def _dims(tree) -> list[int]:
    inner = str(tree)[1:-1]  # strip the surrounding [ ]
    return [int(part) for part in inner.split(" ")]


def _setup():
    grammar, constraints = parse(_SPEC, use_cache=False)
    hard = [c for c in constraints if isinstance(c, Constraint)]
    return grammar, hard, constraints


def test_all_occurrences_repaired_to_domain():
    """Every occurrence of the repeated DOMAIN field is within the bound, on every output."""
    random.seed(0)
    grammar, hard, constraints = _setup()
    gen = PartitionSampler(grammar, constraints)
    produced = 0
    for tree in gen.generate(60):
        produced += 1
        for value in _dims(tree):
            assert value <= _BOUND, f"occurrence {value} exceeds bound in {str(tree)!r}"
        assert all(c.check(tree) for c in hard)
    assert produced == 60


def test_no_output_left_out_of_domain():
    """The constraint holds for 100% of outputs (the old bug left ~3% of dims > bound)."""
    random.seed(7)
    grammar, hard, constraints = _setup()
    gen = PartitionSampler(grammar, constraints)
    trees = list(gen.generate(120))
    assert trees
    assert all(c.check(t) for t in trees for c in hard)
