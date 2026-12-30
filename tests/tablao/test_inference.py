"""
Classes inferred from the specification.

Structural classes come from unambiguous grammar choices at singleton positions, constraint
modes are normalized (parenthesized `or`, membership sets), infeasible combinations are
dropped, ambiguous value choices stay unsplit, and overlapping modes are detected and assigned
canonically.
"""

from __future__ import annotations

import random
from typing import Any

import pytest

from fandango.api import Fandango, get_algorithm_class
from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.inference import infer_partition
from fandango.evolution.algorithm.tablao.sampler import (
    PartitionSampler,
    TablaoAlgorithm,
)
from tests.utils import RESOURCES_ROOT

from .fixtures import parse

_DIGIT = '<digit> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"\n'


def _spec(text: str):
    return parse(text, use_stdlib=False, use_cache=False)


def _file(path: str):
    with (RESOURCES_ROOT / path).open() as source:
        return parse(source, use_cache=False)


def test_grammar_choices_become_classes_without_any_or():
    grammar, constraints = _spec(
        '<start> ::= <kind> ":" <digit>\n<kind> ::= "a" | "b" | "c"\n' + _DIGIT
    )
    random.seed(0)
    classes, report = infer_partition(grammar, constraints)
    assert len(classes) == 3 and report.split_symbols == ["<kind>"]


def test_ambiguous_value_choice_stays_unsplit():
    grammar, constraints = _spec(
        '<start> ::= <cell>\n<cell> ::= "0" | <digit>\n' + _DIGIT
    )
    random.seed(0)
    classes, report = infer_partition(grammar, constraints)
    assert len(classes) == 1 and report.ambiguous_symbols == ["<cell>"]


def test_infeasible_combinations_are_dropped():
    grammar, constraints = _spec(
        '<start> ::= <kind> <body>\n<kind> ::= "a" | "b"\n<body> ::= "" | "x"\n'
        "where (str(<kind>) == 'a' and str(<body>) == '') or "
        "(str(<kind>) == 'b' and str(<body>) == 'x')\n"
    )
    random.seed(0)
    classes, report = infer_partition(grammar, constraints)
    assert len(classes) == 2 and report.overlaps == {}


def test_parenthesized_or_and_membership_are_normalized():
    grammar, constraints = _spec(
        "<start> ::= <d1> <d2>\n<d1> ::= <digit>\n<d2> ::= <digit>\n"
        + _DIGIT
        + "where (int(<d1>) < 3 or int(<d1>) > 6) and int(<d2>) in [1, 4, 7]\n"
    )
    # Fandango 1.3.2 parses the inner `or` itself; the membership is split by normalization.
    assert len(ConstraintAnalyzer(constraints).detect_modes()) == 2
    assert len(ConstraintAnalyzer(constraints, normalize=True).detect_modes()) == 6


def test_overlapping_modes_are_detected_and_assigned_canonically():
    grammar, constraints = _spec(
        "<start> ::= <d>\n<d> ::= <digit>\n"
        + _DIGIT
        + "where int(<d>) < 6 or int(<d>) > 3\n"
    )
    # Four trials of each mode can miss the overlap (4 and 5) by chance.
    overlaps = 0
    for seed in range(8):
        random.seed(seed)
        classes, report = infer_partition(grammar, constraints)
        assert classes[1].excluded == (classes[0].mode,)
        overlaps += bool(report.overlaps)
    assert overlaps
    random.seed(1)
    gen = PartitionSampler(grammar, constraints)
    outputs = [int(str(tree)) for tree in gen.generate(20)]
    # 4 and 5 count as seen for class 1 (> 3): they belong to class 0 (< 6).
    assert not gen._classes[0].excluded and len(gen._classes[1].excluded) == 1
    assert sorted(set(outputs)) == list(range(10))


def test_a_split_is_decided_by_its_count_after_pruning():
    # The product of alternatives (2 x 4 = 8) exceeds the budget of 4, but the coupling leaves
    # exactly four feasible classes, which fit.
    grammar, constraints = _spec(
        "<start> ::= <t> <d>\n<t> ::= b'g' | b'c'\n<d> ::= b'1' | b'2' | b'3' | b'4'\n"
        "where (bytes(<t>) == b'g') == (bytes(<d>) == b'1')\n"
    )
    random.seed(0)
    classes, report = infer_partition(grammar, constraints, max_classes=4)
    assert len(classes) == 4 and sorted(report.split_symbols) == ["<d>", "<t>"]


