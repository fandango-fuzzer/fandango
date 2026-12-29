"""
Tests for ConstraintAnalyzer (disjunctive mode detection).

Covers positive cases (correct class splits for each constraint shape) and negative /
edge cases (no constraints, dedup, explosion guard, bad args). Tests are parametrized
over the shared fixtures so the analyzer is exercised generically, not on one example.
"""

import pytest

from fandango.constraints.conjunction import ConjunctionConstraint
from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.analyzer import (
    ConstraintAnalyzer,
    Mode,
)
from fandango.language.parse.parse import parse

from .fixtures import parse_spec


def _modes(name):
    _grammar, constraints = parse_spec(name)
    return ConstraintAnalyzer(constraints).detect_modes()


# --- positive: class counts per fixture shape -----------------------------------


def test_no_constraint_single_empty_mode():
    """No hard constraints -> exactly one mode with an empty constraint set."""
    modes = _modes("no_constraint")
    assert len(modes) == 1
    assert modes[0].constraints == ()
    assert modes[0].nonterminals == frozenset()


def test_single_comparison_is_one_mode():
    """A single non-disjunctive constraint yields one mode containing it."""
    modes = _modes("range")
    assert len(modes) == 1
    assert len(modes[0].constraints) == 1


def test_disjunction_splits_into_two_modes():
    """`A or B` yields two classes, each with one atom."""
    modes = _modes("disjunction")
    assert len(modes) == 2
    for m in modes:
        assert len(m.constraints) == 1


def test_flat_triple_disjunction_flattens_to_three_modes():
    """A flat `A or B or C` flattens to three classes."""
    modes = _modes("triple_disjunction")
    assert len(modes) == 3


def test_parenthesized_inner_disjunction_flattens_to_three_modes():
    """`(A or B) or C` is three classes: Fandango 1.3.2 parses the inner `or` too."""
    modes = _modes("paren_disjunction")
    assert len(modes) == 3


def test_conjunction_is_single_mode_with_both_atoms():
    """`A and B` is one class carrying both atoms."""
    modes = _modes("conjunction")
    assert len(modes) == 1
    assert len(modes[0].constraints) == 2


def test_mode_records_referenced_nonterminals():
    """Each mode reports the nonterminals its constraints reference."""
    modes = _modes("equality_derive")
    assert len(modes) == 1
    assert modes[0].nonterminals == {"<a>", "<b>"}


def test_soft_constraints_are_separated_not_split(monkeypatch):
    """Soft objectives are attached to every mode and never create classes."""
    # Build a spec with a disjunction plus a soft objective; soft must not multiply modes.
    spec = (
        "<start> ::= <a>\n"
        "<a> ::= <d>+\n"
        '<d> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"\n'
        "where int(<a>) > 5 or int(<a>) < 2\n"
        "minimizing int(<a>)\n"
    )
    _g, constraints = parse(spec, use_stdlib=False, use_cache=False)
    [c for c in constraints if isinstance(c, Constraint)]
    soft = [c for c in constraints if not isinstance(c, Constraint)]
    assert soft, "fixture should contain a soft objective"
    modes = ConstraintAnalyzer(constraints).detect_modes()
    assert len(modes) == 2  # only the hard disjunction splits
    for m in modes:
        assert len(m.soft) == len(soft)


# --- positive: cartesian product of multiple disjunctions ------------------------


def test_two_disjunctions_take_cartesian_product():
    """`(A or B) and (C or D)` yields four classes."""
    spec = (
        "<start> ::= <a> <b>\n"
        "<a> ::= <d>+\n"
        "<b> ::= <d>+\n"
        '<d> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"\n'
        "where int(<a>) > 5 or int(<a>) < 2\n"
        "where int(<b>) > 5 or int(<b>) < 2\n"
    )
    _g, constraints = parse(spec, use_stdlib=False, use_cache=False)
    modes = ConstraintAnalyzer(constraints).detect_modes()
    assert len(modes) == 4
    for m in modes:
        assert len(m.constraints) == 2


# --- negative / edge cases -------------------------------------------------------


def test_empty_constraint_list_yields_one_mode():
    """Negative: empty input still yields a single all-free mode (never empty list)."""
    modes = ConstraintAnalyzer([]).detect_modes()
    assert len(modes) == 1
    assert modes[0].constraints == ()


def test_duplicate_disjuncts_are_deduplicated():
    """Negative: `A or A` collapses to a single mode."""
    spec = (
        "<start> ::= <a>\n"
        "<a> ::= <d>+\n"
        '<d> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"\n'
        "where int(<a>) > 5 or int(<a>) > 5\n"
    )
    _g, constraints = parse(spec, use_stdlib=False, use_cache=False)
    modes = ConstraintAnalyzer(constraints).detect_modes()
    assert len(modes) == 1


def test_explosion_guard_falls_back_to_single_mode():
    """Negative: exceeding max_modes returns one unsplit mode (still correct)."""
    _g, constraints = parse_spec("triple_disjunction")  # would be 3 modes
    modes = ConstraintAnalyzer(constraints, max_modes=2).detect_modes()
    assert len(modes) == 1
    # The unsplit mode keeps the original (disjunctive) constraints intact.
    assert len(modes[0].constraints) == len(
        [c for c in constraints if isinstance(c, Constraint)]
    )


def test_nested_explosion_guard_stops_before_intermediate_product():
    """The cap also applies inside one nested conjunction, before 3**20 terms form."""
    _g, constraints = parse_spec("triple_disjunction")
    nested = ConjunctionConstraint([constraints[0]] * 20)
    modes = ConstraintAnalyzer([nested], max_modes=4).detect_modes()
    assert len(modes) == 1
    assert modes[0].constraints == (nested,)


def test_invalid_max_modes_raises():
    """Negative: max_modes < 1 is rejected."""
    with pytest.raises(ValueError):
        ConstraintAnalyzer([], max_modes=0)


def test_modes_are_hashable_and_frozen():
    """Mode is a frozen dataclass usable in sets/dicts (signature-based identity)."""
    modes = _modes("disjunction")
    assert isinstance(modes[0], Mode)
    # frozen -> hashable
    assert len({m.signature for m in modes}) == 2
