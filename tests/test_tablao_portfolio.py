"""Grafts, the place of repeats, and moves against fresh draws in the Tablao algorithm."""

import gc
import itertools
import math
import random
import sys
import time
from typing import Any

import pytest

from fandango import Fandango
from fandango.constraints.constraint import Constraint
from fandango.errors import FandangoGeneratorError
from fandango.evolution.algorithm.tablao.caches import (
    FitnessCache,
    kept_nodes,
    shrink_caches,
)
from fandango.evolution.algorithm.tablao.collector import YOUNG, paced
from fandango.evolution.algorithm.tablao.fold import _min_occurrences, _singletons
from fandango.evolution.algorithm.tablao.inference import (
    _SHARE_SAMPLES,
    _ambiguous,
    _below,
    _completes,
    _most,
    _repeated_shares,
    _unbounded,
    ending,
    infer_partition,
    specialize,
)
from fandango.evolution.algorithm.tablao.producer import Producer
from fandango.evolution.algorithm.tablao.reach import graph
from fandango.evolution.algorithm.tablao.resolvers import local as _local
from fandango.evolution.algorithm.tablao.resolvers.base import GenerationContext
from fandango.evolution.algorithm.tablao.sampler import (
    _FIRST_DRAWS,
    _FIRST_TRIES,
    _GRAFT_OUT_TRIES,
    _GRAFT_SECONDS,
    _GRAFT_WAIT,
    _RENEW_LEAST,
    _STEP_CAP,
    _STEP_LEAST,
    _STEP_SHARE,
    PartitionSampler,
    TablaoAlgorithm,
    _meets,
    _profile,
    _reachable_edges,
    _source_edges,
    _unlocked,
)
from fandango.language.grammar import regex_sampler
from fandango.language.parse.parse import parse
from fandango.language.symbols.non_terminal import NonTerminal

DIGIT = "<digit> ::= '0' | '1' | '2' | '3' | '4' | '5' | '6' | '7' | '8' | '9'"

# Each segment is its length and a body; the rich body is longer than the plain one.
SEGMENTS = rf"""
<start> ::= <seg>{{2,4}}
<seg> ::= <len> <body>
<len> ::= <digit>
<body> ::= <plain> | <rich>
<plain> ::= 'p'
<rich> ::= 'r' <digit>{{2,5}}
{DIGIT}
where forall <s> in <seg>: int(str(<s>.<len>)) == len(str(<s>.<body>))
"""

# Forty kinds of item: a random derivation uses a given one in one of forty items.
KINDS = "\n".join(
    [
        "<start> ::= <item>{2,3}",
        "<item> ::= <len> <kind>",
        "<len> ::= <digit>",
        "<kind> ::= " + " | ".join(f"<k{i}>" for i in range(40)),
    ]
    + [f"<k{i}> ::= '{chr(65 + i % 26)}{i:02d}' <digit>{{0,3}}" for i in range(40)]
    + [DIGIT, "where forall <i> in <item>: int(str(<i>.<len>)) == len(str(<i>.<kind>))"]
)

# Constraints written as calls: one assigns a field from its neighbour, one is a predicate.
ASSIGNED = rf"""
def width(t): return str(len(str(t.parent.children[2])))
def allowed(r): return str(r.children[0]) != 'c'

<start> ::= <rec>{{2,4}}
<rec> ::= <kind> <lp> <payload>
<kind> ::= 'a' | 'b' | 'c'
<lp> ::= <digit>
<payload> ::= <digit>{{0,9}}
{DIGIT}
where forall <lp> in <lp>: <lp> == width(<lp>)
where forall <rec> in <rec>: allowed(<rec>)
"""


# An expression grammar: the alternative with an operator leads back to <e> twice.
NESTED = rf"""
<start> ::= <e>
<e> ::= <n> | <e> <op> <e> | '(' <e> ')'
<op> ::= '+' | '*'
<n> ::= <digit>{{1,3}}
{DIGIT}
where forall <n> in <n>: int(str(<n>)) < 500
"""


# A voice is one of two literals with a name each; its pitch is found by that name.
NAMED = """
def pitch(start):
    return {'<alto>': '1', '<bajo>': '2'}[start.children[0].children[0].symbol.name()]

<start> ::= <voice> <pitch>
<voice> ::= <alto> | <bajo>
<alto> ::= 'A'
<bajo> ::= 'B'
<pitch> ::= '0' | '1' | '2' | '3'
where forall <s> in <start>: str(<s>.<pitch>) == pitch(<s>)
"""


def _spec(text):
    grammar, constraints = parse(text, use_cache=False, use_stdlib=False)
    assert grammar is not None
    return grammar, constraints, [c for c in constraints if isinstance(c, Constraint)]


def _segments(text):
    """The bodies of a SEGMENTS output, read as a parser would: a length, then that many."""
    bodies, at = [], 0
    while at < len(text):
        size = int(text[at])
        bodies.append(text[at + 1 : at + 1 + size])
        at += 1 + size
    assert at == len(text)
    return bodies


def test_graft_brings_an_alternative_into_a_valid_output():
    random.seed(2)
    grammar, constraints, hard = _spec(SEGMENTS)
    algorithm: Any = TablaoAlgorithm(grammar, constraints)
    seeds = [t for t in algorithm.sampler.generate(40) if "r" not in str(t)]
    assert seeds
    grafted = 0
    for seed in seeds:
        before = str(seed)
        tree = algorithm._grafted(seed, ("<body>", "<rich>"), algorithm.sampler.mender)
        assert str(seed) == before  # the output a graft starts from is left as it was
        if tree is None:
            continue
        grafted += 1
        assert ("<body>", "<rich>") in _profile(tree)[0]
        assert all(_meets(c, tree) for c in hard)
        bodies = _segments(str(tree))  # the length of the new body was repaired
        assert sum(body.startswith("r") for body in bodies) == 1
        assert len(bodies) == len(_segments(before))
    assert grafted


# The rich body may have two digits at most, and only a call says so.
BOUNDED = SEGMENTS.replace(
    "<start> ::=", "def short(r): return len(str(r)) <= 3\n\n<start> ::="
) + ("where forall <r> in <rich>: short(<r>)\n")


def test_graft_that_failed_is_tried_with_the_smallest_draw():
    """A rule that bounds the new part is often a call no repair sees into. A try in
    four of an edge grafts the smallest of the draws, which meets such a rule where a
    random draw seldom does."""
    random.seed(3)
    grammar, constraints, hard = _spec(BOUNDED)
    algorithm: Any = TablaoAlgorithm(grammar, constraints)
    edge = ("<body>", "<rich>")
    held = {}
    for fails in (0, 1, 2):
        algorithm._graft_fails[edge] = fails
        held[fails] = 0
        for _ in range(40):
            seed = next(iter(grammar.parse_forest("1p1p1p")))
            tree = algorithm._grafted(seed, edge, algorithm.sampler.mender)
            if tree is not None:
                assert all(_meets(c, tree) for c in hard)
                held[fails] += 1
    assert held[1] >= 36  # the smallest rich body has two digits
    assert held[0] < held[1] and held[2] < held[1]  # a random one has two to five


# The rich body is eight weights, and only a call says that they must be light.
LIGHT = (
    SEGMENTS.replace(
        "<rich> ::= 'r' <digit>{2,5}",
        "<rich> ::= 'r' <weights>\n<weights> ::= r'[0-9]{8}'",
    ).replace(
        "<start> ::=",
        "def light(r): return 0 < sum(int(d) for d in str(r)[1:]) <= 6\n\n<start> ::=",
    )
    + "where forall <r> in <rich>: light(<r>)\n"
)


def test_graft_that_failed_is_tried_with_low_values():
    """A rule over the values of a new part may hold only near the least ones, which a
    uniform draw never is (the code lengths of a JPEG Huffman table). A try in four draws
    each character of a field as the first of its class or one of the next three."""
    random.seed(6)
    grammar, constraints, hard = _spec(LIGHT)
    assert "<weights>" in LIGHT and "light(<r>)" in LIGHT
    algorithm: Any = TablaoAlgorithm(grammar, constraints)
    edge = ("<body>", "<rich>")
    held = {}
    for fails in (0, 1, 3):
        algorithm._graft_fails[edge] = fails
        held[fails] = 0
        for _ in range(40):
            seed = next(iter(grammar.parse_forest("1p1p1p")))
            tree = algorithm._grafted(seed, edge, algorithm.sampler.mender)
            if tree is not None:
                assert all(_meets(c, tree) for c in hard)
                held[fails] += 1
    assert held[3] >= 30  # low: two of eight weights are not 0, and those are 1 to 3
    assert held[0] <= 2 and held[1] <= 2  # 3,003 of 100 million draws are that light
    # Outside such a try the fields are drawn as ever.
    assert regex_sampler.choice is random.choice
    assert regex_sampler.randint is random.randint


