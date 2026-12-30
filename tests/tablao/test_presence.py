"""
Presence categories: the deepest level of nesting an input reaches, and the optional parts of
a repeated choice's first occurrence.

A specification that bounds its nesting unrolls a recursion into kin choices, one per level.
Inference finds the levels' containers, and each class is the grammar without the deeper
levels' containers whose producer grafts its own level into a skeleton that lacks it. An
optional part (`X?`) of a first occurrence is absent or present in it. Parallel slots of one
structure (alike choices) hold levels of structure too, and the richest one some slot takes is
a category in the same way, and so is whether some value takes a marked form that every level
offers (a long atom, a line break inside a list) or none does.
"""

from __future__ import annotations

import random
from typing import Any

import pytest

from fandango.evolution.algorithm.tablao.inference import (
    Presence,
    absent,
    form_chains,
    infer_partition,
    presence_chains,
    slot_chains,
)
from fandango.evolution.algorithm.tablao.producer import Producer
from fandango.evolution.algorithm.tablao.sampler import (
    PartitionSampler,
    natural_weights,
)
from fandango.language.symbols.non_terminal import NonTerminal

from .fixtures import parse

_NESTED = """
<start>  ::= <value1>
<value1> ::= <list1> | <atom>
<list1>  ::= "[" "]" | "[" <value2> ("," <value2>){0,2} "]"
<value2> ::= <list2> | <atom>
<list2>  ::= "[" "]" | "[" <value3> ("," <value3>){0,2} "]"
<value3> ::= <list3> | <atom>
<list3>  ::= "[" "]" | "[" <value4> ("," <value4>){0,2} "]"
<value4> ::= <atom>
<atom>   ::= "a" | "b"
"""


def _spec(text: str):
    return parse(text, use_stdlib=False, use_cache=False)


def _depth(text: str) -> int:
    depth = deepest = 0
    for char in text:
        depth += char == "["
        deepest = max(deepest, depth)
        depth -= char == "]"
    return deepest


def test_unrolled_levels_form_one_chain_of_containers():
    grammar, _constraints = _spec(_NESTED)
    chains = presence_chains(grammar, NonTerminal("<start>"))
    assert [
        [sorted(s.name() for s in level) for level in chain] for chain in chains
    ] == [[["<list1>"], ["<list2>"], ["<list3>"]]]


def test_a_level_with_its_alternatives_in_another_order_is_still_a_level():
    """A rule's alternatives are a set: the outermost level written with its alternatives
    reversed (a reordering rewrite of a split choice) keeps the chain of three levels."""
    reordered = _NESTED.replace(
        "<value1> ::= <list1> | <atom>", "<value1> ::= <atom> | <list1>"
    ).replace(
        '<list1>  ::= "[" "]" | "[" <value2> ("," <value2>){0,2} "]"',
        '<list1>  ::= "[" <value2> ("," <value2>){0,2} "]" | "[" "]"',
    )
    assert reordered != _NESTED
    grammar, _constraints = _spec(reordered)
    chains = presence_chains(grammar, NonTerminal("<start>"))
    assert [
        [sorted(s.name() for s in level) for level in chain] for chain in chains
    ] == [[["<list1>"], ["<list2>"], ["<list3>"]]]


def test_absent_prunes_the_alternatives_that_need_a_symbol():
    grammar, _constraints = _spec(_NESTED)
    start = NonTerminal("<start>")
    pruned = absent(
        grammar, frozenset({NonTerminal("<list2>"), NonTerminal("<list3>")}), start
    )
    assert pruned is not None
    random.seed(1)
    depths = {_depth(str(pruned.fuzz(start, max_nodes=200))) for _ in range(40)}
    assert depths <= {0, 1} and 1 in depths
    assert absent(grammar, frozenset({NonTerminal("<value1>")}), start) is None


def test_presence_graft_reaches_the_level():
    grammar, _constraints = _spec(_NESTED)
    start = NonTerminal("<start>")
    level, deeper = (
        frozenset({NonTerminal("<list2>")}),
        frozenset({NonTerminal("<list3>")}),
    )
    pruned = absent(grammar, deeper, start)
    assert pruned is not None
    presence = Presence(pruned, start, level, deeper)
    random.seed(2)
    for _ in range(20):
        tree = presence.graft(pruned.fuzz(start, max_nodes=50), pruned)
        assert presence.holds(tree) and _depth(str(tree)) == 2


def test_each_depth_is_a_class():
    grammar, constraints = _spec(_NESTED)
    random.seed(3)
    classes, report = infer_partition(grammar, constraints)
    assert report.presence_symbols == ["<list1>|<list2>|<list3>"]
    depths = set()
    for input_class in classes:
        if any(name.startswith("<presence") for name, _index in input_class.choices):
            index = dict(input_class.choices)["<presence0>"]
            tree = input_class.grammar.fuzz(NonTerminal("<start>"), max_nodes=200)
            requirement: Any = input_class.requirement
            for presence in requirement.presences:
                tree = presence.graft(tree, input_class.grammar)
                assert presence.holds(tree)
            assert _depth(str(tree)) == index
            depths.add(index)
    assert depths == {0, 1, 2, 3}
    _classes, report = infer_partition(grammar, constraints, use_presence=False)
    assert not report.presence_symbols


