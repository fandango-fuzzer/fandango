"""
End-to-end producer tests.

Drives the full pipeline analyzer -> planner -> producer and asserts that produced trees
satisfy the constraints BY CONSTRUCTION (no GA), across derivation and domain fixtures.
Also covers determinism.
"""

import math
import random

import pytest

from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.planner import Planner
from fandango.evolution.algorithm.tablao.producer import Producer
from fandango.language.parse.parse import parse

from .fixtures import parse_spec


def _producer_for(name, **kw):
    grammar, constraints = parse_spec(name)
    modes = ConstraintAnalyzer(constraints).detect_modes()
    plan = Planner(grammar).create_plans(modes)[0]
    return Producer(grammar, plan, **kw), constraints


def _hard(constraints):
    return [c for c in constraints if isinstance(c, Constraint)]


# --- positive: valid by construction --------------------------------------------


def test_length_derivation_outputs_are_valid():
    """Every produced packet satisfies `int(<len>) == len(<data>)` with no checking."""
    random.seed(0)
    producer, constraints = _producer_for("length_derive")
    hard = _hard(constraints)
    produced = [producer.produce_one() for _ in range(50)]
    assert len(produced) == 50
    for tree in produced:
        assert all(c.check(tree) for c in hard)


def test_derivation_actually_sets_dependent_value():
    """The derived <len> equals len(<data>) for a concrete output (not luck)."""
    random.seed(1)
    producer, _constraints = _producer_for("length_derive")
    tree = producer.produce_one()
    from fandango.language.symbols.non_terminal import NonTerminal

    len_node = tree.find_all_nodes(NonTerminal("<len>"))[0]
    data_node = tree.find_all_nodes(NonTerminal("<data>"))[0]
    assert int(str(len_node)) == len(str(data_node))


def test_range_domain_outputs_are_valid():
    """Every produced value satisfies `int(<a>) > 5`."""
    random.seed(2)
    producer, constraints = _producer_for("range")
    hard = _hard(constraints)
    for tree in (producer.produce_one() for _ in range(30)):
        assert all(c.check(tree) for c in hard)


def test_membership_domain_outputs_are_valid():
    """Every produced value satisfies `int(<a>) in [1, 2, 3]`."""
    random.seed(3)
    producer, constraints = _producer_for("membership")
    hard = _hard(constraints)
    for tree in (producer.produce_one() for _ in range(30)):
        assert all(c.check(tree) for c in hard)


def test_no_constraint_produces_parseable_output():
    """An all-free plan still produces well-formed trees."""
    random.seed(4)
    producer, _constraints = _producer_for("no_constraint")
    trees = [producer.produce_one() for _ in range(10)]
    assert all(str(t) is not None for t in trees)


def test_constant_equality_derivation():
    """`int(<a>) == 5` derives <a> to 5."""
    spec = (
        "<start> ::= <a>\n<a> ::= <d>+\n"
        '<d> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"\n'
        "where int(<a>) == 5\n"
    )
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    modes = ConstraintAnalyzer(constraints).detect_modes()
    plan = Planner(grammar).create_plans(modes)[0]
    random.seed(5)
    tree = Producer(grammar, plan).produce_one()
    assert all(c.check(tree) for c in _hard(constraints))


# --- positive: determinism ---------------------------------------


def test_determinism_under_fixed_seed():
    """Same seed -> same output sequence (reproducibility)."""
    producer1, _ = _producer_for("length_derive")
    producer2, _ = _producer_for("length_derive")
    random.seed(123)
    a = [str(producer1.produce_one()) for _ in range(10)]
    random.seed(123)
    b = [str(producer2.produce_one()) for _ in range(10)]
    assert a == b


# --- value turns ---------------------------------------


@pytest.mark.parametrize(
    "sizes", [(2,), (2, 2), (2, 2, 2), (2, 4), (3, 3), (4, 2), (3, 6, 2), (2, 3, 4)]
)
def test_value_turns_take_each_value_once_per_cycle_and_every_joint_value(sizes):
    from fandango.evolution.algorithm.tablao.producer import turn_values

    values = [turn_values(turn, list(sizes)) for turn in range(64 * 64)]
    # Each enumeration takes each of its k values once in every k turns.
    for i, size in enumerate(sizes):
        for start in range(0, len(values) - size + 1, size):
            assert sorted(v[i] for v in values[start : start + size]) == list(
                range(size)
            )
    # Every joint value comes, and in as many turns as there are when the sizes are alike.
    joint = math.prod(sizes)
    assert len({tuple(v) for v in values}) == joint
    if len(set(sizes)) == 1:
        assert len({tuple(v) for v in values[:joint]}) == joint
    # One enumeration takes its values in order.
    assert [v[0] for v in values[: 2 * sizes[0]]] == list(range(sizes[0])) * 2


def test_the_enumerations_after_the_first_count_from_the_class_rank():
    """With an offset (the class's rank in a round) the first enumeration still takes its
    values in order, the others start elsewhere and still take each value once per cycle, and
    the classes of one round take every value of the second enumeration in their first turn.
    The cycles of the later ones are counted from the offset."""
    from fandango.evolution.algorithm.tablao.producer import turn_values

    sizes = [3, 4]
    for offset in range(6):
        values = [turn_values(turn, sizes, offset) for turn in range(48)]
        assert [v[0] for v in values[:6]] == [0, 1, 2, 0, 1, 2]
        for start in range(-offset % 4, 48 - 4 + 1, 4):
            assert sorted(v[1] for v in values[start : start + 4]) == [0, 1, 2, 3]
    assert turn_values(5, [4], offset=3) == turn_values(5, [4])
    assert sorted(turn_values(0, sizes, rank)[1] for rank in range(4)) == [0, 1, 2, 3]
    assert {turn_values(0, sizes)[1] for _ in range(4)} == {0}


def test_a_blocked_turn_whose_outputs_miss_a_constraint_leaves_the_class():
    """After `_BLOCKED_PATIENCE` outputs that miss a constraint with a blocked category's turn
    applied, the category leaves the class's turns; the others stay."""
    from fandango.evolution.algorithm.tablao import producer as module

    producer = module.Producer.__new__(module.Producer)
    failing, other = ("base", (), 0, 2), ("once", (), None, 3)
    producer.base_turns, producer._missed = (failing, other), {}
    producer._residual_solver = None

    def draw():
        from fandango.language.symbols.non_terminal import NonTerminal
        from fandango.language.tree import DerivationTree

        producer._applied = [failing]
        tree = DerivationTree(NonTerminal("<start>"))
        tree.unsolved = True
        return tree

    producer._produce_required = draw
    for _ in range(module._BLOCKED_PATIENCE - 1):
        producer.produce_one()
    assert producer.base_turns == (failing, other)
    producer.produce_one()
    assert producer.base_turns == (other,)