def test_output_of_fandangos_algorithm_loses_the_marks_of_its_count_repair():
    """Fandango's count repair marks the parts around a repetition it emptied read-only,
    and an output of its algorithm keeps the marks: nothing built from it could change
    those parts. Its copy here is without them; what a generator made stays read-only."""
    random.seed(7)
    grammar, constraints, _ = _spec(SEGMENTS)
    algorithm: Any = TablaoAlgorithm(grammar, constraints)
    mender = algorithm.sampler.mender
    edge = ("<body>", "<rich>")
    seed = next(iter(grammar.parse_forest("1p1p1p")))
    assert _unlocked(seed, grammar) is seed  # no mark: the output itself
    for segment in seed.children:
        segment.set_all_read_only(True)
    assert all(algorithm._grafted(seed, edge, mender) is None for _ in range(10))
    free = _unlocked(seed, grammar)
    assert free is not seed and str(free) == str(seed)
    assert all(segment.read_only for segment in seed.children)  # left as it was
    assert any(algorithm._grafted(free, edge, mender) is not None for _ in range(10))

    grammar, _, _ = _spec(HIDDEN)
    tree = next(iter(grammar.parse_forest("PCA")))
    file = tree.children[0]
    blob = file.children[0].children[1]
    assert blob.symbol.name() == "<blob>" and grammar.is_use_generator(blob)
    for made in blob.children:
        made.set_all_read_only(True)
    assert _unlocked(tree, grammar) is tree  # a generator's output is no such mark
    file.read_only = file.children[0].read_only = True
    free = _unlocked(tree, grammar)
    file = free.children[0]
    assert not file.read_only and not file.children[0].read_only
    assert all(made.read_only for made in file.children[0].children[1].children)


def test_grafts_reach_the_alternatives_no_output_used():
    random.seed(5)
    grammar, constraints, hard = _spec(KINDS)
    # Without the classes' first round, which takes every kind before a graft is due.
    algorithm = TablaoAlgorithm(grammar, constraints, tablao_options={"rounds": 0})
    kinds, count = set(), 0
    for tree in algorithm.generate():
        assert all(_meets(c, tree) for c in hard)
        kinds |= {child for parent, child in _profile(tree)[0] if parent == "<kind>"}
        count += 1
        # The sources share the time, so the number of outputs it takes varies with the load.
        if len(kinds) == 40 or count == 1000:
            break
    assert len(kinds) == 40
    tried, put_out = algorithm.grafts
    assert 1 <= put_out <= tried


def test_rare_part_stays_within_reach_of_grafts():
    """A graft starts from an output that holds the parent of the edge it aims at. The
    latest output that holds a nonterminal is kept while an edge below it is unused,
    however many outputs without it follow."""
    grammar, constraints, _ = _spec(KINDS)
    algorithm: Any = TablaoAlgorithm(grammar, constraints)
    assert algorithm._graft_target() is None  # no output yet to start from

    def put_out(text):
        tree = next(iter(grammar.parse_forest(text)))
        edges = _profile(tree)[0]
        algorithm._keep_seed(tree, edges)
        algorithm._seen_edges |= edges
        return tree

    rare = put_out("3H073H07")  # two items of kind 7, without digits
    assert ("<k7>", "<digit>") not in algorithm._seen_edges
    # Thirty outputs of other kinds follow, each with a new edge: more than the latest
    # outputs and the latest with a new edge that are kept.
    for kind in range(8, 38):
        put_out(f"4{chr(65 + kind % 26)}{kind:02d}54{chr(65 + kind % 26)}{kind:02d}5")
    assert all(rare is not seed.tree for seed in [*algorithm._seeds, *algorithm._rare])
    assert algorithm._holder["<k7>"].tree is rare
    aimed = set()
    for _ in range(200):
        algorithm._graft_key = None
        edge, seed = algorithm._graft_target()
        aimed.add(edge)
        assert edge[0] in seed.names
        if edge == ("<k7>", "<digit>"):
            assert seed.tree is rare
    assert ("<k7>", "<digit>") in aimed

    # Once the edge is used and every use of the rule is taken (an aim starts from an
    # output that holds the rule of its goal), the output is kept no longer.
    algorithm._seen_edges.add(("<k7>", "<digit>"))
    algorithm._reached |= {goal for goal in algorithm._goals.all if goal[1] == "<k7>"}
    algorithm._graft_key = None
    algorithm._graft_target()
    assert "<k7>" not in algorithm._holder


def test_failed_graft_is_tried_again_soon_while_its_part_is_within_its_budget():
    """A part that holds in one graft of thirty is not reached by a handful of tries. A
    failed graft comes again `_GRAFT_WAIT` outputs later until the failed grafts of its
    new part have taken `_GRAFT_SECONDS`; from then on it waits three times longer after
    each failure, so a part no input can hold costs seconds and no more."""
    random.seed(4)
    # No rich body is that long: the edge to it cannot be used.
    grammar, constraints, _ = _spec(
        SEGMENTS + "where forall <r> in <rich>: len(str(<r>)) > 9\n"
    )
    algorithm = TablaoAlgorithm(grammar, constraints)
    edge = ("<body>", "<rich>")
    seed = next(iter(grammar.parse_forest("1p1p")))
    algorithm._keep_seed(seed, _profile(seed)[0])
    algorithm._seen_edges |= _profile(seed)[0]
    # Grafts alone: no option or iteration count is left for an aim.
    algorithm._reached |= algorithm._goals.all
    grafts = algorithm._graft_outputs()
    counted = 0
    for tries in (1, 2, 3):
        assert next(grafts) is None
        assert algorithm._graft_fails[edge] == tries
        # A graft whose repair took the new part out again counts for several tries.
        counted += _GRAFT_OUT_TRIES if algorithm._taken_out else 1
        assert algorithm._graft_tried["<rich>"] == counted
        assert algorithm._graft_due[edge] == algorithm._seeded + _GRAFT_WAIT
        assert next(grafts) is None  # not due: no try
        assert algorithm._graft_fails[edge] == tries
        algorithm._graft_due[edge] = algorithm._seeded
        algorithm._graft_key = None  # look for a target again at once
    assert 0 < algorithm._graft_took["<rich>"] < _GRAFT_SECONDS
    algorithm._graft_took["<rich>"] = _GRAFT_SECONDS
    assert next(grafts) is None
    assert algorithm._graft_due[edge] == algorithm._seeded + _GRAFT_WAIT**4


# A file's blob is made from a view no output shows: the source of the blob's generator. A
# rare file holds only with a rare view, which one draw of a view in 32 is. The decoder is a
# stand-in, as where the bytes alone do not say what they were made from.
HIDDEN = r"""
def enc(view): return str(view).upper()
def dec(blob): return 'c'
def kinds_agree(blob):
    view = blob.sources[0] if blob.sources else None
    if view is None:
        return True
    part = view.children[0]
    while part.symbol.name().startswith('<rung'):
        part = part.children[0]
    return (blob.parent.symbol.name() == '<rare_file>') == (part.symbol.name() == '<rare>')

<start> ::= <file>
<file> ::= <plain_file> | <rare_file>
<plain_file> ::= 'P' <blob>
<rare_file> ::= 'R' <blob>
<blob> ::= r'[A-Z]{1,3}' := enc(<view>)
<view> ::= <common> | <rung1> := dec(<blob>)
<rung1> ::= <common> | <rung2>
<rung2> ::= <common> | <rung3>
<rung3> ::= <common> | <rung4>
<rung4> ::= <common> | <rare>
<common> ::= 'c' r'[a-b]{0,2}'
<rare> ::= 'x' r'[a-b]{0,2}'
where forall <b> in <blob>: kinds_agree(<b>)
"""