def test_png_recovers_the_25_colour_filter_classes():
    grammar, constraints = _file("png25.fan")
    random.seed(0)
    classes, report = infer_partition(grammar, constraints)
    assert len(classes) == 25
    # The colour type, which the constraints test, splits first; the classes are the product.
    assert report.split_symbols == ["<colour_type>", "<plte>", "<filter1>"]
    assert "<pixel>" not in report.split_symbols


def test_tga_modes_come_from_grammar_choices():
    grammar, constraints = _file("tga.fan")
    random.seed(0)
    classes, report = infer_partition(grammar, constraints)
    assert len(classes) == 8
    assert sorted(report.split_symbols) == ["<depth>", "<imagetype>", "<row1_header>"]


def test_the_sampler_generates_valid_outputs_through_the_api():
    assert get_algorithm_class("tablao") is TablaoAlgorithm
    text = '<start> ::= <kind> ":" <digit>\n<kind> ::= "a" | "b"\n' + _DIGIT
    fan = Fandango(text, use_stdlib=False, use_cache=False)
    fan.init_population(algorithm="tablao", random_seed=2)
    outputs = []
    for tree in fan.generate_solutions():
        outputs.append(str(tree))
        if len(outputs) == 12:
            break
    # The choice among a few candidate draws prefers unseen outputs; it does not guarantee them.
    assert {o[0] for o in outputs} == {"a", "b"} and len(set(outputs)) >= 10


@pytest.mark.parametrize(
    "name", ["disjunction", "triple_disjunction", "range", "binary_crc"]
)
def test_inferred_generation_stays_valid_on_fixture_specs(name: str):
    from tests.tablao.fixtures import parse_spec

    grammar, constraints = parse_spec(name)
    random.seed(3)
    trees = list(PartitionSampler(grammar, constraints).generate(30))
    hard = [c for c in constraints if isinstance(c, Constraint)]
    assert len(trees) == 30 and all(all(c.check(t) for c in hard) for t in trees)


_PAIRED = (
    "<start> ::= <a> <b> <c>\n"
    "<a> ::= 'a' | 'b' | 'c'\n"
    "<b> ::= '0' | '1' | '2'\n"
    "<c> ::= 'x' | 'y' | 'z'\n"
    "where ord(str(<a>)) - ord('a') == int(<b>)\n"
)


_COUPLED = (
    "<start> ::= <a> <b> <c>\n"
    "<a> ::= 'a' | 'b' | 'c'\n"
    "<b> ::= '0' | '1' | '2'\n"
    "<c> ::= 'x' | 'y' | 'z'\n"
    "where (str(<a>) == 'a') == (str(<b>) == '0')\n"
    "where (str(<a>) == 'b') == (str(<b>) == '1')\n"
)


def test_a_split_beyond_the_product_bound_is_decided_after_pruning():
    """`<b>` would make 9 classes (above twice the budget of 4) but only 3 pairs are legal, so
    it is split; `<c>`, which no constraint reads, stays blocked without folding."""
    random.seed(0)
    grammar, constraints = _spec(_COUPLED)
    classes, report = infer_partition(grammar, constraints, max_classes=4)
    assert report.split_symbols == ["<a>", "<b>"]
    assert report.blocked_symbols == ["<c>"]
    assert sorted(class_.choices for class_ in classes) == [
        (("<a>", 0), ("<b>", 0)),
        (("<a>", 1), ("<b>", 1)),
        (("<a>", 2), ("<b>", 2)),
    ]


def test_a_choice_derived_from_a_split_choice_is_no_category():
    """`int(<b>)` is computed from `<a>`, so once `<a>` is split, `<b>` adds no class."""
    random.seed(0)
    grammar, constraints = _spec(_PAIRED)
    classes, report = infer_partition(grammar, constraints, max_classes=4)
    assert report.split_symbols == ["<a>"]
    assert sorted(class_.choices for class_ in classes) == [
        (("<a>", 0),),
        (("<a>", 1),),
        (("<a>", 2),),
    ]


