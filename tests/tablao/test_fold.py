"""
Partial evaluation of constraints inside inferred classes.

Fixed fields (singleton choices specialized away) fold into constants, a conditional whose test
folds keeps only its live branch as a constructive comparison, values a mode pins propagate into
the mode's other constraints, and nothing that reads more than a pinned serialization folds.
"""

from __future__ import annotations

import random

import pytest

from fandango.constraints.comparison import ComparisonConstraint
from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer, Mode
from fandango.evolution.algorithm.tablao.classifier import FieldKind
from fandango.evolution.algorithm.tablao.fold import fixed_fields, fold_mode
from fandango.evolution.algorithm.tablao.inference import (
    _satisfies,
    infer_partition,
    specialize,
)
from fandango.evolution.algorithm.tablao.planner import Planner
from fandango.evolution.algorithm.tablao.producer import Producer
from fandango.language.grammar.grammar import Grammar
from fandango.language.symbols.non_terminal import NonTerminal

from .fixtures import parse

_START = NonTerminal("<start>")


def _spec(text: str):
    return parse(text, use_stdlib=False, use_cache=False)


def _class(text: str, *choices: tuple[str, int]):
    grammar, constraints = _spec(text)
    for symbol, index in choices:
        grammar = specialize(grammar, NonTerminal(symbol), index)
    (mode,) = ConstraintAnalyzer(constraints).detect_modes()
    return grammar, mode


def _folded(mode: Mode, grammar: Grammar, cases: bool = False) -> Mode:
    """`fold_mode` for a mode that the grammar does not make false."""
    folded = fold_mode(mode, grammar, _START, cases=cases)
    assert folded is not None
    return folded


# A 2x2 raster of grey ('G') or colour ('C') samples of one or two bytes each.
_RASTER = (
    "<start> ::= <magic> <maxval> <pixels>\n"
    "<magic> ::= 'G' | 'C'\n<maxval> ::= '255' | '65535'\n<pixels> ::= <c>{4,24}\n"
    "<c> ::= 'x' | 'y'\n"
    "where len(str(<pixels>)) == 4 * (1 if str(<magic>) == 'G' else 3)"
    " * (1 if str(<maxval>) == '255' else 2)\n"
)


def test_fixed_fields_are_singleton_choices_with_one_value():
    grammar, _mode = _class(_RASTER, ("<magic>", 1))
    assert {s.name() for s in fixed_fields(grammar, _START)} == {"<magic>"}


def test_coupled_length_folds_to_a_cardinality_constraint():
    grammar, mode = _class(_RASTER, ("<magic>", 1), ("<maxval>", 1))
    folded = _folded(mode, grammar)
    (constraint,) = folded.constraints
    assert isinstance(constraint, ComparisonConstraint)
    assert constraint.format_as_spec() == "len(str(<pixels>)) == 24"
    (plan,) = Planner(grammar).create_plans([folded])
    assert plan.field_classes["<pixels>"].kind is FieldKind.CARDINALITY


def test_unfolded_coupling_is_a_length_bound_over_its_fields():
    """Without folding, the coupling stays a bound over `<magic>` and `<maxval>`, which are
    filled before `<pixels>`."""
    grammar, _constraints = _spec(_RASTER)
    _grammar, mode = _class(_RASTER)
    assert _folded(mode, grammar) is mode
    (plan,) = Planner(grammar).create_plans([mode])
    pixels = plan.field_classes["<pixels>"]
    assert pixels.kind is FieldKind.CARDINALITY
    assert pixels.sources == {"<magic>", "<maxval>"}


_TAR = (
    "<start> ::= <flag> <data>\n<flag> ::= '0' | '5'\n<data> ::= <c>{0,8}\n<c> ::= 'x'\n"
    "where (len(str(<data>)) >= 1) if (str(<flag>) == '0') else (len(str(<data>)) == 0)\n"
)