def test_graft_aims_its_draw_at_a_part_only_a_source_holds():
    """A part may hold only with another one below it, in the source of a generator, that
    a draw seldom takes (a WOFF2 collection file needs a collection table block inside its
    compressed data). A try in four draws the new part from a grammar that takes every
    choice on the way to an unused edge below it, and the part keeps the source it was
    drawn with, where Fandango would decode one from its value."""
    random.seed(5)
    grammar, constraints, hard = _spec(HIDDEN)
    algorithm: Any = TablaoAlgorithm(grammar, constraints)
    edge = ("<file>", "<rare_file>")
    assert ("<rung4>", "<rare>") in algorithm._hidden_open
    assert not algorithm._hidden_open & algorithm._all_edges
    # As after outputs with common views of every depth: the rare view alone is unused.
    algorithm._hidden_open = {("<rung4>", "<rare>")}
    seeds = [
        next(iter(grammar.parse_forest(text))) for text in ("PC", "PCA", "PCAB", "PCB")
    ]
    held = {0: 0, 1: 0}
    for turn in range(40):
        for fails in held:
            algorithm._graft_fails[edge] = fails
            algorithm._graft_aimed.clear()
            algorithm._graft_came.clear()
            tree = algorithm._grafted(
                seeds[turn % len(seeds)], edge, algorithm.sampler.mender
            )
            if tree is None:
                continue
            held[fails] += 1
            assert str(tree).startswith("RX")
            assert all(_meets(c, tree) for c in hard)
            assert ("<rung4>", "<rare>") in _source_edges(tree)
    assert held[1] >= 36  # aimed
    assert held[0] <= 6  # as drawn: one view in 32 is rare
    # Each aim is taken a few times, then the tries go on without one.
    algorithm._graft_fails[edge] = 1
    algorithm._graft_aimed.clear()
    aims = [algorithm._graft_way(edge)[1] is not None for _ in range(5)]
    assert aims == [True, True, True, False, False]


def test_repeat_takes_no_place_a_new_shape_could_have():
    grammar, constraints, _ = _spec(SEGMENTS)
    algorithm = TablaoAlgorithm(grammar, constraints)
    algorithm._put, algorithm._ran, algorithm._fresh_at = 10, 50.0, 49.9
    algorithm._fresh_cost = 0.01
    assert algorithm._place_to_spare()  # no number of outputs was asked for
    algorithm.desired_solutions = 100
    assert (
        not algorithm._place_to_spare()
    )  # the 90 left are a second of new shapes away
    algorithm._fresh_cost = 100.0
    assert algorithm._place_to_spare()  # the number asked for is out of reach
    algorithm._fresh_cost, algorithm._fresh_at = 0.01, 10.0
    assert algorithm._place_to_spare()  # new shapes have stopped coming


def test_fuzz_tells_the_algorithm_the_number_asked_for():
    fandango = Fandango(KINDS, use_cache=False, use_stdlib=False)
    solutions = fandango.fuzz(desired_solutions=30, algorithm="tablao", random_seed=1)
    assert len(solutions) == 30
    assert fandango.fandango is not None
    assert fandango.fandango.desired_solutions == 30


def test_class_draws_keep_the_helpers_that_name_literals():
    grammar, constraints, hard = _spec(NAMED)
    random.seed(3)
    sampler = PartitionSampler(grammar, constraints)
    # Inference reads the choice between the helpers as a choice between their literals.
    assert sampler.inference.lifted_symbols == ["<voice>"]
    texts = set()
    for tree in sampler.generate(12):
        voice = tree.children[0]
        # The tree is a derivation of the grammar as written: a helper names the literal.
        assert [child.nonterminal.name() for child in voice.children] in (
            ["<alto>"],
            ["<bajo>"],
        )
        assert all(constraint.check(tree) for constraint in hard)
        texts.add(str(tree))
    # With the literal itself for a child the rule's function failed, the rule was passed
    # over, and a class of either voice with any pitch counted as feasible.
    assert texts == {"A1", "B2"}
    # A repair parses and draws with the same grammar.
    assert sampler.mender is not None
    mended = sampler.mender.mend(grammar.parse("A1"))
    assert [child.nonterminal.name() for child in mended.children[0].children] == [
        "<alto>"
    ]


def test_share_estimates_count_the_same_sample_inputs_again(monkeypatch):
    """A share estimate restores the random state it starts from, so the next estimate of
    the same grammar would fuzz the same inputs once more (PHP: 42 estimates, 6 different
    sets of inputs, more than half of its start-up). The inputs are kept instead."""
    grammar, _constraints, _hard = _spec(SEGMENTS)
    start, body = NonTerminal("<start>"), NonTerminal("<body>")
    fuzzed = []
    fuzz = grammar.fuzz

    def counted(*args, **kwargs):
        fuzzed.append(args)
        return fuzz(*args, **kwargs)

    monkeypatch.setattr(grammar, "fuzz", counted)
    random.seed(11)
    state = random.getstate()
    first = _repeated_shares(grammar, start, body)
    assert len(fuzzed) == _SHARE_SAMPLES
    # From the state the first estimate started from (the tests' type checks draw random
    # numbers of their own, so it is set again here), the inputs are counted, not drawn.
    random.setstate(state)
    assert _repeated_shares(grammar, start, body) == first
    assert len(fuzzed) == _SHARE_SAMPLES
    # From another state the inputs are other ones, and they are drawn.
    random.setstate(state)
    random.random()
    _repeated_shares(grammar, start, body)
    assert len(fuzzed) == 2 * _SHARE_SAMPLES


def test_search_gives_way_to_fresh_draws_and_back():
    grammar, constraints, _ = _spec(SEGMENTS)
    classes: Any = PartitionSampler(grammar, constraints)._classes
    solver: Any = classes[0].producer._residual_solver
    # The classes of a specification share the way they search.
    assert all(c.producer._residual_solver.mode is solver.mode for c in classes)
    assert solver.moves
    solver.note(False)
    assert solver.moves
    solver.note(False)
    assert not solver.moves  # two searches by moves failed, and none ever solved a draw
    solver.note(False)
    assert not solver.moves
    solver.note(False)
    assert solver.moves  # nor did two rounds of fresh draws: now full searches by moves
    solver.note(False)
    solver.note(False)
    assert not solver.moves
    for _ in range(7):
        solver.note(False)
    assert not solver.moves
    solver.note(False)
    assert solver.moves  # the second time fresh draws have eight rounds
    solver.note(True)
    solver.note(False)
    solver.note(False)
    assert solver.moves  # moves have solved a draw: a failed search does not end them


def test_first_searches_by_moves_are_short():
    grammar, constraints, _ = _spec(SEGMENTS)
    first: Any = (
        PartitionSampler(grammar, constraints)._classes[0].producer._residual_solver
    )
    mode = first.mode
    most = _local.DEFAULT_MAX_STEPS
    assert mode.steps(most) == most // _local._OPENING_SHARE
    mode.note(False)
    mode.note(False)
    assert not mode.moves and mode.steps(most) == most // _local._OPENING_SHARE
    for _ in range(_local._REDRAW_OPENING):
        mode.note(False)
    # Fresh draws solved nothing either: the searches by moves now get all their steps.
    assert mode.moves and mode.steps(most) == most
    # So do they once a search by moves has solved a draw.
    solved = _local.SearchMode()
    solved.note(True)
    assert solved.steps(most) == most and solved.steps(1) == 1
    assert _local.SearchMode().steps(1) == 1  # never none


def test_fresh_draws_solve_assigned_fields():
    random.seed(4)
    grammar, constraints, hard = _spec(ASSIGNED)
    producer: Any = PartitionSampler(grammar, constraints)._classes[0].producer
    producer._residual_solver.mode.moves = False
    valid = 0
    for _ in range(10):
        tree = producer.produce_one()
        assert not getattr(tree, "unsolved", False)
        if not all(_meets(c, tree) for c in hard):
            continue  # one of two equal lengths is wrong: see the test below
        valid += 1
        text = str(tree)
        assert "c" not in text
        at = 0
        while at < len(text):  # a kind, the payload's length, the payload
            assert text[at] in "ab"
            at += 2 + int(text[at + 1])
        assert at == len(text)
    assert valid >= 8


def test_equal_fields_are_checked_each_in_its_place():
    grammar, constraints, hard = _spec(ASSIGNED)
    length = hard[0]
    # Two records announce five digits; the second holds none.
    tree = next(iter(grammar.parse_forest("a512345a5")))
    length.clear_cache()
    assert length.check(tree)  # Fandango evaluates the second length as the first
    assert not _meets(length, tree)
    for text in ("a512345a0", "a512345b512345", "a0b0"):
        tree = next(iter(grammar.parse_forest(text)))
        assert all(_meets(c, tree) for c in hard)