_REPEATED = (
    "<start> ::= <item>{0,3}\n<item> ::= <a> | <b>\n<a> ::= 'a' <d>\n<b> ::= 'b' <d>\n"
    "<d> ::= '0' | '1'\n"
)


def test_a_repeated_choice_gives_a_class_per_alternative_and_one_for_the_rest():
    from fandango.evolution.algorithm.tablao.inference import repeated_symbols
    from fandango.language.symbols.non_terminal import NonTerminal

    grammar, constraints = _spec(_REPEATED)
    # `<d>` chooses between values only, so it is no category.
    assert repeated_symbols(grammar, NonTerminal("<start>")) == [NonTerminal("<item>")]
    random.seed(1)
    # The value `<d>` of the first item is a category of its own (`use_optional`), which
    # `test_presence.py` covers.
    classes, report = infer_partition(
        grammar, constraints, pairwise=True, use_optional=False
    )
    assert report.repeated_symbols == ["<item>"]
    assert [c.label for c in classes] == ["<item>#0", "<item>#1", "<item>#2"]
    assert abs(sum(c.natural_share for c in classes) - 1.0) < 1e-9
    from fandango.evolution.algorithm.tablao.producer import Producer

    mixed = False
    for input_class, first in zip(classes, ("a", "b", None), strict=False):
        producer = Producer(
            input_class.grammar, input_class.plan, requirement=input_class.requirement
        )
        for _ in range(10):
            tree = producer.produce_one()
            if getattr(tree, "unsolved", False):  # no member in the draws allowed
                continue
            text = str(tree)
            if first is None:  # the rest: no item
                assert not text
            else:
                # The first item takes the class's alternative; the others are left free.
                assert text and text[0] == first
                mixed |= len(set(text[::2])) > 1
    assert mixed


def test_a_class_of_a_repeated_choice_is_drawn_with_its_share_without_turns():
    grammar, constraints = _spec(_REPEATED)
    random.seed(1)
    sampler = PartitionSampler(
        grammar, constraints, use_turns=False, use_homogeneous=False, use_optional=False
    )
    # A class's weight is the share of fuzzed inputs whose first item takes its alternative;
    # the rest is the share with no item.
    weights = sampler._weights
    assert weights is not None
    assert abs(sum(weights) - 1.0) < 1e-9 and all(w > 0.1 for w in weights)
    assert abs(weights[0] - weights[1]) < 0.25


_OPTIONAL_FIRST = (
    "<start> ::= <item>{1,3}\n<item> ::= <pre>? <a> | <pre>? <b>\n<pre> ::= 'p'\n"
    "<a> ::= 'a' <d>\n<b> ::= 'b' <d>\n<d> ::= '0' | '1'\n"
)


def test_an_alternative_that_opens_with_an_absent_optional_part_is_recognized():
    """`<pre>? <a> | <pre>? <b>`: with `<pre>` absent, the first child decides (GNU TAR's
    members, which may open with a long-name header)."""
    from fandango.evolution.algorithm.tablao.inference import _alternative_index
    from fandango.language.symbols.non_terminal import NonTerminal

    grammar, _constraints = _spec(_OPTIONAL_FIRST)
    alternatives = grammar.rules[NonTerminal("<item>")].alternatives
    random.seed(0)
    seen = set()
    for _ in range(30):
        tree = grammar.fuzz(NonTerminal("<start>"), max_nodes=100)
        for item in tree.find_all_nodes(NonTerminal("<item>")):
            letter = str(item).lstrip("p")[0]
            assert _alternative_index(alternatives, item) == "ab".index(letter)
            seen.add((str(item).startswith("p"), letter))
    assert len(seen) == 4


def test_a_rest_class_that_cannot_hold_an_input_is_not_built():
    """Every input holds an `<item>`, and each alternative has a class: no rest class."""
    grammar, constraints = _spec(_OPTIONAL_FIRST)
    random.seed(1)
    # Without the optional parts of the first occurrence, which would refine both classes.
    classes, report = infer_partition(
        grammar, constraints, pairwise=True, use_optional=False
    )
    assert report.repeated_symbols == ["<item>"]
    assert [c.label for c in classes] == ["<item>#0", "<item>#1"]
    assert not report.infeasible


