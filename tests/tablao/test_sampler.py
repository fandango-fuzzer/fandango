"""
The partition sampler.

Every output is valid; every class is visited before any is revisited; classes with new
inputs share the budget equally; a class that holds a single valid input is retired instead
of absorbing the budget; candidates are chosen for new grammar features; a run is reproducible.
"""

from __future__ import annotations

import random

import pytest

from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler, tree_features
from tests.tablao.fixtures import SPECS, parse, parse_spec

_DIGIT = '<digit> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"\n'

# Class "a" holds exactly one valid input ("a000"); class "b" holds 1000.
_DEGENERATE_CLASS = (
    '<start> ::= <tag> <value>\n<tag> ::= "a" | "b"\n<value> ::= <digit>{3}\n'
    + _DIGIT
    + "where (str(<tag>) == 'a' and str(<value>) == '000') or "
    "(str(<tag>) == 'b' and int(<value>) >= 0)\n"
)


# Three classes from a grammar choice, each with 1000 members.
_THREE_KINDS = (
    '<start> ::= <kind> <n>\n<kind> ::= "a" | "b" | "c"\n<n> ::= <digit>{3}\n' + _DIGIT
)


def _valid(constraints, tree) -> bool:
    return all(c.check(tree) for c in constraints if isinstance(c, Constraint))


@pytest.mark.parametrize("name", list(SPECS))
def test_emits_count_all_valid(name: str):
    random.seed(0)
    grammar, constraints = parse_spec(name)
    trees = list(PartitionSampler(grammar, constraints).generate(40))
    assert len(trees) == 40
    assert all(_valid(constraints, tree) for tree in trees), name


def test_zero_count_emits_nothing():
    grammar, constraints = parse_spec("range")
    assert list(PartitionSampler(grammar, constraints).generate(0)) == []


def test_first_pass_visits_every_class():
    random.seed(1)
    grammar, constraints = parse(_THREE_KINDS, use_stdlib=False, use_cache=False)
    gen = PartitionSampler(grammar, constraints)
    assert gen.num_classes == 3
    assert [str(tree)[0] for tree in gen.generate(3)] == ["a", "b", "c"]
    assert gen.class_outputs() == [1, 1, 1]


def test_classes_with_new_inputs_share_the_budget_equally():
    random.seed(5)
    grammar, constraints = parse(_THREE_KINDS, use_stdlib=False, use_cache=False)
    gen = PartitionSampler(grammar, constraints)
    list(gen.generate(30))
    assert gen.class_outputs() == [10, 10, 10]


def test_exhausted_class_is_retired():
    random.seed(2)
    grammar, constraints = parse(_DEGENERATE_CLASS, use_stdlib=False, use_cache=False)
    gen = PartitionSampler(grammar, constraints)
    outputs = [str(tree) for tree in gen.generate(60)]
    repeats = outputs.count("a000")
    assert 1 <= repeats <= 8  # equal shares would emit it 30 times
    assert gen.exhausted() == [True, False]
    assert len(set(outputs)) == 60 - (repeats - 1)


def test_features_distinguish_terminal_values_and_paths():
    grammar, _constraints = parse(
        "<start> ::= <digit>\n" + _DIGIT, use_stdlib=False, use_cache=False
    )
    one = grammar.parse("1")
    two = grammar.parse("2")
    assert one is not None and two is not None
    assert "<digit> -> '1'" in tree_features(one)
    assert tree_features(one) != tree_features(two)
    assert "path:<start>/<digit>" in tree_features(one)


def test_empty_expansion_is_a_feature():
    grammar, _constraints = parse(
        "<start> ::= <items>\n<items> ::= <digit>*\n" + _DIGIT,
        use_stdlib=False,
        use_cache=False,
    )
    empty, filled = grammar.parse(""), grammar.parse("12")
    assert empty is not None and filled is not None
    assert "<items> -> ε" in tree_features(empty)
    assert "<items> -> ε" not in tree_features(filled)


def test_reproducible_under_seed():
    # Reproducible per (freshly parsed spec, seed), as every experiment arm runs: the grammar
    # object keeps parse and k-path caches, and a warm cache builds fewer tree nodes per draw,
    # which decides how many candidates a step draws.
    runs = []
    for _ in range(2):
        grammar, constraints = parse_spec("disjunction")
        random.seed(7)
        runs.append(
            [str(t) for t in PartitionSampler(grammar, constraints).generate(30)]
        )
    assert runs[0] == runs[1]


def test_without_turns_classes_are_drawn_with_their_natural_weights():
    # Fandango's fuzzer reaches "xz" with probability 1/2 * 1/2 and "x1" with 1/2 * 1/2 * 1/3.
    spec = '<start> ::= <a> <b>\n<a> ::= "x" | "y"\n<b> ::= <c> | "z"\n<c> ::= "1" | "2" | "3"\n'
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    random.seed(0)
    gen = PartitionSampler(grammar, constraints, use_turns=False)
    assert gen._weights is not None
    weights = dict(zip(gen.labels, gen._weights, strict=False))
    assert weights["<b>#1,<a>#0"] == pytest.approx(0.25)
    assert weights["<b>#0,<a>#0,<c>#0"] == pytest.approx(1 / 12)
    outputs = [str(tree) for tree in gen.generate(600)]
    assert 110 < outputs.count("xz") < 190 and 25 < outputs.count("x1") < 80
    # With turns, the first eight inputs are one of each class.
    random.seed(0)
    gen = PartitionSampler(grammar, constraints)
    assert len({str(tree) for tree in gen.generate(8)}) == 8
    assert gen.class_outputs() == [1] * 8