def test_grown_class_of_a_recursive_alternative_ends():
    random.seed(1)
    grammar, constraints, hard = _spec(NESTED)
    # Fixed alone, the alternative has no derivation that ends.
    assert NonTerminal("<e>") in ending(grammar)
    assert NonTerminal("<e>") not in ending(specialize(grammar, NonTerminal("<e>"), 1))
    sampler = PartitionSampler(grammar, constraints)
    classes = sampler.num_classes
    unused = ("<e>", "<op>")
    assert sampler.grow_toward(_reachable_edges(grammar, "<start>") - {unused}) == 1
    producer = sampler._classes[classes].producer
    reached = 0
    for _ in range(12):
        tree = producer.produce_one()
        assert all(_meets(c, tree) for c in hard)
        reached += unused in _profile(tree)[0]
    assert reached >= 3


# A total length covers every item: a copy with one item more or fewer misses it.
TOTAL = rf"""
<start> ::= <total> <item>{{1,6}}
<total> ::= <digit> <digit>
<item> ::= <short> | <long>
<short> ::= 'a'
<long> ::= 'b' <digit>{{1,3}}
{DIGIT}
where int(str(<total>)) == len(str(<start>)) - 2
"""


def test_copies_are_repaired_where_a_length_covers_them(monkeypatch):
    # A move is chosen by the seconds it takes. With the machine's clock, about one run in a
    # hundred took other moves; every reading of this one is 0.1 ms after the last.
    ticks = itertools.count()
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks) / 10_000)
    random.seed(6)
    grammar, constraints, hard = _spec(TOTAL)
    algorithm = TablaoAlgorithm(
        grammar, constraints, tablao_options={"portfolio": True}
    )
    count = 0
    for tree in algorithm.generate():
        text = str(tree)
        assert all(_meets(c, tree) for c in hard)
        assert int(text[:2]) == len(text) - 2
        count += 1
        if count == 150:
            break
    plain = sum(algorithm._moves[name][0] for name in ("redraw", "splice", "resize"))
    mended = sum(
        algorithm._moves[name + " mended"][0] for name in ("redraw", "splice", "resize")
    )
    assert mended > plain


# A document of rows; a note or a mark is a part that few documents hold.
PARTS = rf"""
<start> ::= <doc>
<doc> ::= <head> <note>* <row>{{3}} <tail>? | <head> <mark> <row>{{3}}
<head> ::= <digit>{{6}}
<note> ::= 'n' <digit>
<mark> ::= 'm'
<row> ::= 'r' <digit>{{4}}
<tail> ::= 't' <digit>{{3}}
{DIGIT}
where forall <r> in <row>: int(str(<r>)[1:]) > 100
"""


def test_graft_keeps_the_parts_the_output_had():
    random.seed(3)
    grammar, constraints, hard = _spec(PARTS)
    algorithm: Any = TablaoAlgorithm(grammar, constraints)
    before = "271828r3141r5926r5358"  # a head and three rows: no note, mark or tail
    seed = next(iter(grammar.parse_forest(before)))
    assert all(_meets(c, seed) for c in hard)
    for child, letter in (("<note>", "n"), ("<mark>", "m"), ("<tail>", "t")):
        tree = algorithm._grafted(seed, ("<doc>", child), algorithm.sampler.mender)
        assert tree is not None and all(_meets(c, tree) for c in hard)
        text = str(tree)
        # The head and the rows are the seed's; of the parts it lacked, only the one aimed at came.
        assert text[:6] == before[:6]
        assert [part[:4] for part in text.split("r")[1:]] == before.split("r")[1:]
        assert sorted(set("nmt") & set(text)) == [letter]
        assert text.count(letter) == 1
    assert str(seed) == before


# A size that covers an optional tag, which a helper reads back from its own node.
SIZED = rf"""
def same(t): return t.to_bytes().decode()
def two(n): return "%02d" % n

<start> ::= <doc>
<doc> ::= <size> <body> <tag>?
<size> ::= <digit> <digit>
<tag> ::= 't' <digit>
<body> ::= 'b' <digit>{{1,5}}
{DIGIT}
where <tag> == same(<tag>)
where <size> == two(len(str(<doc>)))
"""


def test_fields_are_computed_again_after_a_part_left_the_tree():
    grammar, constraints, hard = _spec(SIZED)
    producer = PartitionSampler(grammar, constraints)._classes[0].producer
    # A repair took the tag out; its value and the size were recorded while it was there.
    tree = next(iter(producer._grammar.parse_forest("99b123")))
    context = GenerationContext(
        producer._grammar, tree, live_sources=producer._plan.live_sources
    )
    context.record("<tag>", "t7")
    context.record("<size>", "99")
    producer._after_search(context)
    # The helper of the absent tag raised, and the size after it was left as it was.
    assert "<tag>" not in context.resolved
    assert str(context.tree) == "06b123"
    assert all(_meets(c, context.tree) for c in hard)


# Two choices, twelve classes.
PAIRS = """
<start> ::= <a> <b> <n>
<a> ::= 'x' | 'y' | 'z'
<b> ::= 'p' | 'q' | 'r' | 's'
<n> ::= '1' | '2' | '3' | '4' | '5' | '6' | '7' | '8' | '9'
where int(str(<n>)) > 2
"""


def test_draw_that_cannot_be_built_is_a_turn():
    random.seed(1)
    grammar, constraints, hard = _spec(PAIRS)
    sampler: Any = PartitionSampler(grammar, constraints)
    first = sampler._select()
    build = sampler._best_candidate

    def candidate(class_):
        if class_ is first:
            raise FandangoGeneratorError("no such value", "<a>")
        return build(class_)

    sampler._best_candidate = candidate
    tree = sampler.step()  # the next class has the step's output
    assert all(_meets(c, tree) for c in hard)
    assert first.visits == 1
    assert sampler._select() is not first


def test_classes_sharing_a_choice_retire_together():
    grammar, constraints, _ = _spec(PAIRS)
    unproven = object()

    def missing(sampler, misses):
        """The sampler's classes of the first value of <a>, each with `misses` misses."""
        sharing = [c for c in sampler._classes if ("<a>", 0) in sampler._choices[id(c)]]
        for class_, count in zip(sharing, misses, strict=True):
            class_.unproven, class_.misses = unproven, count
        return sharing

    sampler: Any = PartitionSampler(grammar, constraints)
    assert sampler.num_classes == 12 and not sampler.spent
    sharing = missing(sampler, [6, 6, 6, 6])
    sampler._missed(sharing[0])
    # Four classes with a miss each, 24 between them, and the other classes hold.
    assert all(c.exhausted(sampler._patience) for c in sharing)
    assert sum(c.exhausted(sampler._patience) for c in sampler._classes) == 4
    assert sharing[0].due > sampler._steps  # it would have waited for its next turn

    sampler = PartitionSampler(grammar, constraints)
    sharing = missing(sampler, [7, 7, 7, 0])
    sampler._missed(sharing[0])
    assert not any(
        c.exhausted(sampler._patience) for c in sharing
    )  # one has not had a turn

    sampler = PartitionSampler(grammar, constraints)
    for class_ in sampler._classes:
        class_.unproven = unproven
    sharing = missing(sampler, [6, 6, 6, 6])
    sampler._missed(sharing[0])
    assert not any(
        c.exhausted(sampler._patience) for c in sharing
    )  # no class holds at all


def test_first_searches_of_a_class_are_short_until_a_step_has_yielded():
    """Until an output tells how long a search that succeeds takes, a class no trial showed
    feasible gets a few seconds, then more at each try, then a whole step, then a third."""
    grammar, constraints, _ = _spec(PAIRS)
    sampler: Any = PartitionSampler(grammar, constraints)
    class_ = sampler._classes[0]
    assert not sampler.typical_step and not class_.grown
    given = []
    for misses in range(6):
        class_.misses = misses
        given.append(sampler._search_seconds(class_, 30.0))
    assert given == [*_FIRST_TRIES, 30.0, 10.0, 10.0]
    assert sampler._search_seconds(class_, 3.0) == 1.0  # never more than is left
    class_.misses, class_.grown = 0, True
    assert sampler._search_seconds(class_, 30.0) == 10.0  # a guessed class: a third
    sampler.typical_step = 0.5
    assert (
        sampler._search_seconds(class_, 30.0) == 2.0
    )  # three steps that yield, or the floor
    sampler.typical_step = 4.0
    assert sampler._search_seconds(class_, 30.0) == 12.0

    # A step gives each class it tries its own time, not what the one before left.
    sampler = PartitionSampler(grammar, constraints)
    for each in sampler._classes:
        each.unproven = object()
    times = []

    def candidate(tried):
        deadline = _local.DEADLINE[0]
        assert deadline is not None
        times.append(deadline - time.monotonic())
        raise FandangoGeneratorError("no such value", "<a>")

    sampler._best_candidate = candidate
    _local.DEADLINE[0] = time.monotonic() + 30.0
    try:
        with pytest.raises(FandangoGeneratorError):
            sampler.step()
    finally:
        _local.DEADLINE[0] = None
    assert len(times) > 1 and all(abs(t - _FIRST_TRIES[0]) < 0.5 for t in times)


