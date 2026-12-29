"""
The universal fallback (ResidualSolver).

Proves generality: opaque, coupled constraints that no constructive resolver handles are
still satisfied (guided reduced-space search). Covers solvable opaque specs end to end
(positive) and unsatisfiable / budget cases (negative).
"""

import random

from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.classifier import FieldClassifier, FieldKind
from fandango.evolution.algorithm.tablao.planner import Planner
from fandango.evolution.algorithm.tablao.producer import Producer
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler
from fandango.language.parse.parse import parse

_DIGITS = '<d> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"\n'


def _setup(where):
    spec = "<start> ::= <a> <b>\n<a> ::= <d>+\n<b> ::= <d>+\n" + _DIGITS + where
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    hard = [c for c in constraints if isinstance(c, Constraint)]
    modes = ConstraintAnalyzer(constraints).detect_modes()
    plan = Planner(grammar).create_plans(modes)[0]
    return grammar, hard, Producer(grammar, plan)


def test_opaque_coupling_is_classified_residual():
    """`int(<a>) + int(<b>) > 10` couples both fields -> RESIDUAL (no constructive resolver)."""
    spec = (
        "<start> ::= <a> <b>\n<a> ::= <d>+\n<b> ::= <d>+\n"
        + _DIGITS
        + ("where int(<a>) + int(<b>) > 10\n")
    )
    _g, constraints = parse(spec, use_stdlib=False, use_cache=False)
    classes = FieldClassifier(constraints).classify()
    assert classes["<a>"].kind is FieldKind.RESIDUAL
    assert classes["<b>"].kind is FieldKind.RESIDUAL


def test_opaque_coupling_solved_by_construction():
    """Every output satisfies an opaque coupled constraint via the residual solver."""
    random.seed(0)
    _g, hard, producer = _setup("where int(<a>) + int(<b>) > 10\n")
    produced = [producer.produce_one() for _ in range(40)]
    assert len(produced) == 40
    for tree in produced:
        assert all(c.check(tree) for c in hard)


def test_opaque_equality_solved():
    """An opaque equality `int(<a>) + int(<b>) == 7` (Nop suggestion) is solved by search.

    Single-digit fields keep the coupled search space tractable; exact-equality coupling
    over wide fields is a known weak spot of the coarse hill-climb.
    """
    spec = (
        "<start> ::= <a> <b>\n<a> ::= <d>\n<b> ::= <d>\n"
        + _DIGITS
        + "where int(<a>) + int(<b>) == 7\n"
    )
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    hard = [c for c in constraints if isinstance(c, Constraint)]
    modes = ConstraintAnalyzer(constraints).detect_modes()
    plan = Planner(grammar).create_plans(modes)[0]
    producer = Producer(grammar, plan)
    random.seed(1)
    for tree in (producer.produce_one() for _ in range(15)):
        assert all(c.check(tree) for c in hard)


def test_residual_via_the_partition_sampler():
    """End to end through the partition sampler: opaque spec yields valid outputs."""
    spec = (
        "<start> ::= <a> <b>\n<a> ::= <d>+\n<b> ::= <d>+\n"
        + _DIGITS
        + ("where int(<a>) + int(<b>) >= 5\n")
    )
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    hard = [c for c in constraints if isinstance(c, Constraint)]
    random.seed(2)
    gen = PartitionSampler(grammar, constraints)
    for tree in gen.generate(30):
        assert all(c.check(tree) for c in hard)


# --- negative -------------------------------------------------------------------


def test_residual_solver_bounded_terminates():
    """Negative: even an unsatisfiable spec terminates (no hang)."""
    random.seed(4)
    _g, _hard, producer = _setup(
        "where int(<a>) > 10 and int(<a>) < 3\n"  # single field, contradictory
    )
    # Should return a (best-effort) tree without hanging.
    tree = producer.produce_one()
    assert tree is not None


def test_refuzzing_a_generator_field_that_fails_is_no_move():
    """Re-fuzzing `<raw> := zlib.decompress(bytes(<payload>))` decompresses random bytes and
    raises; the search skips the move instead of failing the output."""
    spec = (
        "<start> ::= <tag> <payload>\n"
        "<tag> ::= <byte>\n"
        "<payload> ::= rb'[\\x00-\\xff]*' := zlib.compress(bytes(<raw>))\n"
        "<raw> ::= <byte>{1,4} := zlib.decompress(bytes(<payload>))\n"
        "<byte> ::= rb'[\\x00-\\xff]'\n"
        "where (bytes(<raw>)[0] ^ bytes(<tag>)[0]) == 0\n"
        "import zlib\n"
    )
    random.seed(0)
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    (mode,) = ConstraintAnalyzer(constraints).detect_modes()
    plan = Planner(grammar).create_plan(mode)
    assert {"<raw>", "<tag>"} <= plan.residual_fields
    producer = Producer(grammar, plan)
    for _ in range(5):
        assert producer.produce_one() is not None


def test_residual_fields_stay_inside_their_own_domain():
    """A residual field with constraints of its own starts inside that domain and the search
    never moves it out, so the coupling is only evaluated on in-domain values (BMP's run-length
    constraint builds a list as long as the height)."""
    spec = (
        "<start> ::= <h> <s>\n"
        "<h> ::= <byte> <byte> <byte> <byte>\n"
        "<s> ::= <byte>{1,4}\n"
        "<byte> ::= rb'[\\x00-\\xff]'\n"
        "where int.from_bytes(bytes(<h>), 'little') <= 3\n"
        "where len([0] * int.from_bytes(bytes(<h>), 'little')) == bytes(<s>)[0] % 4\n"
    )
    random.seed(0)
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    (mode,) = ConstraintAnalyzer(constraints).detect_modes()
    plan = Planner(grammar).create_plan(mode)
    assert {"<h>", "<s>"} <= plan.residual_fields
    producer = Producer(grammar, plan)
    hard = [c for c in constraints if isinstance(c, Constraint)]
    for _ in range(10):
        tree = producer.produce_one()
        assert int.from_bytes(tree.to_bytes()[:4], "little") <= 3
        assert all(c.check(tree) for c in hard)