_NESTED = (
    "<start> ::= <item>{1,3}\n<item> ::= <a> | <b>\n<a> ::= 'a' <c>{1,2}\n<b> ::= 'b'\n"
    "<c> ::= <x> | <y>\n<x> ::= 'x'\n<y> ::= 'y'\n"
)


def test_a_homogeneous_class_fixes_every_occurrence_and_splits_the_choices_inside():
    grammar, constraints = _spec(_NESTED)
    random.seed(1)
    classes, report = infer_partition(
        grammar, constraints, pairwise=True, homogeneous=True, use_optional=False
    )
    assert report.repeated_symbols == ["<item>", "<c>"]
    # Every item takes alternative 0 and every `<c>` inside alternative 0, and so on; the
    # rest classes hold the inputs that mix them.
    assert [c.label for c in classes] == [
        "<item>#0,<c>#0",
        "<item>#0,<c>#1",
        "<item>#0,<c>#2",
        "<item>#1",
        "<item>#2",
    ]
    assert abs(sum(c.natural_share for c in classes) - 1.0) < 1e-9
    from fandango.evolution.algorithm.tablao.producer import Producer

    expected = {"<item>#0,<c>#0": {"x"}, "<item>#0,<c>#1": {"y"}, "<item>#1": {"b"}}
    for input_class in classes:
        producer = Producer(
            input_class.grammar, input_class.plan, requirement=input_class.requirement
        )
        for _ in range(10):
            tree = producer.produce_one()
            if getattr(tree, "unsolved", False):  # no member in the draws allowed
                continue
            text = str(tree)
            letters = set(text) - {"a"} if "<c>" in input_class.label else set(text)
            if input_class.label in expected:
                assert letters == expected[input_class.label]
            elif input_class.label == "<item>#0,<c>#2":
                assert set(text) == {"a", "x", "y"}
            else:
                assert "a" in text and "b" in text


_LEXICAL = (
    "<start> ::= <sp> <item> (<sp> <item>){0,2}\n<sp> ::= <blank> | <tab>\n"
    "<blank> ::= ' '\n<tab> ::= '\t'+\n<item> ::= <pair> | <list>\n"
    "<pair> ::= 'p' <blank>{0,1}\n<list> ::= 'l' <pair>{1,2}\n"
)


def test_lexical_repeated_choices_wait_for_the_structural_ones():
    from fandango.evolution.algorithm.tablao.inference import _tokens
    from fandango.language.symbols.non_terminal import NonTerminal

    grammar, constraints = _spec(_LEXICAL)
    lexical = _tokens(grammar)
    assert NonTerminal("<sp>") in lexical and NonTerminal("<item>") not in lexical
    # A token may repeat characters, not other tokens.
    assert NonTerminal("<pair>") in lexical and NonTerminal("<list>") not in lexical
    random.seed(1)
    _classes, report = infer_partition(
        grammar, constraints, pairwise=True, homogeneous=True
    )
    assert report.repeated_symbols[0] == "<sp>"
    _classes, report = infer_partition(
        grammar, constraints, pairwise=True, homogeneous=True, tokens=True
    )
    assert report.repeated_symbols[0] == "<item>"


_SITES = (
    "<start> ::= 'A' <ans> 'B' <auth>\n<ans> ::= <rr>{0,3}\n<auth> ::= <rr>{0,2}\n"
    "<rr> ::= 'n' <rec>\n<rec> ::= <x> | <y>\n<x> ::= 'x'\n<y> ::= 'y'\n"
)


def test_a_homogeneous_choice_is_judged_over_the_first_list_that_holds_it():
    from fandango.evolution.algorithm.tablao.inference import _repeated_kind, _site
    from fandango.language.symbols.non_terminal import NonTerminal

    grammar, _constraints = _spec(_SITES)
    start, record = NonTerminal("<start>"), NonTerminal("<rec>")
    site = _site(grammar, start, record)
    assert site == NonTerminal("<ans>")
    alternatives = grammar.rules[record].alternatives
    tree = grammar.parse("AnxnxBny", start="<start>")
    # The answers are all of the first alternative; over the whole input they mix.
    assert _repeated_kind(tree, record, alternatives, True, site) == 0
    assert _repeated_kind(tree, record, alternatives, True, None) == 2
    # No answer: the rest.
    assert (
        _repeated_kind(
            grammar.parse("ABny", start="<start>"), record, alternatives, True, site
        )
        == 2
    )