def test_conditional_keeps_its_live_branch_as_a_comparison():
    for index, expected in ((0, "len(str(<data>)) >= 1"), (1, "len(str(<data>)) == 0")):
        grammar, mode = _class(_TAR, ("<flag>", index))
        (constraint,) = _folded(mode, grammar).constraints
        assert isinstance(constraint, ComparisonConstraint)
        assert constraint.format_as_spec() == expected


def test_constant_false_makes_the_mode_infeasible_in_the_class():
    grammar, mode = _class(
        "<start> ::= <k> <v>\n<k> ::= 'a' | 'b'\n<v> ::= 'x' | 'y'\nwhere str(<k>) == 'a'\n",
        ("<k>", 1),
    )
    assert fold_mode(mode, grammar, _START) is None


_PINNED = (
    "<start> ::= <kind> <pixel>\n<kind> ::= 'g' | 'i'\n<pixel> ::= '0' | <c>{1,4}\n"
    "<c> ::= '0' | '1'\n"
    "where len(str(<pixel>)) == (1 if str(<kind>) == 'i' else 2)\n"
    "where (str(<pixel>) == '0') if (str(<kind>) == 'i') else True\n"
)


def test_pinned_value_drops_the_implied_length():
    grammar, mode = _class(_PINNED, ("<kind>", 1))
    folded = _folded(mode, grammar)
    assert [c.format_as_spec() for c in folded.constraints] == ["str(<pixel>) == '0'"]
    (plan,) = Planner(grammar).create_plans([folded])
    assert plan.field_classes["<pixel>"].kind is FieldKind.DERIVED


def test_pinned_field_is_not_compared_directly():
    # `<pixel> == '0'` compares a tree, not the pinned string: it must stay unfolded.
    grammar, mode = _class(
        "<start> ::= <kind> <pixel>\n<kind> ::= 'a' | 'b'\n<pixel> ::= <c>{1,2}\n<c> ::= '0'\n"
        "where str(<pixel>) == '0'\nwhere <pixel> == '00'\n",
        ("<kind>", 0),
    )
    folded = _folded(mode, grammar)
    assert len(folded.constraints) == 2


def test_inferred_classes_are_valid_after_folding():
    grammar, constraints = _spec(_PINNED)
    random.seed(4)
    classes, report = infer_partition(grammar, constraints)
    assert report.split_symbols == ["<kind>"] and len(classes) == 2
    from fandango.evolution.algorithm.tablao.producer import Producer

    hard = [c for c in constraints if isinstance(c, Constraint)]
    for class_ in classes:
        producer = Producer(class_.grammar, class_.plan)
        for _ in range(10):
            tree = producer.produce_one()
            assert all(c.check(tree) for c in hard)


def test_conditional_operand_of_a_comparison_keeps_if_and_else():
    # Regression: `x == a if c else b` lost its keywords in the constraint converter.
    _grammar, constraints = _spec(
        "<start> ::= <k> <v>\n<k> ::= 'a' | 'b'\n<v> ::= 'x' | 'y'\n"
        "where str(<v>) == 'x' if str(<k>) == 'a' else 'y'\n"
    )
    (constraint,) = constraints
    assert (
        " if " in constraint.format_as_spec()
        and " else " in constraint.format_as_spec()
    )
    grammar, _ = _spec("<start> ::= <k> <v>\n<k> ::= 'a' | 'b'\n<v> ::= 'x' | 'y'\n")
    assert constraint.check(grammar.parse("ax")) and constraint.check(
        grammar.parse("by")
    )
    assert not constraint.check(grammar.parse("ay"))


