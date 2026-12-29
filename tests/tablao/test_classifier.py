"""
Tests for FieldClassifier.

Verifies each constraint shape maps a field to the right FieldKind (positive) and that
ambiguous / coupled / cyclic / over-constrained fields fall back to RESIDUAL (negative),
keeping the classifier sound-not-complete.
"""

from fandango.evolution.algorithm.tablao.classifier import (
    FieldClassifier,
    FieldKind,
)
from fandango.language.parse.parse import parse

from .fixtures import parse_spec

_BASE = (
    "<start> ::= <a> <b> <data> <len>\n"
    "<a> ::= <d>+\n"
    "<b> ::= <d>+\n"
    "<len> ::= <d>+\n"
    "<data> ::= <c>*\n"
    '<c> ::= "x" | "y"\n'
    '<d> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"\n'
)


def _classify(where_clauses: str) -> dict:
    _g, constraints = parse(_BASE + where_clauses, use_stdlib=False, use_cache=False)
    return FieldClassifier(constraints).classify()


# --- positive: each kind ---------------------------------------------------------


def test_length_derive_is_derived_and_free_source():
    """`int(<len>) == len(<data>)`: <len> DERIVED from <data>, <data> FREE (source)."""
    classes = _classify("where int(<len>) == len(str(<data>))\n")
    assert classes["<len>"].kind is FieldKind.DERIVED
    assert classes["<len>"].sources == {"<data>"}
    assert classes["<data>"].kind is FieldKind.FREE


def test_range_is_domain():
    """`int(<a>) > 5` makes <a> a DOMAIN field."""
    classes = _classify("where int(<a>) > 5\n")
    assert classes["<a>"].kind is FieldKind.DOMAIN


def test_membership_single_field_is_domain():
    """`int(<a>) in [...]` is a single-field DOMAIN constraint."""
    classes = _classify("where int(<a>) in [1, 2, 3]\n")
    assert classes["<a>"].kind is FieldKind.DOMAIN


def test_defuse_is_reference():
    """`str(<use>) == str(<decl>)` classifies both as REFERENCE, partners of each other."""
    _g, constraints = parse_spec("scalar_defuse")
    classes = FieldClassifier(constraints).classify()
    assert classes["<use>"].kind is FieldKind.REFERENCE
    assert classes["<decl>"].kind is FieldKind.REFERENCE
    assert classes["<use>"].partner == "<decl>"
    assert classes["<decl>"].partner == "<use>"


def test_constant_equality_is_derived():
    """`int(<a>) == 5` derives <a> (no sources)."""
    classes = _classify("where int(<a>) == 5\n")
    assert classes["<a>"].kind is FieldKind.DERIVED
    assert classes["<a>"].sources == frozenset()


def test_total_from_items_is_derived():
    """An aggregate where the total is the derivable side is just a DERIVED field."""
    # int(<a>) is invertible; the comprehension side is opaque -> <a> derived from <b>.
    classes = _classify("where int(<a>) == int(<b>) + int(<len>)\n")
    assert classes["<a>"].kind is FieldKind.DERIVED
    assert classes["<a>"].sources == {"<b>", "<len>"}


# --- negative / residual fallbacks ----------------------------------------------


def test_overconstrained_field_is_residual():
    """A field that is both derived and range-constrained is RESIDUAL (sound)."""
    classes = _classify("where int(<a>) == int(<b>) + 1\nwhere int(<a>) > 100\n")
    assert classes["<a>"].kind is FieldKind.RESIDUAL


def test_cycle_is_residual():
    """Mutually-deriving fields are RESIDUAL."""
    classes = _classify(
        "where int(<a>) == int(<b>) + 1\nwhere int(<b>) == int(<a>) + 1\n"
    )
    assert classes["<a>"].kind is FieldKind.RESIDUAL
    assert classes["<b>"].kind is FieldKind.RESIDUAL


def test_invertible_mirror_link_is_reference():
    """`int(<a>) == int(<b>)` is an equality link -> REFERENCE (anchor + copy)."""
    classes = _classify("where int(<a>) == int(<b>)\n")
    assert classes["<a>"].kind is FieldKind.REFERENCE
    assert classes["<b>"].kind is FieldKind.REFERENCE
    assert classes["<a>"].partner == "<b>"


def test_opaque_multifield_is_residual():
    """An opaque multi-field predicate couples its fields into RESIDUAL."""
    classes = _classify("where int(<a>) + int(<b>) > 10\n")
    assert classes["<a>"].kind is FieldKind.RESIDUAL
    assert classes["<b>"].kind is FieldKind.RESIDUAL


def test_no_constraints_classifies_nothing():
    """Negative: with no constraints there are no referenced fields to classify."""
    classes = FieldClassifier([]).classify()
    assert classes == {}


def test_every_fixture_classifies_without_error():
    """Generic: every fixture's fields classify to a valid kind (no crash, total)."""
    from .fixtures import SPECS

    for name in SPECS:
        _g, constraints = parse_spec(name)
        classes = FieldClassifier(constraints).classify()
        for fc in classes.values():
            assert isinstance(fc.kind, FieldKind)