# A helper function hides that the tag "b" admits no value: folding keeps the class "b", whose
# residual search fails in every draw.
_HIDDEN_EMPTY_CLASS = (
    '<start> ::= <tag> <value> <other>\n<tag> ::= "a" | "b"\n<value> ::= <digit>{3}\n'
    "<other> ::= <digit>{3}\n" + _DIGIT + "def admits(tag, value, other):\n"
    "    return tag == 'a' and (int(value) + int(other)) % 2 == 0\n"
    "where admits(str(<tag>), str(<value>), str(<other>))\n"
)


def test_a_class_without_a_valid_trial_is_kept_and_gets_ever_fewer_turns():
    random.seed(0)
    grammar, constraints = parse(_HIDDEN_EMPTY_CLASS, use_stdlib=False, use_cache=False)
    gen = PartitionSampler(grammar, constraints)
    assert gen.labels == ["<tag>#0", "<tag>#1"]
    assert gen.inference.unproven == ["<tag>#1"]
    outputs = list(gen.generate(100))
    # Each miss doubles its wait or more, and what it builds is passed over for the other class's.
    assert gen._classes[1].visits <= 8 and gen._classes[1].outputs == 0
    assert all(_valid(constraints, tree) for tree in outputs)


def test_an_enumeration_the_budget_leaves_unsplit_takes_its_values_in_turn():
    """With room for one category, `<b>` stays free in both classes of `<a>`: within each
    class its three values come in turn, one per output, and without turns by chance."""
    from fandango.language.symbols.non_terminal import NonTerminal

    grammar, constraints = parse(
        "<start> ::= <a> <b>\n<a> ::= 'x' | 'y'\n<b> ::= '0' | '1' | '2'\n",
        use_stdlib=False,
        use_cache=False,
    )
    random.seed(3)
    sampler = PartitionSampler(grammar, constraints, max_classes=2)
    assert [c.producer.value_turns for c in sampler._classes] == [
        (NonTerminal("<b>"),),
        (NonTerminal("<b>"),),
    ]
    outputs = [str(tree) for tree in sampler.generate(6)]
    assert sorted(outputs) == ["x0", "x1", "x2", "y0", "y1", "y2"]
    off = PartitionSampler(grammar, constraints, max_classes=2, use_value_turns=False)
    assert all(not c.producer.value_turns for c in off._classes)
    chance = PartitionSampler(grammar, constraints, max_classes=2, use_turns=False)
    assert all(not c.producer.value_turns for c in chance._classes)


def test_two_enumerations_left_free_take_all_their_joint_values_in_turn():
    """`<b>` and `<c>` have two values each: within each class, the first four outputs take
    the four joint values (`producer.turn_values`), not two of them in step."""
    from fandango.language.symbols.non_terminal import NonTerminal

    grammar, constraints = parse(
        "<start> ::= <a> <b> <c>\n<a> ::= 'x' | 'y'\n<b> ::= '0' | '1'\n<c> ::= 'p' | 'q'\n",
        use_stdlib=False,
        use_cache=False,
    )
    random.seed(3)
    sampler = PartitionSampler(grammar, constraints, max_classes=2)
    assert [c.producer.value_turns for c in sampler._classes] == [
        (NonTerminal("<b>"), NonTerminal("<c>"))
    ] * 2
    outputs = [str(tree) for tree in sampler.generate(8)]
    assert sorted(outputs) == sorted(
        a + b + c for a in "xy" for b in "01" for c in "pq"
    )


_ENTRIES = (
    "<start> ::= <entry1> | <entry1> <entry2> | <entry1> <entry2> <entry3>\n"
    "<entry1> ::= <kind1> <size1>\n<kind1> ::= 'f' | 'd'\n<size1> ::= '0'\n"
    "<entry2> ::= <kind2> <size2>\n<kind2> ::= 'f' | 'd'\n<size2> ::= <digit>\n"
    "<entry3> ::= <kind3> <size3>\n<kind3> ::= 'f' | 'd'\n<size3> ::= <digit>\n"
    + _DIGIT
)


def test_a_mixed_family_class_mixes_its_members_after_their_value_turns():
    """The kinds of a mixed class's entries also take value turns, which can give them one
    kind; the producer mixes them afterwards (`Producer._mix`), so every output holds."""
    grammar, constraints = parse(_ENTRIES, use_stdlib=False, use_cache=False)
    random.seed(1)
    sampler = PartitionSampler(grammar, constraints)
    mixed = [
        position
        for position, label in enumerate(sampler.labels)
        if label.endswith("<family0>#2")
    ]
    assert mixed
    for position in mixed:
        assert {s.name() for s in sampler._classes[position].producer.value_turns} & {
            "<kind1>",
            "<kind2>",
            "<kind3>",
        }
    for position in mixed:
        producer = sampler._classes[position].producer
        for turn in range(8):
            producer.turn = turn
            tree = producer.produce_one()
            assert not getattr(tree, "unsolved", False)
            assert set(str(tree)[::2]) == {"f", "d"}