def test_fitness_caches_are_bound_by_the_trees_they_keep():
    grammar, constraints, hard = _spec(SEGMENTS)
    length = hard[0]
    shrink_caches(constraints)
    assert isinstance(length.cache, FitnessCache)
    kept = length.cache
    shrink_caches(constraints)
    assert length.cache is kept  # a cache that is bounded keeps its entries

    # A fitness that failed keeps the tree of the node it failed on: 7 nodes here.
    failed = []
    for text in ("9p9p", "8p8p", "7p7p", "6p6p"):
        tree = next(iter(grammar.parse_forest(text)))
        fitness = length.fitness(tree)
        assert not fitness.success and kept_nodes(fitness) == tree.size()
        failed.append((hash(tree), fitness, tree.size()))
    size = failed[0][2]
    cache = FitnessCache(entries=8, nodes=2 * size)
    for key, fitness, _ in failed:
        cache[key] = fitness
    assert list(cache) == [
        key for key, _, _ in failed[-2:]
    ]  # two trees' worth of nodes
    cache = FitnessCache(entries=8, nodes=size - 1)
    cache[failed[0][0]] = failed[0][1]
    assert not cache  # larger than the cache: not kept, and no error
    passed = length.fitness(next(iter(grammar.parse_forest("1p1p"))))
    assert passed.success and kept_nodes(passed) == 1
    cache = FitnessCache(entries=3, nodes=1000)
    for key in range(5):
        cache[key] = passed
    assert list(cache) == [2, 3, 4]

    # The constraints inference makes for a class's plan are bounded as well.
    sampler = PartitionSampler(grammar, constraints)
    for class_ in sampler._classes:
        plan = class_.producer._plan
        for constraint in [
            *plan.constraints,
            *(c for field in plan.field_classes.values() for c in field.constraints),
        ]:
            assert isinstance(constraint.cache, FitnessCache)


def test_collector_keeps_a_slower_pace_while_outputs_are_made():
    """A candidate is a cycle and takes far more than Python's 700 allocations to build:
    while a generator of outputs is open the youngest generation is collected every `YOUNG`
    allocations, and at the pace found once the last one has closed."""
    grammar, constraints, _ = _spec(SEGMENTS)
    found = gc.get_threshold()
    assert 0 < found[0] < YOUNG
    algorithm = TablaoAlgorithm(grammar, constraints, random_seed=1)
    assert gc.get_threshold() == found  # the constructor has put it back
    first, second = algorithm.generate(), algorithm.generate()
    assert gc.get_threshold() == found  # nothing asked for yet
    next(first)
    assert gc.get_threshold() == (YOUNG, *found[1:])
    next(second)
    first.close()
    assert gc.get_threshold() == (YOUNG, *found[1:])  # the second is still open
    second.close()
    assert gc.get_threshold() == found

    # A pace that is slower already stays, and so does one set inside the block.
    try:
        gc.set_threshold(2 * YOUNG, *found[1:])
        with paced():
            assert gc.get_threshold()[0] == 2 * YOUNG
        assert gc.get_threshold()[0] == 2 * YOUNG
        gc.set_threshold(*found)
        with paced():
            gc.set_threshold(5000, *found[1:])
        assert gc.get_threshold()[0] == 5000
    finally:
        gc.set_threshold(*found)


def test_graph_says_what_each_symbol_derives():
    grammar, _, _ = _spec(NESTED)
    names = lambda symbols: {s.name() for s in symbols}  # noqa: E731
    found = graph(grammar)
    assert graph(grammar) is found  # worked out once per grammar
    assert names(found.reach(NonTerminal("<e>"))) == {"<e>", "<op>", "<n>", "<digit>"}
    assert names(found.reach(NonTerminal("<n>"))) == {"<n>", "<digit>"}
    assert names(found.reach(NonTerminal("<op>"))) == {"<op>"}
    assert names(found.reach(NonTerminal("<start>"))) == {
        "<start>",
        "<e>",
        "<op>",
        "<n>",
        "<digit>",
    }
    assert found.reach(NonTerminal("<absent>")) == frozenset()
    assert found.names(NonTerminal("<absent>")) == {"<absent>"}
    # <e> leads back to itself: an input can hold any number of it and of what it derives.
    assert names(_unbounded(grammar)) == {"<e>", "<op>", "<n>", "<digit>"}


def test_inference_without_trials_draws_from_no_class(monkeypatch):
    grammar, constraints, _ = _spec(PAIRS)
    drawn, _report = infer_partition(grammar, constraints, local_search=True)
    assert len(drawn) == 12 and all(c.proven for c in drawn)

    def draw(self):
        raise AssertionError("a trial draw")

    monkeypatch.setattr(Producer, "produce_one", draw)
    classes, report = infer_partition(
        grammar, constraints, local_search=True, trials=False
    )
    # The same classes, none of them shown to have a member yet.
    assert [c.label for c in classes] == [c.label for c in drawn]
    assert not any(c.proven for c in classes)
    assert report.trial_draws == 0 and report.unproven == [c.label for c in classes]


def test_class_without_trials_is_proven_by_its_first_output():
    random.seed(1)
    grammar, constraints, hard = _spec(PAIRS)
    sampler: Any = PartitionSampler(grammar, constraints, use_trials=False)
    assert all(c.unproven is not None for c in sampler._classes)
    tree = sampler.step()
    assert all(_meets(c, tree) for c in hard)
    proven = [c for c in sampler._classes if c.unproven is None]
    assert proven == [sampler._classes[sampler.last_class]]
    for _ in range(11):
        sampler.step()
    assert all(
        c.unproven is None for c in sampler._classes
    )  # each class by its own output


def test_first_tries_of_a_class_without_trials_are_as_short_as_a_trial(monkeypatch):
    random.seed(1)
    grammar, constraints, _ = _spec(PAIRS)
    # Where a draw is expensive: a cheap one leaves the class a choice (below).
    sampler: Any = PartitionSampler(grammar, constraints, use_trials=False)
    from fandango.evolution.algorithm.tablao import sampler as module

    monkeypatch.setattr(module, "_ART_CHEAP_NODES", 0)
    class_ = sampler._classes[0]
    produce = class_.producer.produce_one
    drawn: Any = []

    def counted():
        drawn.append(produce())
        return drawn[-1]

    class_.producer.produce_one = counted
    # The first member drawn is the try's candidate.
    tree, *_rest = sampler._best_candidate(class_)
    assert len(drawn) == 1 and tree is drawn[0]
    # A class whose draws all miss: a few draws, more at each try, then a step's own.
    class_.member = lambda tree: False
    for misses, few in enumerate(_FIRST_DRAWS):
        del drawn[:]
        class_.misses = misses
        sampler._best_candidate(class_)
        assert len(drawn) == few
    monkeypatch.undo()
    del drawn[:]
    class_.misses = len(_FIRST_DRAWS)
    sampler._best_candidate(class_)
    assert len(drawn) >= sampler._max_candidates
    # With trials, a class they left unproven draws as a proven one from its first try.
    trialled: Any = PartitionSampler(grammar, constraints)
    other = trialled._classes[0]
    other.unproven, other.member = object(), lambda tree: False
    produce_other = other.producer.produce_one
    del drawn[:]
    other.producer.produce_one = lambda: drawn.append(produce_other()) or drawn[-1]
    trialled._best_candidate(other)
    assert len(drawn) >= trialled._max_candidates
    # Where a draw is cheap, the first try chooses among as many members as a proven class.
    cheap: Any = PartitionSampler(grammar, constraints, use_trials=False)
    class_ = cheap._classes[0]
    assert class_.unproven is not None
    produce_cheap = class_.producer.produce_one
    del drawn[:]
    class_.producer.produce_one = lambda: drawn.append(produce_cheap()) or drawn[-1]
    tree, *_rest = cheap._best_candidate(class_)
    assert len(drawn) == cheap._art_candidates and any(tree is d for d in drawn)