def test_fixed_byte_length_folds_and_decides_the_class():
    # A 6-byte regex table: its length is fixed even though its value is not.
    text = (
        "<start> ::= <flags> <table>\n<flags> ::= b'S' | b'L'\n"
        "<table> ::= <small> | <large>\n<small> ::= rb'[\\x00-\\xff]{2}'\n"
        "<large> ::= rb'[\\x00-\\xff]{6}'\n"
        "where (len(bytes(<table>)) == 6) == (bytes(<flags>) == b'L')\n"
    )
    grammar, mode = _class(text, ("<table>", 1), ("<flags>", 0))
    assert (
        fold_mode(mode, grammar, _START) is None
    )  # large table with small flags: proven
    grammar, mode = _class(text, ("<table>", 1), ("<flags>", 1))
    assert _folded(mode, grammar).constraints == ()
    grammar, constraints = _spec(text)
    random.seed(5)
    classes, report = infer_partition(grammar, constraints)
    assert len(classes) == 2 and report.split_symbols == ["<table>", "<flags>"]


def test_equal_bytes_of_different_known_lengths_cannot_hold():
    text = (
        "<start> ::= <flag> <desc> <crc>\n<flag> ::= b'0' | b'8'\n"
        "<desc> ::= b'' | b'SG' <u2>\n<u2> ::= rb'[\\x00-\\xff]{2}'\n<crc> ::= rb'[\\x00-\\xff]{2}'\n"
        "where bytes(<desc>) == ((b'SG' + bytes(<crc>)) if bytes(<flag>) == b'8' else b'')\n"
    )
    grammar, mode = _class(
        text, ("<desc>", 0), ("<flag>", 1)
    )  # no descriptor, flag set
    assert fold_mode(mode, grammar, _START) is None
    grammar, mode = _class(text, ("<desc>", 1), ("<flag>", 1))
    assert fold_mode(mode, grammar, _START) is not None


_LENGTHS = (
    "<start> ::= <kind> <a> <b> <d>\n<kind> ::= b'x' | b'y'\n"
    "<a> ::= <c>{1,4}\n<b> ::= <c>{1,4}\n<d> ::= <c>{1,4}\n<c> ::= b'0' | b'1'\n"
    "where len(bytes(<a>)) == (1 if bytes(<kind>) == b'x' else 3)\n"
    "where len(bytes(<b>)) == len(bytes(<a>))\n"
    "where len(bytes(<d>)) == len(bytes(<b>))\n"
)


def test_pinned_lengths_propagate_along_a_chain_of_equal_lengths():
    grammar, mode = _class(_LENGTHS, ("<kind>", 1))
    folded = _folded(mode, grammar)
    assert sorted(c.format_as_spec() for c in folded.constraints) == [
        "len(bytes(<a>)) == 3",
        "len(bytes(<b>)) == 3",
        "len(bytes(<d>)) == 3",
    ]
    (plan,) = Planner(grammar).create_plans([folded])
    assert plan.field_classes["<d>"].kind is FieldKind.CARDINALITY


def test_contradicting_pinned_lengths_make_the_mode_infeasible():
    grammar, mode = _class(_LENGTHS + "where len(bytes(<d>)) == 2\n", ("<kind>", 1))
    assert fold_mode(mode, grammar, _START) is None


_OPTIONAL = (
    "<start> ::= <flag> <opt>\n"
    "<flag> ::= b'n' | b'y'\n"
    "<opt> ::= <inner>?\n"
    "<inner> ::= b'q' <c>{1,3}\n"
    "<c> ::= b'x' | b'z'\n"
    "where (len(bytes(<opt>)) == 0) if bytes(<flag>) == b'n' else (len(bytes(<opt>)) > 0)\n"
    "where bytes(<inner>)[1:2] == bytes(<flag>)\n"
)