_ENTRIES = (
    "<start> ::= <entry1> | <entry1> <entry2> | <entry1> <entry2> <entry3>\n"
    "<entry1> ::= <kind1> <size1>\n<kind1> ::= 'f' | 'd'\n<size1> ::= '0'\n"
    "<entry2> ::= <kind2> <size2>\n<kind2> ::= 'f' | 'd'\n<size2> ::= <digit>\n"
    "<entry3> ::= <kind3> <size3>\n<kind3> ::= 'f' | 'd'\n<size3> ::= <digit>\n"
    + _DIGIT
)


def test_a_choice_in_numbered_copies_is_a_family_category():
    from fandango.evolution.algorithm.tablao.inference import families
    from fandango.evolution.algorithm.tablao.producer import Producer
    from fandango.language.symbols.non_terminal import NonTerminal

    grammar, constraints = _spec(_ENTRIES)
    # The entries are copies up to their fields (the first entry's fixed size).
    assert [
        [m.name() for m in f] for f in families(grammar, NonTerminal("<start>"))
    ] == [["<kind1>", "<kind2>", "<kind3>"]]
    random.seed(1)
    classes, report = infer_partition(grammar, constraints, pairwise=True)
    assert report.family_symbols == ["<kind1>,<kind2>,<kind3>"]
    # The entry count comes first (fewer alternatives); one entry cannot mix kinds.
    assert [c.label for c in classes] == [
        "<start>#0,<family0>#0",
        "<start>#0,<family0>#1",
        "<start>#1,<family0>#0",
        "<start>#1,<family0>#1",
        "<start>#1,<family0>#2",
        "<start>#2,<family0>#0",
        "<start>#2,<family0>#1",
        "<start>#2,<family0>#2",
    ]
    for count in range(3):
        shares = [
            c.natural_share for c in classes if c.choices[0] == ("<start>", count)
        ]
        assert abs(sum(shares) - 1.0) < 0.05
    for input_class in classes:
        producer = Producer(
            input_class.grammar, input_class.plan, requirement=input_class.requirement
        )
        kind = input_class.choices[-1][1]
        for _ in range(10):
            kinds = set(str(producer.produce_one())[::2])
            assert kinds == ({"f", "d"} if kind == 2 else {"fd"[kind]})
    _, without = infer_partition(
        grammar, constraints, pairwise=True, use_families=False
    )
    assert without.family_symbols == [] and "<kind1>" in without.split_symbols


def test_a_category_without_a_rule_is_ordered_by_its_value():
    """Presence, slot, form and family categories are named by pseudo-symbols that have no
    rule; the canonical tie order of a pairwise selection orders them by value."""
    from fandango.evolution.algorithm.tablao.inference import _choice_text

    grammar, _constraints = _spec("<start> ::= <a>\n<a> ::= 'x' | 'y'\n")
    assert _choice_text(grammar, ("<a>", 1)) < _choice_text(grammar, ("<a>", 2))
    assert _choice_text(grammar, ("<presence0>", 2)) < _choice_text(
        grammar, ("<presence0>", 10)
    )


def test_an_enumeration_the_constraints_test_ranks_with_the_structural_choices():
    """`<t>` decides which constraint holds, as a choice between helper groups of its values
    would: it is split before the smaller enumeration `<s>`, which no case tests. Without
    the tests, the smaller enumeration comes first."""
    from fandango.evolution.algorithm.tablao.inference import (
        _case_tests,
        _split_priority,
    )
    from fandango.language.symbols.non_terminal import NonTerminal

    grammar, constraints = _spec(
        "<start> ::= <t> <s>\n<t> ::= '1' | '2' | '3' | '4' | '5'\n<s> ::= 'x' | 'y'\n"
        "where (len(str(<s>)) == 1) if str(<t>) in ('1', '2') else True\n"
    )
    t, s = NonTerminal("<t>"), NonTerminal("<s>")
    tested = _case_tests(constraints)
    assert tested == {t: 1}
    order = {symbol: index for index, symbol in enumerate(grammar.rules)}
    assert _split_priority(grammar, t, 1, order, tested) < _split_priority(
        grammar, s, 1, order, tested
    )
    assert _split_priority(grammar, s, 1, order) < _split_priority(grammar, t, 1, order)


