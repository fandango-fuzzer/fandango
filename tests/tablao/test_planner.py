"""
Tests for Planner and GenerationPlan.

Verifies plans classify all fields, order them so sources precede dependents (positive),
and handle cycles, residual blocks, empty modes, and unknown nonterminals (negative).
"""

import pytest

from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.classifier import FieldKind
from fandango.evolution.algorithm.tablao.planner import Planner
from fandango.language.parse.parse import parse

from .fixtures import parse_spec


def _plans(name):
    grammar, constraints = parse_spec(name)
    modes = ConstraintAnalyzer(constraints).detect_modes()
    return Planner(grammar).create_plans(modes)


# --- positive --------------------------------------------------------------------


def test_length_plan_orders_source_before_derived():
    """In the length spec, <data> (source) is ordered before <len> (derived)."""
    (plan,) = _plans("length_derive")
    assert plan.order.index("<data>") < plan.order.index("<len>")
    assert plan.kind_of("<len>") is FieldKind.DERIVED
    assert plan.kind_of("<data>") is FieldKind.FREE


def test_disjunction_yields_one_plan_per_class():
    """A disjunctive spec yields one plan per mode."""
    plans = _plans("disjunction")
    assert len(plans) == 2
    for p in plans:
        assert len(p.order) == len(p.field_classes)


def test_no_constraint_plan_is_all_free():
    """A spec with no constraints compiles to an all-free plan."""
    (plan,) = _plans("no_constraint")
    assert plan.is_all_free
    assert plan.order == ()
    assert plan.kind_of("<a>") is FieldKind.FREE  # default


def test_plan_covers_every_constrained_field():
    """Every classified field appears exactly once in the order."""
    (plan,) = _plans("conjunction")
    assert sorted(plan.order) == sorted(plan.field_classes)
    assert len(plan.order) == len(set(plan.order))


def test_chain_orders_transitively():
    """A derivation chain orders each field after its source."""
    spec = (
        "<start> ::= <a> <b> <cc>\n"
        "<a> ::= <d>+\n<b> ::= <d>+\n<cc> ::= <d>+\n"
        '<d> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"\n'
        "where int(<a>) == int(<b>) + 1\n"  # a from b
        "where int(<b>) == int(<cc>) + 1\n"  # b from cc
    )
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    modes = ConstraintAnalyzer(constraints).detect_modes()
    (plan,) = Planner(grammar).create_plans(modes)
    assert plan.order.index("<cc>") < plan.order.index("<b>") < plan.order.index("<a>")


def test_scalar_defuse_plan_marks_reference():
    """The def-use spec marks both fields REFERENCE."""
    (plan,) = _plans("scalar_defuse")
    assert plan.kind_of("<use>") is FieldKind.REFERENCE
    assert plan.kind_of("<decl>") is FieldKind.REFERENCE


# --- negative / edge -------------------------------------------------------------


def test_cycle_fields_are_residual_and_still_ordered():
    """A cyclic spec puts both fields in residual but still produces a total order."""
    spec = (
        "<start> ::= <a> <b>\n"
        "<a> ::= <d>+\n<b> ::= <d>+\n"
        '<d> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"\n'
        "where int(<a>) == int(<b>) + 1\n"
        "where int(<b>) == int(<a>) + 1\n"
    )
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    modes = ConstraintAnalyzer(constraints).detect_modes()
    (plan,) = Planner(grammar).create_plans(modes)
    assert plan.residual_fields == {"<a>", "<b>"}
    assert sorted(plan.order) == ["<a>", "<b>"]


def test_unknown_nonterminal_raises():
    """Negative: a mode whose field is absent from the planner's grammar is rejected."""
    # Constraints reference <a>; plan against a grammar that lacks <a>.
    _g_with_a, constraints = parse(
        '<start> ::= <a>\n<a> ::= <d>+\n<d> ::= "0" | "1"\nwhere int(<a>) > 5\n',
        use_stdlib=False,
        use_cache=False,
    )
    other_grammar, _ = parse(
        '<start> ::= <z>\n<z> ::= "q"\n', use_stdlib=False, use_cache=False
    )
    modes = ConstraintAnalyzer(constraints).detect_modes()
    with pytest.raises(ValueError):
        Planner(other_grammar).create_plans(modes)


def test_every_fixture_plans_without_error():
    """Generic: every fixture compiles to plans covering all its fields."""
    from .fixtures import SPECS

    for name in SPECS:
        for plan in _plans(name):
            assert sorted(plan.order) == sorted(plan.field_classes)
