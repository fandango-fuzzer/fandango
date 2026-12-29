"""
The classes of a choice do not depend on how the specification writes it.

A choice written as grammar alternatives, as a membership constraint over a wider rule, or as
an `or` of equalities infers the same classes (`lift.py`); a constant dictionary indexed by a
field restricts the field to the dictionary's keys; a specification that already writes its
choices in the grammar is left unchanged; and reordering the alternatives of a choice whose
classes the budget selects pairwise selects the same classes.
"""

from __future__ import annotations

import random
from typing import Any

from fandango.evolution.algorithm.tablao.inference import infer_partition
from fandango.evolution.algorithm.tablao.lift import lift
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.symbols.non_terminal import NonTerminal

from .fixtures import parse

_TAIL = '<size> ::= "s" | "m"\n<letter> ::= "a" | "b" | "c" | "d" | "e" | "f"\n'
GRAMMAR = '<start> ::= <kind> ":" <size>\n<kind> ::= "a" | "b" | "c"\n' + _TAIL
WIDE = '<start> ::= <kind> ":" <size>\n<kind> ::= <letter>\n' + _TAIL
MEMBERSHIP = WIDE + 'where str(<kind>) in ["a", "b", "c"]\n'
DISJUNCTION = (
    WIDE + 'where str(<kind>) == "a" or str(<kind>) == "b" or str(<kind>) == "c"\n'
)


def _spec(text: str):
    return parse(text, use_stdlib=False, use_cache=False)


def _classes(text: str, **options):
    grammar, constraints = _spec(text)
    random.seed(0)
    return infer_partition(grammar, constraints, **options)


def _values(classes) -> list[dict[str, str]]:
    """Each class's choices as the text of the alternative it takes (`rest` for a rest
    class)."""
    rows = []
    for class_ in classes:
        row = {}
        for name, _index in class_.choices:
            rule = class_.grammar.rules[NonTerminal(name)]
            row[name] = (
                "rest" if isinstance(rule, Alternative) else rule.format_as_spec()
            )
        rows.append(row)
    return rows


def test_a_choice_infers_the_same_classes_in_grammar_membership_and_or_form():
    expected, _report = _classes(GRAMMAR)
    for text in (MEMBERSHIP, DISJUNCTION):
        classes, report = _classes(text)
        assert report.lifted_symbols == ["<kind>"] and report.constraint_modes == 1
        assert [c.choices for c in classes] == [c.choices for c in expected]
        assert _values(classes) == _values(expected)


def test_without_lifting_the_constraint_form_infers_other_classes():
    expected, _report = _classes(GRAMMAR)
    classes, report = _classes(MEMBERSHIP, use_lift=False)
    assert report.lifted_symbols == [] and report.constraint_modes == 3
    assert [c.choices for c in classes] != [c.choices for c in expected]


def test_a_dictionary_indexed_by_a_field_restricts_it_to_the_keys():
    text = (
        WIDE + 'where str(<size>) == SIZES[str(<kind>)]\nSIZES = {"a": "s", "b": "m"}\n'
    )
    grammar, constraints = _spec(text)
    lifted, kept, fields = lift(grammar, constraints)
    assert fields == ["<kind>"] and len(kept) == len(constraints)
    rule: Any = lifted.rules[NonTerminal("<kind>")]
    assert [a.format_as_spec() for a in rule.alternatives] == ["'a'", "'b'"]


def test_a_choice_already_in_the_grammar_is_left_unchanged():
    grammar, constraints = _spec(
        GRAMMAR + 'where str(<kind>) in ["a", "b", "c", "x"]\n'
    )
    lifted, kept, fields = lift(grammar, constraints)
    assert lifted is grammar and fields == [] and kept == []


def test_a_constraint_over_two_fields_is_not_lifted():
    grammar, constraints = _spec(
        WIDE + 'where str(<kind>) in ["a", "b"] or str(<size>) == "s"\n'
    )
    lifted, kept, fields = lift(grammar, constraints)
    assert lifted is grammar and fields == [] and kept == constraints


# Three categories of three values each: with 18 classes, pairwise selection decides which
# values of <c> get a class of their own in each structure.
THREE = (
    "<start> ::= <a> <b> <c>\n<a> ::= {a}\n<b> ::= b'1' | b'2' | b'3'\n<c> ::= {c}\n"
)


def _combinations(classes) -> set:
    return {tuple(sorted(row.items())) for row in _values(classes)}


def test_reordering_a_budget_bound_choice_selects_the_same_classes():
    written = THREE.format(a="b'a' | b'b' | b'c'", c="b'x' | b'y' | b'z'")
    reordered = THREE.format(a="b'c' | b'a' | b'b'", c="b'z' | b'x' | b'y'")
    first, report = _classes(written, max_classes=18, pairwise=True)
    second, _report = _classes(reordered, max_classes=18, pairwise=True)
    assert report.pairwise_symbols == ["<c>"]
    assert _combinations(first) == _combinations(second)


def test_a_choice_between_helpers_of_one_literal_each_is_an_enumeration():
    outlined = GRAMMAR.replace(
        '<kind> ::= "a" | "b" | "c"\n',
        '<kind> ::= <ka> | <kb> | <kc>\n<ka> ::= "a"\n<kb> ::= "b"\n<kc> ::= "c"\n',
    )
    expected, _report = _classes(GRAMMAR)
    classes, report = _classes(outlined)
    assert report.lifted_symbols == ["<kind>"]
    assert [c.choices for c in classes] == [c.choices for c in expected]
    assert _values(classes) == _values(expected)


def test_two_lifted_regular_expressions_leave_a_grammar_that_parses():
    # Each lifted rule needs an id of its own, as the parser names its rules after them.
    grammar, constraints = parse(
        '<start> ::= <a> "-" <b>\n<a> ::= r"[a-z]+"\n<b> ::= r"[0-9]+"\n'
        'where str(<a>) in ["foo", "bar"]\nwhere str(<b>) in ["10", "20"]\n',
        use_stdlib=False,
        use_cache=False,
    )
    lifted, _constraints, names = lift(grammar, constraints)
    assert names == ["<a>", "<b>"]
    assert lifted.parse("foo-10") is not None
    assert lifted.parse("bar-20") is not None
    assert lifted.parse("baz-10") is None
