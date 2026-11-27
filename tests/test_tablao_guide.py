"""Derivations steered to what no output has taken (`tablao/guide.py`)."""

import random

from fandango.evolution.algorithm.tablao import guide as steering
from fandango.evolution.algorithm.tablao.goals import Goals
from fandango.evolution.algorithm.tablao.guide import (
    _CALLS,
    _CHANCE,
    _EXPLORE,
    _LEAD,
    _LED,
    _STEER,
    _STEERS,
    _WARM,
    Guide,
    guided,
)
from fandango.evolution.algorithm.tablao.inference import specialize
from fandango.evolution.algorithm.tablao.sampler import TablaoAlgorithm
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.repetition import Repetition
from fandango.language.parse.parse import parse
from fandango.language.symbols.non_terminal import NonTerminal

# Eight kinds of item, one to an input.
KINDS = "<start> ::= <kind>\n<kind> ::= " + " | ".join(f"'{letter}'" for letter in "abcdefgh")

# The rare option lies two rules below the start, behind the last of three options.
DEEP = """
<start> ::= <x> | <y> | <z>
<x> ::= 'x'
<y> ::= 'y'
<z> ::= 'z' <inner>
<inner> ::= <deep>?
<deep> ::= 'p' | 'q'
"""

# A repetition that can be empty, and one whose count a field decides.
COUNTS = """
<start> ::= <n> <b>* ';' <c>{int(<n>)}
<n> ::= '0' | '1' | '2'
<b> ::= 'b'
<c> ::= 'c'
"""


def _guide(text):
    grammar, _constraints = parse(text, use_cache=False, use_stdlib=False)
    goals = Goals(grammar)
    guide = Guide(goals, grammar)
    reached: set = set()
    guide.reset(reached)
    return grammar, goals, guide, reached


def test_derivations_of_a_turn_take_the_options_no_output_has_taken():
    random.seed(1)
    grammar, goals, guide, reached = _guide(KINDS)
    with guided(guide):
        first = {str(grammar.fuzz()) for _ in range(8)}
    # One derivation to each option: left to chance, eight derivations repeat some.
    assert first == set("abcdefgh") and guide.steered == 8
    # An option is steered to once in a turn: the turn's later derivations are chance's.
    with guided(guide):
        assert str(grammar.fuzz()) in first and guide.steered == 8
    # Outputs took all but two: the next turn's derivations take those two.
    reached |= {goal for goal in goals.all if goals.describe(goal)[-2] not in "cg"}
    guide.turn()
    with guided(guide):
        assert {str(grammar.fuzz()) for _ in range(2)} == {"c", "g"}


def test_option_is_left_to_chance_after_its_calls():
    random.seed(2)
    grammar, goals, guide, reached = _guide(KINDS)
    reached |= {goal for goal in goals.all if not goals.describe(goal).endswith("'h'")}
    with guided(guide):
        for _ in range(_CALLS):
            guide.turn()
            assert str(grammar.fuzz()) == "h"  # no output takes it, whatever the reason
        assert guide.steered == _CALLS
        guide.turn()
        drawn = [str(grammar.fuzz()) for _ in range(40)]
    assert guide.steered == _CALLS and len(set(drawn)) > 1


def test_derivation_is_led_to_the_rule_with_something_left():
    random.seed(3)
    grammar, goals, guide, reached = _guide(DEEP)
    missing = {goal for goal in goals.all if goals.describe(goal) in (
        "<deep>: ('p' | 'q') option 'q'", "<inner>: <deep>? one")}
    assert len(missing) == 2
    reached |= goals.all - missing
    guide.turn()
    with guided(guide):
        # Through <z>, with the optional part present, to the option of <deep>.
        assert str(grammar.fuzz()) == "zq"
        assert guide.steered == 2 and guide.led == 1
    # Left to chance, one derivation in twelve is that one.
    plain = [str(grammar.fuzz()) for _ in range(60)]
    assert plain.count("zq") < 30

    # A rule that derivations were led to without its option being taken leads no further.
    reached.clear()
    reached |= goals.all - missing
    guide.reset(reached)
    with guided(guide):
        for _ in range(4 * _LED):
            guide.turn()
            grammar.fuzz()
        led = guide.led
        for _ in range(20):
            guide.turn()
            grammar.fuzz()
        assert guide.led == led and led <= 2 * _LED


def test_repetition_takes_the_numbers_no_output_has_taken():
    random.seed(4)
    grammar, goals, guide, reached = _guide(COUNTS)
    with guided(guide):
        counts = sorted(str(grammar.fuzz()).split(";")[0].count("b") for _ in range(3))
    assert counts[:2] == [0, 1] and counts[2] >= 2
    # The count a field decides is no derivation's to choose.
    computed = [goal for goal in goals.all if "int(<n>)" in goals.describe(goal)]
    assert len(computed) == 3
    assert not any(goal in guide.asked for goal in computed)


def test_derivation_is_steered_a_few_times():
    random.seed(5)
    many = "<start> ::= " + " ".join(f"<f{i}>" for i in range(10)) + "\n" + "\n".join(
        f"<f{i}> ::= 'a' | 'b'" for i in range(10))
    grammar, _goals, guide, _reached = _guide(many)
    with guided(guide):
        grammar.fuzz()
        assert guide.steered == _STEERS  # ten fields with an option left, and a few taken
        with guide.paused():
            grammar.fuzz()
        assert guide.steered == _STEERS