_VALUES = (
    "<start> ::= <arg> <end> <item> <count> <table> <flags> <mode>\n"
    "<arg> ::= <d> | b'w' <d> <d>\n<d> ::= rb'[0-9]'\n"
    "<end> ::= b'>' | <sp> b'>'\n<sp> ::= rb' {1,3}'\n"
    "<item> ::= <num> | <list>\n<num> ::= <d>{1,3}\n<list> ::= b'[' <num>{1,2} b']'\n"
    "<count> ::= <c1> <list> | <c2> <list> <list>\n<c1> ::= b'1'\n<c2> ::= b'2'\n"
    "<table> ::= <t1> | <t2>\n<t1> ::= rb'[a-z]{3}'\n<t2> ::= rb'[a-z]{6}'\n"
    "<flags> ::= b'a' | b'b'\n<mode> ::= <mr> | <mw>\n<mr> ::= b'r'\n<mw> ::= b'w'\n"
    "where len(bytes(<table>)) == (3 if bytes(<flags>) == b'a' else 6)\n"
)


def test_choices_of_a_value_are_told_from_choices_of_a_structure():
    """An argument in one or two digits, an optional space before '>' and two literals written
    through helper rules are flat lexemes, and one list or two is one structure in two numbers:
    each chooses a value of the input. A choice between a number and a list chooses a
    structure, and so does a table width that a constraint ties to another field."""
    from fandango.evolution.algorithm.tablao.inference import value_choices
    from fandango.language.symbols.non_terminal import NonTerminal

    grammar, constraints = _spec(_VALUES)
    start = NonTerminal("<start>")
    assert value_choices(grammar, constraints, start) == {
        NonTerminal("<arg>"),
        NonTerminal("<end>"),
        NonTerminal("<count>"),
        NonTerminal("<mode>"),
    }
    free = [c for c in constraints if "<table>" not in c.format_as_spec()]
    assert NonTerminal("<table>") in value_choices(grammar, free, start)


_WIDTHS = (
    "<start> ::= <arg> <shape>\n<arg> ::= <d> | b'w' <d> <d>\n<d> ::= rb'[0-9]'\n"
    "<shape> ::= <num> | <list> | <pair>\n<num> ::= <d>{1,3}\n"
    "<list> ::= b'[' <num>{1,2} b']'\n<pair> ::= b'(' <num> <num>{1,2} b')'\n"
)


def test_a_choice_of_a_value_waits_for_the_structural_choices():
    """Outermost first and fewest alternatives first, the argument's two widths take the budget
    of three classes and block the shapes. As a value the argument ranks with the
    enumerations, after the shapes, and is the one blocked."""
    grammar, constraints = _spec(_WIDTHS)
    random.seed(0)
    _classes, report = infer_partition(grammar, constraints, max_classes=3)
    assert report.split_symbols == ["<arg>"] and "<shape>" in report.blocked_symbols
    random.seed(0)
    classes, report = infer_partition(grammar, constraints, max_classes=3, values=True)
    assert report.value_symbols == ["<arg>"] and report.split_symbols == ["<shape>"]
    assert [c.label for c in classes] == ["<shape>#0", "<shape>#1", "<shape>#2"]
    assert "<arg>" in report.blocked_symbols
    random.seed(0)
    sampler = PartitionSampler(grammar, constraints, max_classes=3, use_values=True)
    assert sampler.inference.split_symbols == ["<shape>"]
    random.seed(0)
    sampler = PartitionSampler(grammar, constraints, max_classes=3, use_values=False)
    assert sampler.inference.split_symbols == ["<arg>"]