def test_a_pin_revealed_by_another_pin_propagates_too():
    """The membership mode pins `<kind>`, which turns a conditional into the pin `str(<pixel>)
    == '0'`; that pin then decides the pixel's length constraint, so `<pixel>` is DERIVED
    instead of over-constrained and residual."""
    spec = (
        "<start> ::= <kind> <pixel>\n<kind> ::= <c>\n<c> ::= 'a' | 'b' | 'c'\n"
        "<pixel> ::= '0' | <c>{1,3}\n"
        "where str(<kind>) in ['a', 'b']\n"
        "where len(str(<pixel>)) == (1 if str(<kind>) == 'a' else 2)\n"
        "where (str(<pixel>) == '0') if str(<kind>) == 'a' else True\n"
    )
    grammar, constraints = _spec(spec)
    modes = ConstraintAnalyzer(constraints, normalize=True).detect_modes()
    folded = [_folded(mode, grammar) for mode in modes]
    indexed = [
        mode
        for mode in folded
        if any(c.format_as_spec() == "str(<pixel>) == '0'" for c in mode.constraints)
    ]
    assert len(indexed) == 1
    assert not any("len(" in c.format_as_spec() for c in indexed[0].constraints)
    (plan,) = Planner(grammar).create_plans(indexed)
    assert plan.field_classes["<pixel>"].kind is FieldKind.DERIVED


def test_a_constraint_on_a_field_the_mode_leaves_out_is_dropped():
    """With `<opt>` empty, `<inner>` never occurs, so a constraint reading it holds vacuously
    (Fandango counts a constraint without matches as satisfied) and is dropped."""
    grammar, mode = _class(_OPTIONAL, ("<flag>", 0))
    folded = _folded(mode, grammar)
    assert [c.format_as_spec() for c in folded.constraints] == [
        "len(bytes(<opt>)) == 0"
    ]
    grammar, mode = _class(_OPTIONAL, ("<flag>", 1))
    assert len(_folded(mode, grammar).constraints) == 2


# A BMP-like specification: a run-length part that only uncompressed inputs leave out, and a
# compression field fixed to 'u' (uncompressed) in this subset.
_VACUOUS = (
    "<start> ::= <kind> (<rle> | <plain>)\n<kind> ::= 'u'\n<rle> ::= 'r' <c>*\n"
    "<plain> ::= 'p' <c>*\n<c> ::= 'x' | 'y'\n"
    "where (len(str(<rle>)) == 3 and str(<kind>) == 'r')\n"
)


def test_a_conjunction_is_split_as_fandango_judges_it():
    # Fandango 1.3.2 judges each side of an `and` on its own, whether or not the fields of the
    # other side occur, so its sides are constraints of their own everywhere.
    _grammar, constraints = _spec(_VACUOUS)
    (split,) = ConstraintAnalyzer(constraints, normalize=True).detect_modes()
    assert len(split.constraints) == 2
    (whole,) = ConstraintAnalyzer(
        constraints, normalize=True, present=frozenset({_START, NonTerminal("<kind>")})
    ).detect_modes()
    assert len(whole.constraints) == 2


def test_a_side_of_a_conjunction_that_never_holds_leaves_no_class():
    # `<kind>` is never 'r', and Fandango rejects an input without an <rle> for it as well.
    grammar, constraints = _spec(_VACUOUS)
    assert not any(
        c.check(grammar.parse(text)) for c in constraints for text in ("upx", "urxx")
    )
    with pytest.raises(ValueError, match="cannot be satisfied"):
        infer_partition(grammar, constraints)


# An entry is a file or a directory, told apart only by a helper over its attributes, and a
# directory holds no data (`is_directory(bytes(<attributes>))`).
_CASES = (
    "<start> ::= <attributes> <data>\n<attributes> ::= <file> | <directory>\n"
    "<file> ::= b'\\x00' | b'\\x20'\n<directory> ::= b'\\x10' | b'\\x30'\n"
    "<data> ::= b'' | <payload>\n<payload> ::= rb'[\\x00-\\xff]+'\n"
    "where len(bytes(<data>)) <= (0 if is_directory(bytes(<attributes>)) else 8)\n"
    "def is_directory(attributes):\n    return attributes[0] & 0x10 != 0\n"
)