def test_algorithm_asks_for_no_trials_beside_its_other_sources(monkeypatch):
    grammar, constraints, _ = _spec(PAIRS)
    monkeypatch.setenv("TABLAO_EXTRAS", "1")
    monkeypatch.delenv("TABLAO_TRIALS", raising=False)
    monkeypatch.delenv("TABLAO_ALONE", raising=False)
    mixed = TablaoAlgorithm(grammar, constraints)
    assert all(c.unproven is not None for c in mixed.sampler._classes)
    alone = TablaoAlgorithm(grammar, constraints, tablao_options={"portfolio": False})
    assert all(c.unproven is None for c in alone.sampler._classes)
    monkeypatch.setenv("TABLAO_TRIALS", "1")
    trialled = TablaoAlgorithm(grammar, constraints)
    assert all(c.unproven is None for c in trialled.sampler._classes)


def test_sampler_step_gets_a_share_of_the_seconds_run():
    random.seed(1)
    grammar, constraints, _ = _spec(PAIRS)
    algorithm: Any = TablaoAlgorithm(
        grammar, constraints, tablao_options={"portfolio": True}
    )
    step = algorithm._sampler.step
    given: Any = []

    def timed():
        deadline = _local.DEADLINE[0]
        assert deadline is not None
        given.append(deadline - time.monotonic())
        return step()

    algorithm._sampler.step = timed
    outputs = algorithm._partition_outputs()
    for ran in (0.0, 40.0, 1000.0):
        algorithm._ran = ran
        assert next(outputs) is not None
    assert _local.DEADLINE[0] is None
    # At least a few seconds, a quarter of the run so far, and never more than the cap.
    assert [round(seconds, 1) for seconds in given] == [
        _STEP_LEAST,
        _STEP_SHARE * 40.0,
        _STEP_CAP,
    ]
    # On its own the sampler's steps have no limit.
    alone: Any = TablaoAlgorithm(
        grammar, constraints, tablao_options={"portfolio": False}
    )
    alone._sampler.step = lambda: given.append(_local.DEADLINE[0]) or step()
    next(alone._partition_outputs())
    assert given[-1] is None


def test_ambiguity_is_parsed_with_the_rules_below_the_symbol():
    grammar, _, _ = _spec(NESTED)
    n = NonTerminal("<n>")
    part = _below(grammar, n)
    assert {s.name() for s in part.rules} == {"<n>", "<digit>"}
    assert part.rules[n] is grammar.rules[n]  # the grammar's own rules, not copies
    assert str(part.parse("42", start=n)) == "42" and part.parse("4+2", start=n) is None
    # Two alternatives that derive the same values are told as before, and two that do not.
    same, _, _ = _spec(
        "<start> ::= <v>\n<v> ::= <a> | <b>\n<a> ::= 'x' | 'y'\n<b> ::= 'y' | 'x'"
    )
    apart, _, _ = _spec("<start> ::= <v>\n<v> ::= <a> | <b>\n<a> ::= 'x'\n<b> ::= 'y'")
    v = NonTerminal("<v>")
    random.seed(1)
    assert _ambiguous([specialize(same, v, 0), specialize(same, v, 1)], v)
    assert not _ambiguous([specialize(apart, v, 0), specialize(apart, v, 1)], v)


def test_ambiguity_draws_no_value_that_never_ends():
    """A draw of `<item>` as `'2' <item> <item>` alone ran until the recursion limit, which
    takes minutes where the limit is high."""
    grammar, _, _ = _spec(ROUNDS)
    item = NonTerminal("<item>")
    parts = [specialize(grammar, item, i) for i in range(3)]
    assert [_completes(part, item) for part in parts] == [True, False, False]
    assert _completes(grammar, item) and _completes(grammar, NonTerminal("<start>"))
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(100_000)
    try:
        started = time.perf_counter()
        assert not _ambiguous(parts, item)
        assert time.perf_counter() - started < 20
    finally:
        sys.setrecursionlimit(limit)


def test_occurrences_are_worked_out_once_per_grammar():
    grammar, _, _ = _spec(SEGMENTS)
    start = NonTerminal("<start>")
    least = _min_occurrences(grammar, start)
    assert least[NonTerminal("<seg>")] == 2.0 and least[start] == 1.0
    assert NonTerminal("<rich>") not in least  # a segment need not be rich
    most = _most(grammar, start)
    assert most[NonTerminal("<seg>")] == 4.0 and most[NonTerminal("<rich>")] == 4.0
    assert _most(grammar, start) is most
    # What a caller does to its answer is not kept.
    least.clear()
    assert _min_occurrences(grammar, start)[NonTerminal("<seg>")] == 2.0
    assert _singletons(grammar, start) == {start}
    # Another grammar has its own.
    other = specialize(grammar, NonTerminal("<body>"), 0)
    assert NonTerminal("<rich>") not in _most(other, start)
    assert _most(grammar, start)[NonTerminal("<rich>")] == 4.0


def test_ablations_leave_out_one_piece_each(monkeypatch):
    grammar, constraints, hard = _spec(PAIRS)
    monkeypatch.setenv("TABLAO_EXTRAS", "1")
    for name in (
        "TABLAO_ALONE",
        "TABLAO_NO_GRAFT",
        "TABLAO_NO_PARTITION",
        "TABLAO_NO_GENETIC",
        "TABLAO_NO_ORDER",
        "TABLAO_ROUNDS",
        "TABLAO_VARIANTS",
        "TABLAO_RENEW",
        "TABLAO_RELAY",
        "TABLAO_RECOUNT",
        "TABLAO_COUNTS",
    ):
        monkeypatch.delenv(name, raising=False)

    def first(env, outputs=6):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        random.seed(3)
        algorithm = TablaoAlgorithm(grammar, constraints)
        made = algorithm.generate()
        trees = [next(made) for _ in range(outputs)]
        made.close()
        for name in env:
            monkeypatch.delenv(name)
        assert all(all(_meets(c, tree) for c in hard) for tree in trees)
        return algorithm

    assert first({}).kinds == ["partition", "genetic", "graft"]
    assert first({"TABLAO_NO_PARTITION": "1"}).kinds == ["genetic", "graft"]
    assert first({"TABLAO_NO_GENETIC": "1"}).kinds == ["partition", "graft"]
    assert first({"TABLAO_NO_GRAFT": "1"}).kinds == ["partition", "genetic"]
    # On its own the sampler keeps its source whatever the other switches say.
    assert first({"TABLAO_ALONE": "1", "TABLAO_NO_PARTITION": "1"}).kinds == [
        "partition"
    ]
    assert first({"TABLAO_VARIANTS": "0"})._variants_per_output == 0
    assert (
        first({})._renew == "" and first({"TABLAO_RENEW": "seeded"})._renew == "seeded"
    )
    assert not first({})._relay and first({"TABLAO_RELAY": "1"})._relay
    assert not first({})._recounting and first({"TABLAO_RECOUNT": "1"})._recounting
    assert not first({})._counting and first({"TABLAO_COUNTS": "1"})._counting

    # Without the order, the outputs asked for go out as they are made.
    monkeypatch.setenv("TABLAO_NO_ORDER", "1")
    algorithm: Any = TablaoAlgorithm(grammar, constraints)
    algorithm.desired_solutions = 3

    def ordered(*_args, **_kwargs):
        raise AssertionError("ordered")

    algorithm._ordered = ordered
    made = algorithm.generate()
    assert all(next(made) is not None for _ in range(3))
    made.close()


def test_new_population_is_due_once_outputs_brought_nothing_as_long_as_it_took():
    grammar, constraints, _hard = _spec(SEGMENTS)
    algorithm = TablaoAlgorithm(grammar, constraints, tablao_options={"renew": "fresh"})
    assert not algorithm._renew_due()  # no output of its population yet
    algorithm._genetic_built = 2.0
    algorithm._genetic_dry = _RENEW_LEAST - 1
    assert not algorithm._renew_due()
    algorithm._genetic_dry = _RENEW_LEAST
    assert algorithm._renew_due()
    algorithm._genetic_built = (
        3 * _RENEW_LEAST
    )  # a population that took longer to build
    assert not algorithm._renew_due()
    algorithm._genetic_dry = 3 * _RENEW_LEAST
    assert algorithm._renew_due()
    off = TablaoAlgorithm(grammar, constraints)
    off._genetic_built, off._genetic_dry = 0.0, 1e9
    assert not off._renew_due()
    with pytest.raises(ValueError):
        TablaoAlgorithm(grammar, constraints, tablao_options={"renew": "often"})