_MEMBERS = """
<start>  ::= <member>{1,3}
<member> ::= <file> | <long>? <dir>
<file>   ::= "F" <prefix> <name>
<dir>    ::= "D" <name>
<prefix> ::= <name>?
<long>   ::= "L" <name>
<name>   ::= "a" | "b"
"""


def test_optional_parts_of_the_first_occurrence_are_classes():
    grammar, constraints = _spec(_MEMBERS)
    random.seed(4)
    # First-occurrence classes: a homogeneous split would fix every member.
    sampler = PartitionSampler(grammar, constraints, use_homogeneous=False)
    assert sorted(sampler.labels) == [
        "<member>#0,<prefix>#0",
        "<member>#0,<prefix>#1",
        "<member>#1,<long>#0",
        "<member>#1,<long>#1",
    ]
    first: dict[str, set[str]] = {}
    for tree in sampler.generate(40):
        assert sampler.last_class is not None
        label = sampler.labels[sampler.last_class]
        first.setdefault(label, set()).add(str(tree)[:2])
    assert first["<member>#0,<prefix>#0"] <= {"Fa", "Fb"}
    assert all(text[1] in "ab" for text in first["<member>#0,<prefix>#1"])
    assert first["<member>#1,<long>#0"] <= {"Da", "Db"}
    assert first["<member>#1,<long>#1"] <= {"La", "Lb"}
    off = PartitionSampler(
        grammar, constraints, use_optional=False, use_homogeneous=False
    )
    assert sorted(off.labels) == ["<member>#0", "<member>#1"]


_ENTRIES = """
<start> ::= <entry>{1,3}
<entry> ::= <dev> | <other>
<dev>   ::= "D" <kind>
<kind>  ::= "c" | "b"
<other> ::= "O"
"""


def test_an_enumeration_once_in_the_first_occurrence_is_a_category():
    grammar, constraints = _spec(_ENTRIES)
    random.seed(5)
    # First-occurrence classes: a homogeneous split would fix every entry.
    sampler = PartitionSampler(grammar, constraints, use_homogeneous=False)
    assert sorted(sampler.labels) == [
        "<entry>#0,<kind>#0",
        "<entry>#0,<kind>#1",
        "<entry>#1",
    ]
    first: dict[str, set[str]] = {}
    for tree in sampler.generate(30):
        assert sampler.last_class is not None
        first.setdefault(sampler.labels[sampler.last_class], set()).add(str(tree)[:2])
    assert first["<entry>#0,<kind>#0"] == {"Dc"}
    assert first["<entry>#0,<kind>#1"] == {"Db"}


def test_without_turns_a_part_is_drawn_with_its_share_only():
    """A part's share is already in its class's natural share (`InputClass.shared`): the
    weights do not divide it by the part's alternatives again."""
    grammar, constraints = _spec(_ENTRIES)
    random.seed(5)
    classes, _report = infer_partition(grammar, constraints)
    assert sorted(c.label for c in classes) == [
        "<entry>#0,<kind>#0",
        "<entry>#0,<kind>#1",
        "<entry>#1",
    ]
    assert [c.shared for c in classes if c.label.startswith("<entry>#0")] == [
        frozenset({"<kind>"})
    ] * 2
    total = sum(c.natural_share for c in classes)
    assert natural_weights(grammar, classes) == pytest.approx(
        [c.natural_share / total for c in classes]
    )


# Values of three kinds, two of them lists: the class without lists keeps two alternatives of
# `<value1>`, the classes with lists keep all three.
_LEVELS = """
<start>  ::= <value1> ("," <value1>){0,2}
<value1> ::= <list1> | <atom> | "n"
<list1>  ::= "[" "]" | "[" <value2> ("," <value2>){0,2} "]"
<value2> ::= <list2> | <atom> | "n"
<list2>  ::= "[" "]" | "[" <value3> ("," <value3>){0,2} "]"
<value3> ::= <atom> | "n"
<atom>   ::= "a" | "b"
"""


def test_a_repeated_choice_is_tested_against_the_alternatives_of_each_presence_class():
    grammar, constraints = _spec(_LEVELS)
    random.seed(3)
    classes, report = infer_partition(grammar, constraints)
    assert report.repeated_symbols == ["<value1>"]
    assert not report.infeasible
    # The first value is a list, an atom, the literal "n" (the rest holds no inputs).
    assert [c.label for c in classes if c.label.startswith("<presence0>#1")] == [
        "<presence0>#1,<value1>#0",
        "<presence0>#1,<value1>#1,<atom>#0",
        "<presence0>#1,<value1>#1,<atom>#1",
        "<presence0>#1,<value1>#2",
    ]
    for input_class in classes:
        producer = Producer(
            input_class.grammar, input_class.plan, requirement=input_class.requirement
        )
        # Without lists, `<value1>` keeps its atom and "n".
        choices = dict(input_class.choices)
        first = (("ab", "n") if choices["<presence0>"] == 0 else ("[", "ab", "n"))[
            choices["<value1>"]
        ]
        for _ in range(5):
            tree = producer.produce_one()
            if not getattr(tree, "unsolved", False):
                assert str(tree)[0] in first