def test_steering_ends_with_the_last_block():
    grammar, _goals, guide, _reached = _guide(KINDS)
    choose, repeat, derive = Alternative.fuzz, Repetition.fuzz, Grammar.fuzz
    with guided(None):
        assert Alternative.fuzz is choose
    with guided(guide):
        assert Alternative.fuzz is not choose and Repetition.fuzz is not repeat
        with guided(guide):
            assert steering._open == 2
        assert Grammar.fuzz is not derive
    assert (Alternative.fuzz, Repetition.fuzz, Grammar.fuzz) == (choose, repeat, derive)
    assert steering._guide is None and steering._open == 0


def test_copy_of_a_rule_keeps_its_places():
    grammar, goals, guide, reached = _guide(DEEP)
    own = guide.places(grammar)
    assert sorted(own.values()) == sorted(
        (goal[1], goal[2]) for goal in goals.all if goal[3] == 0)
    assert guide.places(grammar) is own  # worked out once per grammar
    # A class's grammar: <start> always takes <z>. Its other rules read as they did.
    special = specialize(grammar, NonTerminal("<start>"), 2)
    places = guide.places(special)
    assert sorted(places.values()) == [place for place in sorted(own.values())
                                       if place[0] != "<start>"]
    random.seed(6)
    reached |= {goal for goal in goals.all if goals.describe(goal).endswith("? none")}
    guide.turn()
    with guided(guide):
        # The optional part present, and one of the options of <deep>: both were left.
        assert str(special.fuzz()) in ("zp", "zq") and guide.steered == 2


def test_algorithm_steers_the_derivations_of_its_sources():
    grammar, constraints = parse(
        "<start> ::= <item>{2,3}\n<item> ::= " + " | ".join(
            f"<k{i}>" for i in range(40)) + "\n" + "\n".join(
            f"<k{i}> ::= '{chr(65 + i % 26)}{i:02d}'" for i in range(40)),
        use_cache=False, use_stdlib=False)
    random.seed(7)
    algorithm = TablaoAlgorithm(grammar, constraints)
    guide = algorithm._guide
    assert guide is not None
    outputs = algorithm.generate()
    for _ in range(30):
        next(outputs)
    # Whichever sources had the turns, their derivations were steered to the kinds, in the
    # turns that steer (a third of the first ones each way: `_WARM`).
    called = {goal for goal in guide.asked if goal[0] == "a" and goal[1] == "<item>"}
    assert len(called) >= 4 and guide.steered >= len(called)
    assert min(guide.turns) > 0
    assert Alternative.fuzz is steering._steered  # while the run is open
    outputs.close()
    assert Alternative.fuzz is not steering._steered
    # A second run starts over.
    again = algorithm.generate()
    next(again)
    assert guide.steered <= 3 * 100 + 40
    again.close()

    plain = TablaoAlgorithm(grammar, constraints, tablao_options={"guide": False})
    assert plain._guide is None
    outputs = plain.generate()
    next(outputs)
    assert Alternative.fuzz is not steering._steered
    outputs.close()
    assert TablaoAlgorithm(
        grammar, constraints, tablao_options={"portfolio": False})._guide is None


def test_turn_derives_in_the_way_it_was_given():
    random.seed(8)
    grammar, goals, guide, reached = _guide(DEEP)
    guide.mode = _CHANCE
    with guided(guide):
        for _ in range(20):
            guide.begin()
            grammar.fuzz()
    assert guide.steered == guide.led == 0
    guide.mode = _STEER
    with guided(guide):
        for _ in range(20):
            grammar.fuzz()
    assert guide.steered > 0 and guide.led == 0
    # Only the deep option is left: the derivations are led there.
    reached |= {goal for goal in goals.all if not goals.describe(goal).endswith("'q'")}
    guide.mode = _LEAD
    guide.turn()
    with guided(guide):
        for _ in range(20):
            guide.turn()
            grammar.fuzz()
    assert guide.led > 0


def test_ways_take_turns_and_then_the_one_that_finds_most_per_second():
    _grammar, _goals, guide, _reached = _guide(KINDS)
    first = []
    for _ in range(_WARM):
        first.append(guide.pick())
        guide.credit(50 if guide.mode == _CHANCE else 0, 1.0)  # early finds are not judged
    assert first[:3] == [_CHANCE, _STEER, _LEAD] and first.count(_STEER) == _WARM // 3
    picked = []
    for _ in range(300):
        mode = guide.pick()
        picked.append(mode)
        # Steering finds three goals a second, the other ways one.
        guide.credit(3 if mode == _STEER else 1, 1.0)
    assert picked.count(_STEER) > 0.75 * len(picked)
    # Each way was judged on a few turns of its own first.
    assert sorted(picked[:3]) == [_CHANCE, _STEER, _LEAD]
    # The others are still tried now and then.
    assert picked.count(_CHANCE) > 0 and picked.count(_LEAD) > 0
    assert picked.count(_CHANCE) + picked.count(_LEAD) < 2 * _EXPLORE * len(picked)
    rates = guide.rates
    assert rates[_STEER] > rates[_CHANCE] and rates[_STEER] > rates[_LEAD]
    # When steering stops paying, the run turns to another way.
    later = []
    for _ in range(300):
        mode = guide.pick()
        later.append(mode)
        guide.credit(0 if mode == _STEER else 2, 1.0)
    assert later[-100:].count(_STEER) < 30
    # A new run starts over.
    guide.reset(set())
    assert guide.turns == [0, 0, 0] and guide.pick() == _CHANCE