def test_fandangos_algorithm_starts_over_from_a_new_population(monkeypatch):
    from fandango.evolution.algorithm import simple

    grammar, constraints, hard = _spec(SEGMENTS)
    populations = []

    class Recorded(simple.SimpleGeneticAlgorithm):
        def __init__(self, *args, initial_population=None, **kwargs):
            populations.append(initial_population)
            super().__init__(  # type: ignore[misc]
                *args, initial_population=initial_population, **kwargs
            )

    monkeypatch.setattr(simple, "SimpleGeneticAlgorithm", Recorded)
    for renew in ("", "fresh", "seeded"):
        populations.clear()
        random.seed(9)
        algorithm = TablaoAlgorithm(
            grammar, constraints, tablao_options={"renew": renew}
        )
        made = algorithm.generate()
        trees = [next(made) for _ in range(20)]
        # As if its outputs had brought nothing for long: at its next turn it starts over.
        algorithm._genetic_built, algorithm._genetic_dry = 0.0, 1e9
        for _ in range(300):
            trees.append(next(made))
            if algorithm.renewals:
                break
        trees += [next(made) for _ in range(20)]
        made.close()
        assert all(all(_meets(c, tree) for c in hard) for tree in trees)
        if not renew:
            assert algorithm.renewals == 0 and populations == [None]
            continue
        assert algorithm.renewals >= 1 and populations[0] is None
        if renew == "fresh":
            assert populations[1] is None
            continue
        # Half a population at most, copies of outputs of the run that meet the constraints.
        seeds = populations[1]
        assert 1 <= len(seeds) <= 50
        assert all(all(_meets(c, seed) for c in hard) for seed in seeds)
        assert not {id(seed) for seed in seeds} & {id(tree) for tree in trees}
        assert {str(seed) for seed in seeds} <= {str(tree) for tree in trees}


def test_copies_wait_while_the_sources_find_options(monkeypatch):
    from fandango.evolution.algorithm.tablao import sampler as module

    monkeypatch.setattr(module, "_MOVE_RETRY", 0.0)
    grammar, constraints, hard = _spec(SEGMENTS)

    def tried(algorithm, moves):
        return sum(algorithm._moves[name][1] for name in moves)

    # Whether the moves find a copy of one output depends on the draws: about one output of
    # plain segments in five yields none. The first seed whose output yields copies is kept.
    for seed in range(11, 16):
        random.seed(seed)
        algorithm = TablaoAlgorithm(
            grammar, constraints, tablao_options={"relay": True}
        )
        made = algorithm.generate()
        tree = next(made)
        made.close()
        moves = [name for name in algorithm._moves if name != "values"]
        algorithm._waited = 0.0
        # A move that has not been tried costs nothing and gets a try. Each tried once, in
        # a hundredth of a second, without finding an option: while an option costs less
        # through a new output of a source, no move is tried.
        for name in moves:
            algorithm._moves[name] = [0.0, 1.0, 0.01, 0.0]
        algorithm._goal_cost = 0.01
        before = tried(algorithm, moves)
        list(algorithm._variants(tree, time.monotonic() + 5))
        assert tried(algorithm, moves) == before
        # The sources have stopped finding options: the moves take over.
        algorithm._goal_cost = math.inf
        copies = list(algorithm._variants(tree, time.monotonic() + 5))
        assert tried(algorithm, moves) > before
        if copies:
            break
    assert copies
    assert all(all(_meets(c, copy[0]) for c in hard) for copy in copies)
    # A move's cost of an option: its seconds over what it found, half of one at least.
    algorithm._moves["redraw"][2:] = [2.0, 0.0]
    assert algorithm._move_goal_cost("redraw") == 4.0
    algorithm._moves["redraw"][3] = 4.0
    assert algorithm._move_goal_cost("redraw") == 0.5


# A count read from a field that a constraint also names.
COUNTED = r"""
<start> ::= <n> <items> <tag>
<n> ::= rb'[\x00-\x03]'
<items> ::= <item>{bytes(<n>)[0]}
<item> ::= b'x'
<tag> ::= rb'[\x00-\x09]'
where bytes(<tag>)[0] == bytes(<n>)[0] + 1
"""


def test_copies_set_the_fields_constraints_name(monkeypatch):
    from fandango.evolution.algorithm.tablao import sampler as module

    grammar, constraints, hard = _spec(COUNTED)
    random.seed(5)
    algorithm = TablaoAlgorithm(grammar, constraints, tablao_options={"recount": True})
    made = algorithm.generate()
    tree = next(made)
    made.close()
    pool = [node for node in module._subtrees(tree) if algorithm._settable(node)]
    # The field the count is read from and the field the constraint works out from it
    # (and the elements, which the count names).
    assert {node.nonterminal.name() for node in pool} <= {"<n>", "<tag>", "<item>"}
    assert {"<n>", "<tag>"} <= {node.nonterminal.name() for node in pool}
    counts: set[int] = set()
    for _ in range(60):
        copy = algorithm._mended(algorithm._recount(tree, pool))
        if copy is None or not algorithm._passes(copy):
            continue
        assert all(_meets(c, copy) for c in hard)
        counts.add(
            sum(
                1
                for node in module._subtrees(copy)
                if node.symbol.is_non_terminal and node.nonterminal.name() == "<item>"
            )
        )
    # A redraw leaves both fields as they are; a repair after setting one gives the
    # repetition other counts.
    assert len(counts) >= 3
    tries = algorithm._recounted
    assert sum(t for t, _ in tries.values()) == 60
    # Numbers with few set places, as long as the field, in its byte order.
    for old in (b"\x00\x00\x00\x05", b"\x05\x00", b"\x07", bytes(12)):
        assert all(len(module._count_value(old)) == len(old) for _ in range(50))
    monkeypatch.setattr(module.random, "random", lambda: 0.45)
    assert module._count_value(b"\x00\x05") == b"\x00\x00"


# A count read from a field of four bits, as in PCAP: the field has no bytes of its own.
BITS_NAMED = r"""
<start> ::= <head> <items>
<head> ::= <hi> <lo>
<hi> ::= 0 0 0 0 | 0 0 0 1 | 0 0 1 0 | 0 0 1 1
<lo> ::= 0 0 0 0 | 0 0 0 1
<items> ::= <item>{int(<hi>)}
<item> ::= b'x'
"""


def test_copies_set_fields_of_bits():
    from fandango.evolution.algorithm.tablao import sampler as module

    grammar, constraints, hard = _spec(BITS_NAMED)
    random.seed(3)
    algorithm = TablaoAlgorithm(grammar, constraints, tablao_options={"recount": True})
    made = algorithm.generate()
    tree = next(made)
    made.close()
    pool = [node for node in module._subtrees(tree) if algorithm._settable(node)]
    assert "<hi>" in {node.nonterminal.name() for node in pool}
    # Copies of the tree: the field of bits is set and the tree mended, never an error.
    kept = 0
    for _ in range(30):
        copy = algorithm._mended(algorithm._recount(tree, pool))
        if copy is not None and algorithm._passes(copy):
            assert all(_meets(c, copy) for c in hard)
            kept += 1
    assert kept
    assert list(algorithm._variants(tree, time.monotonic() + 5)) is not None


def test_copies_aim_at_the_computed_counts_no_output_took(monkeypatch):

    grammar, constraints, hard = _spec(COUNTED)
    copied = 0
    # A repair may set the count back (here it can work <n> out from <tag>): about half of
    # the copies hold, whatever the seed.
    for seed in range(12):
        random.seed(seed)
        algorithm = TablaoAlgorithm(
            grammar, constraints, tablao_options={"counts": True}
        )
        made = algorithm.generate()
        tree = next(made)
        made.close()
        due = algorithm._counts_due(tree, set())
        assert due and all(goal[:2] == ("r", "<items>") for goal in due)
        taken = algorithm._goals.of(tree)
        for goal in due:
            if goal in taken:
                continue
            copy = algorithm._counted_copy(tree, [goal])
            if copy is not None:
                copied += 1
                assert goal in algorithm._goals.of(copy)
                assert all(_meets(c, copy) for c in hard)
            else:
                assert algorithm._count_fails[goal] >= 1
    assert copied
    # What outputs took is not due, nor what no value of the field gives after one try.
    assert algorithm._counts_due(tree, set(due)) == []
    goal = due[0]

    def unread(self, tree, goal, mender):
        self._aim_miss = "unread"

    monkeypatch.setattr(TablaoAlgorithm, "_aimed_at", unread)
    assert algorithm._counted_copy(tree, [goal]) is None
    assert goal not in algorithm._counts_due(tree, set())
    assert algorithm._counted_copy(tree, []) is None


# Options and lists that a draw may leave aside.
CHOICES = r"""
<start> ::= <part> <part> <tail>
<part> ::= b'a' | b'b' <more> | b'c' <more> <more>
<more> ::= b'x'*
<tail> ::= rb'[0-9]'
where int(<tail>) < 8
"""