def test_the_classes_of_a_round_take_different_values_of_their_later_enumerations():
    """Four classes of `<a>` leave `<b>` (two values) and `<c>` (four) free: in the first round
    every class takes `<b>`'s first value, as each class's first input takes its first
    enumeration's first value, and the four classes take all four values of `<c>`."""
    grammar, constraints = parse(
        "<start> ::= <a> <b> <c>\n<a> ::= 'w' | 'x' <e> | 'y' <e> <e> | 'z' <e> <e> <e>\n"
        "<e> ::= 'e'\n<b> ::= '0' | '1'\n<c> ::= 'p' | 'q' | 'r' | 's'\n",
        use_stdlib=False,
        use_cache=False,
    )
    random.seed(3)
    sampler = PartitionSampler(grammar, constraints, max_classes=4, use_values=False)
    first = [str(tree) for tree in sampler.generate(4)]
    assert sorted(s[0] for s in first) == ["w", "x", "y", "z"]
    assert {s[-2] for s in first} == {"0"}
    assert sorted(s[-1] for s in first) == ["p", "q", "r", "s"]
    off = PartitionSampler(
        grammar, constraints, max_classes=4, use_values=False, use_value_turns=False
    )
    assert all(c.producer.turn_offset == 0 for c in off._classes)


def test_a_class_without_outputs_measures_its_candidates_against_the_run():
    """Before its first output a class compares a candidate with the run's latest outputs of
    every class (adaptive random testing over the tests so far); afterwards with its own."""
    from fandango.evolution.algorithm.tablao import sampler as module
    from fandango.evolution.algorithm.tablao.diversity import value_profile

    grammar, constraints = parse(_THREE_KINDS, use_stdlib=False, use_cache=False)
    random.seed(1)
    gen = PartitionSampler(grammar, constraints)
    outputs = list(gen.generate(2 * module._ART_MEMORY))
    assert len(gen._recent) == module._ART_MEMORY
    fresh = module._Class.__new__(module._Class)
    fresh.profiles = []
    profile = value_profile(outputs[-1])
    assert fresh.spread(profile) == 1.0
    assert fresh.spread(profile, gen._recent) == 0.0
    fresh.profiles = [value_profile(outputs[0])]
    assert fresh.spread(profile, gen._recent) == fresh.spread(profile)


def test_a_blocked_repeated_choice_takes_its_least_alternative_in_turn():
    """The budget holds the two kinds, so the name endings (held twice) are blocked. Each class
    draws them freely in its first output, and in its second every name ends in the least
    alternative, '.', the case chance gives in a quarter of the inputs."""
    from fandango.language.symbols.non_terminal import NonTerminal

    grammar, constraints = parse(
        "<start> ::= <kind> <name> <name>\n<kind> ::= 'A' <d> | 'B' <d> <d>\n"
        "<name> ::= <label> <end>\n<label> ::= 'a' | 'b' | 'c'\n<end> ::= '.' | '>' <d> <d>\n"
        "<d> ::= '0' | '1'\n",
        use_stdlib=False,
        use_cache=False,
    )
    random.seed(2)
    sampler = PartitionSampler(grammar, constraints, max_classes=2, use_values=False)
    assert sampler.inference.blocked_symbols == ["<end>"]
    assert [c.producer.base_turns for c in sampler._classes] == [
        (("base", (NonTerminal("<end>"),), 0, 2),)
    ] * 2
    outputs = [str(tree) for tree in sampler.generate(4)]
    assert all(">" not in output for output in outputs[2:])
    off = PartitionSampler(
        grammar, constraints, max_classes=2, use_values=False, use_blocked_turns=False
    )
    assert all(not c.producer.base_turns for c in off._classes)
    chance = PartitionSampler(
        grammar, constraints, max_classes=2, use_values=False, use_turns=False
    )
    assert all(not c.producer.base_turns for c in chance._classes)


def test_a_derived_field_that_divides_by_zero_does_not_stop_the_run():
    """`<q>` is computed as 72 // `<n>`, and the free digit `<n>` may be 0 (as a widened
    WAVE's bit depth). Fandango 1.3.2 counts a constraint that raises as satisfied, so such an
    input is valid; the run goes on, and every output holds the constraint."""
    grammar, constraints = parse(
        "<start> ::= <n> ':' <q>\n<n> ::= <digit>\n<q> ::= <digit>+\n"
        + _DIGIT
        + "where int(<q>) == 72 // int(<n>)\n",
        use_stdlib=False,
        use_cache=False,
    )
    random.seed(0)
    outputs = [
        str(tree) for tree in PartitionSampler(grammar, constraints).generate(30)
    ]
    assert len(outputs) == 30 and len(set(outputs)) >= 8
    assert all(_valid(constraints, grammar.parse(output)) for output in outputs)