def _texts(mode) -> list[str]:
    # Without parentheses: a rebuilt comparison prints its right side without them.
    return [
        constraint.format_as_spec().replace("(", "").replace(")", "")
        for constraint in mode.constraints
    ]


def test_a_helper_over_a_few_literal_values_folds_case_by_case():
    grammar, mode = _class(_CASES, ("<attributes>", 1))
    assert _texts(fold_mode(mode, grammar, _START)) == _texts(
        mode
    )  # the helper is opaque
    folded = _folded(mode, grammar, cases=True)
    (constraint,) = folded.constraints
    assert constraint.format_as_spec() == "len(bytes(<data>)) <= 0"
    # Every value of a file's attributes says 'no directory': the bound is 8.
    grammar, mode = _class(_CASES, ("<attributes>", 0))
    (constraint,) = _folded(mode, grammar, cases=True).constraints
    assert constraint.format_as_spec() == "len(bytes(<data>)) <= 8"


def test_a_length_bound_no_derivation_meets_rules_the_mode_out():
    # A directory with data: the payload has at least one byte, the bound is 0.
    grammar, mode = _class(_CASES, ("<attributes>", 1), ("<data>", 1))
    assert fold_mode(mode, grammar, _START) is not None
    assert fold_mode(mode, grammar, _START, cases=True) is None
    grammar, mode = _class(_CASES, ("<attributes>", 1), ("<data>", 0))
    assert fold_mode(mode, grammar, _START, cases=True) is not None


def test_values_that_disagree_leave_the_helper_unfolded():
    text = _CASES.replace(
        "<file> ::= b'\\x00' | b'\\x20'", "<file> ::= b'\\x00' | b'\\x10'"
    )
    grammar, mode = _class(text, ("<attributes>", 0))
    assert _texts(fold_mode(mode, grammar, _START, cases=True)) == _texts(mode)


def test_inference_drops_the_structures_the_cases_rule_out():
    grammar, constraints = _spec(_CASES)
    random.seed(0)
    classes, report = infer_partition(grammar, constraints, cases=True)
    pairs = {
        (dict(c.choices)["<attributes>"], dict(c.choices)["<data>"]) for c in classes
    }
    assert pairs == {(0, 0), (0, 1), (1, 0)}  # no directory with data
    assert not any("no valid trial" in label for label in report.infeasible)


# A mask that only bit fields allow, from a named set (BMP's 5-6-5 and 5-5-5 masks).
_MEMBERS = (
    "<start> ::= <compression> <mask>\n<compression> ::= b'R' | b'F'\n"
    "<mask> ::= rb'[\\x00-\\xff]'\n"
    "where (bytes(<mask>) in [MASK_565, MASK_555]) if bytes(<compression>) == b'F'"
    " else (bytes(<mask>) == bytes(1))\n"
    "MASK_565 = b'\\x65'\nMASK_555 = b'\\x55'\n"
)


def test_a_membership_that_folding_leaves_plain_splits_into_one_class_per_value():
    grammar, constraints = _spec(_MEMBERS)
    random.seed(0)
    classes, report = infer_partition(grammar, constraints)
    assert len(classes) == 2 and report.member_modes == 0
    random.seed(0)
    classes, report = infer_partition(grammar, constraints, members=True)
    assert len(classes) == 3 and report.member_modes == 1
    masks = {}
    for class_ in classes:
        producer = Producer(class_.grammar, class_.plan)
        trees = [producer.produce_one() for _ in range(8)]
        masks[class_.label] = {
            t.to_bytes()[1:] for t in trees if _satisfies(class_.mode, t)
        }
    assert sorted(map(sorted, masks.values())) == [[b"\x00"], [b"\x55"], [b"\x65"]]
    # Each class's inputs satisfy no earlier class's mode of its structure (first match).
    assert all(
        class_.excluded
        for class_ in classes
        if "<compression>#1" in class_.label
        and class_.mode_index
        > min(c.mode_index for c in classes if "<compression>#1" in c.label)
    )
