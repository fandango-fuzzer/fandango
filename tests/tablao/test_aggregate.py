"""
Collection-element resolvers.

Covers the UniquenessResolver, which fills a repeated field so its elements are distinct
and/or sorted. Positive cases prove validity by construction end to end; negative cases
prove infeasible domains are handled gracefully (best-effort, no crash/hang) and that
detection does not misfire on ordinary scalar constraints.

These shapes use Fandango's star operator (`*<item>`) so a comprehension iterates the whole
collection of matches; without it a symbol reference is universally quantified per element.
"""

import random

import pytest

from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.classifier import FieldClassifier, FieldKind
from fandango.evolution.algorithm.tablao.dependencies import DependencyGraph
from fandango.evolution.algorithm.tablao.planner import Planner
from fandango.evolution.algorithm.tablao.producer import Producer
from fandango.evolution.algorithm.tablao.resolvers.aggregate import UniquenessResolver
from fandango.evolution.algorithm.tablao.resolvers.base import GenerationContext
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler
from fandango.language.symbols.non_terminal import NonTerminal
from tests.tablao.fixtures import parse, parse_spec

_DIGIT = '<digit> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"\n'


def _item_values(tree) -> list[str]:
    """The string values of every `<item>` occurrence in a produced tree."""
    return [str(n) for n in tree.find_all_nodes(NonTerminal("<item>"))]


# --- detection / classification -------------------------------------------------


def test_uniqueness_detected_and_classified():
    """The uniqueness fixture's repeated field classifies as UNIQUENESS, kind 'uniqueness'."""
    _g, constraints = parse_spec("uniqueness")
    classes = FieldClassifier(constraints).classify()
    fc = classes["<item>"]
    assert fc.kind is FieldKind.UNIQUENESS
    assert fc.collection_kind == "uniqueness"


def test_sortedness_detected_and_classified():
    """The sortedness fixture classifies its field UNIQUENESS with kind 'sortedness'."""
    _g, constraints = parse_spec("sortedness")
    classes = FieldClassifier(constraints).classify()
    fc = classes["<item>"]
    assert fc.kind is FieldKind.UNIQUENESS
    assert fc.collection_kind == "sortedness"


def test_scalar_constraint_not_flagged_collection():
    """Negative: an ordinary scalar equality has no collection_kind (no false positive)."""
    _g, constraints = parse_spec("length_derive")
    deps = DependencyGraph(constraints).deps
    assert all(dep.collection_kind is None for dep in deps)


# --- positive: valid by construction --------------------------------------------


def test_uniqueness_elements_all_distinct():
    """Every produced output has pairwise-distinct elements (and satisfies the constraint)."""
    random.seed(0)
    grammar, constraints = parse_spec("uniqueness")
    hard = [c for c in constraints if isinstance(c, Constraint)]
    modes = ConstraintAnalyzer(constraints).detect_modes()
    plan = Planner(grammar).create_plans(modes)[0]
    producer = Producer(grammar, plan)
    for tree in (producer.produce_one() for _ in range(40)):
        values = _item_values(tree)
        assert len(values) == len(set(values))
        assert all(c.check(tree) for c in hard)


def test_sortedness_elements_in_order():
    """Every produced output has numerically non-decreasing elements."""
    random.seed(1)
    grammar, constraints = parse_spec("sortedness")
    hard = [c for c in constraints if isinstance(c, Constraint)]
    modes = ConstraintAnalyzer(constraints).detect_modes()
    plan = Planner(grammar).create_plans(modes)[0]
    producer = Producer(grammar, plan)
    for tree in (producer.produce_one() for _ in range(40)):
        ints = [int(v) for v in _item_values(tree)]
        assert ints == sorted(ints)
        assert all(c.check(tree) for c in hard)


def test_unique_sorted_combined():
    """Two constraints on one field (distinct AND sorted) compose to 'unique_sorted'."""
    random.seed(2)
    spec = (
        "<start> ::= <items>\n"
        '<items> ::= <item> "," <items> | <item>\n'
        "<item> ::= <digit>+\n"
        + _DIGIT
        + "where len({str(x) for x in *<item>}) == len([x for x in *<item>])\n"
        + "where [int(str(x)) for x in *<item>] == sorted(int(str(x)) for x in *<item>)\n"
    )
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    hard = [c for c in constraints if isinstance(c, Constraint)]
    classes = FieldClassifier(constraints).classify()
    assert classes["<item>"].collection_kind == "unique_sorted"
    modes = ConstraintAnalyzer(constraints).detect_modes()
    plan = Planner(grammar).create_plans(modes)[0]
    producer = Producer(grammar, plan)
    for tree in (producer.produce_one() for _ in range(30)):
        ints = [int(v) for v in _item_values(tree)]
        assert ints == sorted(ints)
        assert len(ints) == len(set(ints))
        assert all(c.check(tree) for c in hard)


def test_uniqueness_via_the_partition_sampler():
    """End to end through the partition sampler: uniqueness outputs are valid by construction."""
    random.seed(3)
    grammar, constraints = parse_spec("uniqueness")
    hard = [c for c in constraints if isinstance(c, Constraint)]
    gen = PartitionSampler(grammar, constraints)
    produced = list(gen.generate(30))
    assert len(produced) == 30
    for tree in produced:
        assert all(c.check(tree) for c in hard)


def test_set_field_values_assigns_per_occurrence():
    """Unit: set_field_values gives each occurrence its own value (not one for all)."""
    grammar, _ = parse_spec("uniqueness")
    tree = grammar.parse("3,3,3", start=NonTerminal("<start>"))
    assert tree is not None
    ctx = GenerationContext(grammar, tree)
    ctx.set_field_values("<item>", ["1", "2", "5"])
    assert _item_values(ctx.tree) == ["1", "2", "5"]


# --- negative -------------------------------------------------------------------


def test_set_field_values_count_mismatch_raises():
    """Negative: a value/occurrence count mismatch is rejected, not silently misapplied."""
    grammar, _ = parse_spec("uniqueness")
    tree = grammar.parse("1,2,3", start=NonTerminal("<start>"))
    assert tree is not None
    ctx = GenerationContext(grammar, tree)
    with pytest.raises(ValueError):
        ctx.set_field_values("<item>", ["7", "8"])  # 2 values for 3 occurrences


def test_infeasible_domain_handled_gracefully():
    """Negative: when the element domain is too small for distinct values, the resolver
    leaves duplicates (best-effort) rather than crashing or hanging."""
    spec = (
        "<start> ::= <items>\n"
        '<items> ::= <item> "," <items> | <item>\n'
        '<item> ::= "0" | "1"\n'  # domain of size 2
        + "where len({str(x) for x in *<item>}) == len([x for x in *<item>])\n"
    )
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    classes = FieldClassifier(constraints).classify()
    resolver = UniquenessResolver(classes["<item>"])
    # Three occurrences but only two possible distinct values -> cannot satisfy.
    tree = grammar.parse("0,1,0", start=NonTerminal("<start>"))
    assert tree is not None
    ctx = GenerationContext(grammar, tree)
    resolver.apply(ctx, "<item>")  # must not raise / hang
    values = _item_values(ctx.tree)
    assert len(set(values)) <= 2  # infeasible: cannot reach 3 distinct