def test_a_homogeneous_choice_has_its_shares_in_each_presence_class():
    """With lists, every value a list is rare, and the inputs that mix kinds are most."""
    grammar, constraints = _spec(_LEVELS)
    random.seed(3)
    classes, report = infer_partition(
        grammar, constraints, pairwise=True, homogeneous=True
    )
    assert "<value1>" in report.repeated_symbols
    assert not any("no valid trial" in label for label in report.infeasible)
    lists = sum(
        c.natural_share
        for c in classes
        if c.label.startswith("<presence0>#1,<value1>#0")
    )
    mixed = next(
        c.natural_share for c in classes if c.label == "<presence0>#1,<value1>#3"
    )
    assert mixed > 2 * lists  # estimates; 3 to 8 times over 16 seeds


_SLOTS = """
<start>  ::= <head> | <head> <slot_x> | <head> <slot_x> <slot_y>
<head>   ::= "h"
<slot_x> ::= <plain_x> | <list_x>
<slot_y> ::= <plain_y> | <list_y>
<plain_x> ::= "x" <atom>
<plain_y> ::= "y" <atom>
<list_x> ::= "X" <atom> <sub_x>{0,2}
<list_y> ::= "Y" <atom> <sub_y>{0,2}
<sub_x>  ::= "s" <atom>
<sub_y>  ::= "t" <atom>
<atom>   ::= "a" | "b"
"""


def _richest(text: str) -> int:
    for level, letters in ((2, "XY"), (1, "xy")):
        if any(letter in text for letter in letters):
            return level
    return 0


def test_parallel_slots_form_a_chain_of_their_alternatives():
    grammar, _constraints = _spec(_SLOTS)
    chains = slot_chains(grammar, NonTerminal("<start>"))
    assert [
        [sorted(s.name() for s in level) for level in chain] for chain in chains
    ] == [[["<plain_x>", "<plain_y>"], ["<list_x>", "<list_y>"]]]
    # The levels of an unrolled recursion are no parallel slots.
    nested, _constraints = _spec(_NESTED)
    assert slot_chains(nested, NonTerminal("<start>")) == []


def test_the_richest_slot_level_is_a_class():
    grammar, constraints = _spec(_SLOTS)
    random.seed(4)
    classes, report = infer_partition(grammar, constraints)
    assert "<slots0>" in report.split_symbols
    levels = set()
    for input_class in classes:
        # A structure without slots (`<start>`'s first alternative) is not split.
        index = dict(input_class.choices).get("<slots0>", 0)
        requirement: Any = input_class.requirement
        presences = requirement.presences if requirement else ()
        for _ in range(5):
            tree = input_class.grammar.fuzz(NonTerminal("<start>"), max_nodes=200)
            for presence in presences:
                tree = presence.graft(tree, input_class.grammar)
                assert presence.holds(tree)
            assert _richest(str(tree)) == index
        levels.add(index)
    assert levels == {0, 1, 2}
    _classes, report = infer_partition(grammar, constraints, use_slots=False)
    assert "<slots0>" not in report.split_symbols


_FORMS = """
<start>  ::= <value1>
<value1> ::= <atom> | <long> | <list1>
<list1>  ::= "[" <gap> <value2> "]"
<value2> ::= <atom> | <long> | <list2>
<list2>  ::= "[" <gap> <value3> "]"
<value3> ::= <atom> | <long>
<gap>    ::= <space> | <brk>
<space>  ::= " "
<brk>    ::= "|"+
<long>   ::= "L" <atom>
<atom>   ::= "a" | "b"
"""


def test_marked_forms_every_level_offers_form_one_category():
    grammar, _constraints = _spec(_FORMS)
    start = NonTerminal("<start>")
    chains = presence_chains(grammar, start)
    assert [
        sorted(s.name() for s in level)
        for level in form_chains(grammar, start, chains)[0]
    ] == [["<brk>", "<long>"]]
    # A recursion whose levels stop in one form offers no marked one.
    nested, _constraints = _spec(_NESTED)
    assert form_chains(nested, start, presence_chains(nested, start)) == []


def test_a_class_without_the_marked_forms_and_one_with_them():
    grammar, constraints = _spec(_FORMS)
    random.seed(5)
    classes, report = infer_partition(grammar, constraints)
    assert "<forms0>" in report.split_symbols
    seen = set()
    for input_class in classes:
        index = dict(input_class.choices)["<forms0>"]
        for _ in range(5):
            tree = input_class.grammar.fuzz(NonTerminal("<start>"), max_nodes=200)
            requirement: Any = input_class.requirement
            for presence in requirement.presences:
                tree = presence.graft(tree, input_class.grammar)
                assert presence.holds(tree)
            assert any(mark in str(tree) for mark in "L|") == bool(index)
        seen.add(index)
    assert seen == {0, 1}
    _classes, report = infer_partition(grammar, constraints, use_forms=False)
    assert "<forms0>" not in report.split_symbols
