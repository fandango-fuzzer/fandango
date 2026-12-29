"""
Def-use ReferenceResolver, end to end.

Verifies that `<use> == <decl>` outputs hold by construction (the use copies the def),
across many samples and via the full pipeline.
"""

import random

from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.planner import Planner
from fandango.evolution.algorithm.tablao.producer import Producer
from fandango.language.symbols.non_terminal import NonTerminal

from .fixtures import parse_spec


def _producer(name, **kw):
    grammar, constraints = parse_spec(name)
    modes = ConstraintAnalyzer(constraints).detect_modes()
    plan = Planner(grammar).create_plans(modes)[0]
    hard = [c for c in constraints if isinstance(c, Constraint)]
    return Producer(grammar, plan, **kw), hard


def test_scalar_defuse_outputs_valid_by_construction():
    """Every output satisfies `<use> == <decl>` without checking."""
    random.seed(0)
    producer, hard = _producer("scalar_defuse")
    produced = [producer.produce_one() for _ in range(50)]
    assert len(produced) == 50
    for tree in produced:
        assert all(c.check(tree) for c in hard)


def test_use_equals_decl_concretely():
    """The use field literally equals the decl field in a produced output."""
    random.seed(1)
    producer, _hard = _producer("scalar_defuse")
    tree = producer.produce_one()
    use = str(tree.find_all_nodes(NonTerminal("<use>"))[0])
    decl = str(tree.find_all_nodes(NonTerminal("<decl>"))[0])
    assert use == decl
