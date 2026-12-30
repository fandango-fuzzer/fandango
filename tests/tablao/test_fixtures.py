"""
Self-test for the shared fixtures.

If the fixtures stop parsing or change shape, every downstream Tablao test would fail
confusingly. This module catches that at the source: every spec must parse, produce a
grammar, and yield the expected top-level constraint types.
"""

import pytest

from .fixtures import (
    EXPECTED_TOP_TYPES,
    SPECS,
    all_named_specs,
    parse_spec,
)


def test_specs_and_expectations_cover_same_names():
    """Every spec has a recorded expectation, and vice versa (no drift)."""
    assert set(SPECS) == set(EXPECTED_TOP_TYPES)


@pytest.mark.parametrize("name", sorted(SPECS))
def test_spec_parses_with_grammar(name):
    """Positive: each spec parses and yields a non-None grammar with a <start> rule."""
    grammar, _constraints = parse_spec(name)
    assert grammar is not None
    rule_names = {nt.name() for nt in grammar.rules}
    assert "<start>" in rule_names


@pytest.mark.parametrize("name", sorted(SPECS))
def test_spec_constraint_shapes(name):
    """Positive: top-level constraint classes match the recorded expectation."""
    _grammar, constraints = parse_spec(name)
    actual = tuple(type(c).__name__ for c in constraints)
    assert actual == EXPECTED_TOP_TYPES[name]


def test_no_constraint_has_no_constraints():
    """Positive: the no-constraint fixture truly carries zero constraints."""
    _grammar, constraints = parse_spec("no_constraint")
    assert constraints == []


def test_disjunction_is_single_top_level_constraint():
    """Positive: a top-level `or` parses to one DisjunctionConstraint (not two)."""
    _grammar, constraints = parse_spec("disjunction")
    assert len(constraints) == 1
    assert type(constraints[0]).__name__ == "DisjunctionConstraint"


def test_all_named_specs_iterates_everything():
    """Positive: the convenience iterator yields one entry per spec."""
    names = [name for name, _g, _cs in all_named_specs()]
    assert sorted(names) == sorted(SPECS)


def test_parse_spec_unknown_name_raises():
    """Negative: an unknown fixture name raises KeyError, not a silent miss."""
    with pytest.raises(KeyError):
        parse_spec("does_not_exist")