def test_copies_aim_at_any_goal_no_output_took():
    grammar, constraints, hard = _spec(CHOICES)
    random.seed(11)
    algorithm = TablaoAlgorithm(grammar, constraints, tablao_options={"counts": "all"})
    assert algorithm._counting and algorithm._counting_all
    made = algorithm.generate()
    tree = next(made)
    made.close()
    taken = algorithm._goals.of(tree)
    due = algorithm._counts_due(tree, set(taken))
    # Options as well as iteration counts, of the rules the tree holds.
    assert due and not set(due) & set(taken)
    assert {goal[0] for goal in due} <= {"a", "r"}
    copies = [(goal, algorithm._counted_copy(tree, [goal])) for goal in due]
    assert any(copy is not None for _, copy in copies)
    for goal, copy in copies:
        if copy is not None:
            assert goal in algorithm._goals.of(copy)
            assert all(_meets(c, copy) for c in hard)


# Nine kinds of input, each with a free part that a copy can draw anew.
ROUNDS = r"""
<start> ::= <kind> <mode> <body>
<kind> ::= 'a' | 'b' | 'c'
<mode> ::= 'x' | 'y' | 'z'
<body> ::= <item>{1,6}
<item> ::= '0' | '1' <item> | '2' <item> <item>
where len(str(<body>)) >= 1
"""


def test_every_class_has_its_first_turn_before_copies_and_other_sources():
    grammar, constraints, hard = _spec(ROUNDS)

    def classes_of_first(outputs, **options):
        random.seed(5)
        algorithm = TablaoAlgorithm(
            grammar, constraints, tablao_options={"genetic": False, **options}
        )
        made, classes = algorithm.generate(), set()
        for _ in range(outputs or algorithm.sampler.num_classes):
            tree = next(made)
            assert all(_meets(c, tree) for c in hard)
            classes.add(algorithm.sampler.last_class)
        made.close()
        return len(classes), algorithm

    found, algorithm = classes_of_first(None)
    assert found == algorithm.sampler.num_classes >= 9
    # Copies and grafts come once the round is over, and without it they come at once.
    _, algorithm = classes_of_first(60)
    assert sum(tally[1] for tally in algorithm._moves.values()) > 0
    assert classes_of_first(None, rounds=0)[0] < found


def test_an_inferred_class_keeps_its_tries_after_a_turn_of_many_failed_draws():
    """One turn can make more draws than retire a class added on a guess."""
    from fandango.evolution.algorithm.tablao import sampler as module

    grammar, constraints, _ = _spec(ROUNDS)
    class_: Any = TablaoAlgorithm(grammar, constraints).sampler._classes[0]
    class_.unproven = class_.unproven or object()
    class_.misses, class_.producer.fruitless = 1, module._UNPROVEN_REDRAWS
    assert not class_.exhausted(2)
    class_.grown = True
    assert class_.exhausted(2)
    class_.grown, class_.misses = False, module._UNPROVEN_PATIENCE
    assert class_.exhausted(2)
    class_.misses, class_.producer.fruitless = 2, module._INFERRED_REDRAWS
    assert class_.exhausted(2)


def test_a_class_that_missed_its_turn_is_not_stood_in_for():
    """In the first rounds only classes still owed a turn have one, the least served first."""
    from fandango.evolution.algorithm.tablao import sampler as module

    grammar, constraints, _ = _spec(ROUNDS)
    sampler = TablaoAlgorithm(grammar, constraints).sampler
    first, second, *others = sorted(
        sampler._classes, key=lambda c: sampler._turn[id(c)]
    )
    for class_ in others:
        class_.record_output(True)
    first.record_output(True)
    second.record_output(False)  # its turn gave nothing
    second.due = sampler._steps + 9
    # Without rounds the class waits after its miss, and one that had its turn comes again.
    assert sampler._select() is first
    sampler.rounding = True
    assert sampler._select() is second
    assert sampler._select({id(second)}) is None
    for _ in range(module._ROUND_MISSES):
        assert sampler.waits(second)
        second.record_output(False)
    assert not sampler.waits(second)  # made up for as often as a class may miss
    assert sampler._select() is not None


# One enumeration is more than the classes' budget holds: each class takes its values in turn.
CHANNELS = """
<start> ::= <kind> <mode> <channels> <body>
<kind> ::= 'a' | 'b' | 'c' | 'd' | 'e'
<mode> ::= 'v' | 'w' | 'x' | 'y' | 'z'
<channels> ::= '1' | '2' | '3' | '4'
<body> ::= <item>{1,6}
<item> ::= '0' | '1' <item> | '2' <item> <item>
"""


def test_a_class_takes_the_values_it_leaves_free_before_copies():
    grammar, constraints, _ = _spec(CHANNELS)
    random.seed(5)
    algorithm = TablaoAlgorithm(grammar, constraints, tablao_options={"genetic": False})
    classes = algorithm.sampler._classes
    ((free,),) = {c.producer.value_turns for c in classes}
    values = len(grammar.rules[free].alternatives)
    made, taken = algorithm.generate(), set()
    for _ in range(values * len(classes)):
        tree = next(made)
        taken.add((algorithm.sampler.last_class, str(tree.find_all_nodes(free)[0])))
    made.close()
    assert values > 1 and len(taken) == values * len(classes)


def test_a_list_made_to_hold_an_element_counts_it():
    """The element a class's list is made to hold has its place in the list, so a copy that
    resizes the list keeps to the grammar's bounds."""
    from fandango.evolution.algorithm.tablao.inference import _forced

    grammar, _constraints, _ = _spec("""
<start> ::= '[' <item>{0,3} ']' <last>{0,1}
<item> ::= 'a' | 'b' | <deep>
<deep> ::= '(' <mark> ')'
<last> ::= 'z' | <mark>
<mark> ::= '!'
""")
    random.seed(2)
    start = NonTerminal("<start>")
    for target, name in (
        (NonTerminal("<deep>"), "<item>"),
        (NonTerminal("<mark>"), "<last>"),
    ):
        forcing = _forced(grammar, start, target)
        assert forcing is not None
        forced, _path = forcing
        counts = set()
        for _ in range(60):
            tree = forced.fuzz(start)
            held = [c for c in tree.children if c.symbol == NonTerminal(name)]
            places = [c.origin_repetitions[0] for c in held]
            assert [index for _, _, index in places] == list(range(len(held)))
            assert len({place[:2] for place in places}) == 1
            assert held[-1].find_all_nodes(target)
            counts.add(len(held))
        assert counts == ({1, 2, 3} if name == "<item>" else {1})


def test_every_class_has_two_inputs_before_any_has_three():
    grammar, constraints, _ = _spec(ROUNDS)
    random.seed(5)
    algorithm = TablaoAlgorithm(grammar, constraints, tablao_options={"genetic": False})
    made, order = algorithm.generate(), []
    classes = algorithm.sampler.num_classes
    for _ in range(2 * classes):
        next(made)
        order.append(algorithm.sampler.last_class)
        assert algorithm.made_by == "source 0"
    made.close()
    # Both rounds serve the classes in the same order.
    assert len(set(order[:classes])) == classes and order[classes:] == order[:classes]


# Hand-unrolled counts, which inference groups under a helper of its own (`count_groups`).
UNROLLED = """
<start> ::= <list>
<list> ::= <h0> | <h1> <item> | <h2> <item>{2} | <h3> <item>{3} | '[' <item>{0,3} ']' | <word>
<h0> ::= '0'
<h1> ::= '1'
<h2> ::= '2'
<h3> ::= '3'
<item> ::= 'a' | 'b' | '(' <word> ')'
<word> ::= 'x' | 'y'
"""


def test_outputs_are_derivations_of_the_grammar_as_written():
    grammar, constraints, _ = _spec(UNROLLED)
    random.seed(3)
    algorithm = TablaoAlgorithm(grammar, constraints, tablao_options={"genetic": False})
    assert algorithm.sampler.inference.count_groups == ["<list>"]
    made, taken = algorithm.generate(), set()
    for _ in range(80):
        tree = next(made)
        names = {n.symbol for n in tree.flattened() if n.symbol.is_non_terminal}
        assert names <= set(grammar.rules)
        assert str(grammar.parse(str(tree))) == str(tree)
        taken |= algorithm._goals.of(tree)
    made.close()
    assert {goal for goal in algorithm._goals.all if goal[1] == "<list>"} <= taken
    # Nothing is left to aim a class at: the helper, which no output holds, is no such thing.
    assert algorithm.sampler.grow_toward(algorithm._all_edges) == 0
    assert algorithm.sampler.grow_toward(set()) > 0