_COUNTED = (
    "<start> ::= <arr>\n"
    "<arr> ::= <h0> | <h1> <el> | <h2> <el>{2} | <h3> <el>{3} | <long>\n"
    "<h0> ::= b'\\x90' | b'\\xa0'\n<h1> ::= b'\\x91' | b'\\xa1'\n<h2> ::= b'\\x92' | b'\\xa2'\n"
    "<h3> ::= b'\\x93' | b'\\xa3'\n<long> ::= b'\\xdc' <el>{4,9}\n<el> ::= b'a' | b'b' <el>\n"
)


def test_a_hand_unrolled_repetition_is_one_structure():
    """An array of zero to three elements behind a header of its count chooses a count: the
    counted alternatives become one helper choice, so the array splits into the counted arrays
    and the long one, and the natural weights keep the fuzzer's four fifths and one fifth."""
    from fandango.evolution.algorithm.tablao.inference import count_groups
    from fandango.evolution.algorithm.tablao.sampler import natural_weights
    from fandango.language.symbols.non_terminal import NonTerminal

    grammar, constraints = _spec(_COUNTED)
    grouped_grammar, grouped = count_groups(grammar)
    assert grouped == {"<arr>": (0, 4, 5)}
    rules: dict[NonTerminal, Any] = grouped_grammar.rules
    assert len(rules[NonTerminal("<arr>")].alternatives) == 2
    assert len(rules[NonTerminal("<arr_counted>")].alternatives) == 4
    random.seed(0)
    classes, report = infer_partition(grouped_grammar, constraints)
    assert report.split_symbols[0] == "<arr>"
    counted = [c for c in classes if c.label.startswith("<arr>#0")]
    long = [c for c in classes if c.label.startswith("<arr>#1")]
    assert counted and long and len(counted) + len(long) == len(classes)
    weights = natural_weights(grouped_grammar, classes, grouped)
    assert sum(
        w for c, w in zip(classes, weights, strict=False) if c in long
    ) == pytest.approx(0.2, abs=0.01)
    random.seed(0)
    sampler = PartitionSampler(grammar, constraints)
    assert sampler.inference.count_groups == ["<arr>"]
    assert (
        PartitionSampler(grammar, constraints, use_counts=False).inference.count_groups
        == []
    )
    assert (
        count_groups(_spec("<start> ::= <a>\n<a> ::= b'x' | b'y' | b'z' | b'w'\n")[0])[
            1
        ]
        == {}
    )


def test_the_least_alternative_is_the_shortest_whatever_the_order():
    """`_base` takes the alternative with the shortest derivation, and among literals of one
    length the smallest; a tie between structures has no least alternative."""
    from fandango.evolution.algorithm.tablao.inference import _base
    from fandango.language.symbols.non_terminal import NonTerminal

    grammar, _ = _spec(
        "<start> ::= <e> <f> <g>\n<e> ::= b'>' <d> <d> | b'.' | <d> b'>'\n"
        "<f> ::= b'b' | b'a'\n<g> ::= <d> | <d>\n<d> ::= rb'[0-9]'\n"
    )

    def alternatives(name):
        return grammar.rules[NonTerminal(name)].alternatives

    assert _base(grammar, alternatives("<e>")) == 1
    assert _base(grammar, alternatives("<f>")) == 1
    assert _base(grammar, alternatives("<g>")) is None


def test_inference_without_repeated_choices_keeps_the_options(monkeypatch):
    """When no class has a valid trial, the classes are inferred again without the repeated
    choices: with the options given, `values` among them."""
    from fandango.evolution.algorithm.tablao import inference as module

    grammar, constraints = _spec(
        '<start> ::= <kind> <n> <item>{1,3}\n<kind> ::= "a" | "b"\n'
        '<n> ::= <d>{2}\n<d> ::= "1" | "2"\n<item> ::= "x" | "y" <d>\n'
        'where int(<n>) in ([11, 12] if str(<kind>) == "a" else [21, 22])\n'
        "where sum(map(ord, str(<start>))) == 1\n"  # never, and no folding tells
    )
    again = []

    def recorded(*args, **kwargs):
        again.append((kwargs["use_repeated"], kwargs["members"], kwargs["values"]))
        return infer_partition(*args, **kwargs)

    monkeypatch.setattr(module, "infer_partition", recorded)
    random.seed(0)
    with pytest.raises(ValueError, match="no input"):
        infer_partition(grammar, constraints, members=True)
    assert again == [(False, True, False)]
