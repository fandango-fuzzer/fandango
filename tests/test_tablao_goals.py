"""The options and iteration counts an output takes (`tablao/goals.py`), and the order
Tablao puts its outputs out in when a number of them is asked for."""

import itertools

from fandango.evolution.algorithm.tablao.goals import Goals
from fandango.evolution.algorithm.tablao.sampler import (
    _MADE_TIMES,
    _WAIT_MOST,
    TablaoAlgorithm,
)
from fandango.language.parse.parse import parse

# Three options, a repetition that can be empty, an optional part, a bounded repetition.
RULES = r"""
<start> ::= <a> <b>* <c>?
<a> ::= 'x' | 'y' | <d>
<b> ::= 'b'
<c> ::= 'c'
<d> ::= 'd'{1,3}
"""


def _spec():
    return parse(RULES, use_cache=False, use_stdlib=False)


def _taken(grammar, goals, word):
    return {goals.describe(goal) for goal in goals.of(grammar.parse(word))}


def test_goals_are_the_options_and_the_iteration_counts_the_bounds_allow():
    grammar, _constraints = _spec()
    goals = Goals(grammar)
    assert {goals.describe(goal) for goal in goals.all} == {
        "<a>: ('x' | 'y' | <d>) option 'x'",
        "<a>: ('x' | 'y' | <d>) option 'y'",
        "<a>: ('x' | 'y' | <d>) option <d>",
        "<start>: <b>* none", "<start>: <b>* one", "<start>: <b>* several",
        "<start>: <c>? none", "<start>: <c>? one",
        # One iteration at least: there is no "none" to cover.
        "<d>: 'd'{1,3} one", "<d>: 'd'{1,3} several",
    }


def test_output_takes_the_options_and_counts_of_its_nodes():
    grammar, _constraints = _spec()
    goals = Goals(grammar)
    assert _taken(grammar, goals, "x") == {
        "<a>: ('x' | 'y' | <d>) option 'x'", "<start>: <b>* none", "<start>: <c>? none"}
    assert _taken(grammar, goals, "ybc") == {
        "<a>: ('x' | 'y' | <d>) option 'y'", "<start>: <b>* one", "<start>: <c>? one"}
    assert _taken(grammar, goals, "dddbbb") == {
        "<a>: ('x' | 'y' | <d>) option <d>", "<d>: 'd'{1,3} several",
        "<start>: <b>* several", "<start>: <c>? none"}
    # Every goal an output takes is one of the grammar's.
    assert goals.of(grammar.parse("dbbc")) <= goals.all


def _stream(grammar, words):
    # None stands for a turn that made no output.
    trees = [None if word is None else grammar.parse(word) for word in words]
    return trees, {id(tree): number for number, tree in enumerate(trees, 1)}


def test_outputs_that_bring_something_new_go_out_first():
    """Twelve outputs made five seconds apart. The copies of the first wait while the ones
    with a new option or count go out; each goes out when it has waited its twenty
    seconds, and the last when the eleventh leaves nothing new to wait for."""
    grammar, constraints = _spec()
    algorithm = TablaoAlgorithm(grammar, constraints)
    trees, number = _stream(grammar, [
        "x", "x", "x", "y", "xb", "x", "xbb", "xc", "d", "x", "dd", "x"])
    assert _WAIT_MOST == 20.0
    clock = itertools.count(0, 5).__next__
    out = [number[id(tree)] for tree in algorithm._ordered(iter(trees), 100, clock)]
    assert out == [1, 4, 5, 2, 7, 3, 8, 9, 6, 11, 10, 12]
    assert algorithm.surplus == 0
    # However fast they are made, the copies wait: nothing goes out for being early.
    algorithm = TablaoAlgorithm(grammar, constraints)
    out = [number[id(tree)] for tree in algorithm._ordered(iter(trees), 100, lambda: 0.0)]
    assert out == [1, 4, 5, 7, 8, 9, 11, 2, 3, 6, 10, 12]


def test_run_ends_with_the_outputs_asked_for_when_nothing_new_is_coming():
    grammar, constraints = _spec()
    algorithm = TablaoAlgorithm(grammar, constraints)
    trees, number = _stream(grammar, ["x", "x", "x", "x", "x"])
    out = [number[id(tree)] for tree in algorithm._ordered(iter(trees), 3, lambda: 0.0)]
    # The third output fills the number asked for: no waiting from there on.
    assert out == [1, 2, 3, 4, 5]


def test_run_does_not_end_while_a_source_has_put_out_nothing_yet():
    """Three outputs asked for and made, and nothing new among the last: the run would
    end. A source that has not had its first output keeps it going, and what that source
    brings takes a place."""
    grammar, constraints = _spec()
    algorithm = TablaoAlgorithm(grammar, constraints)
    trees, number = _stream(grammar, ["x", "x", "x", "y"])
    out = [number[id(tree)] for tree in itertools.islice(
        algorithm._ordered(iter(trees), 3, lambda: 0.0), 3)]
    assert out == [1, 2, 3]
    algorithm = TablaoAlgorithm(grammar, constraints)
    algorithm._warming = True
    out = [number[id(tree)] for tree in itertools.islice(
        algorithm._ordered(iter(trees), 3, lambda: 0.0), 3)]
    assert out == [1, 4, 2]


def test_output_that_brings_something_new_takes_the_place_of_one_that_does_not():
    """Four outputs asked for and made, two of them with something new: the run goes on,
    the next two that bring something new take the last two places, and the one made
    meanwhile that brings nothing is left out."""
    grammar, constraints = _spec()
    algorithm = TablaoAlgorithm(grammar, constraints)
    trees, number = _stream(grammar, ["x", "y", "x", "x", "x", "xb", None, "xc"])
    out = [number[id(tree)] for tree in itertools.islice(
        algorithm._ordered(iter(trees), 4, lambda: 0.0), 4)]
    assert out == [1, 2, 6, 8]
    assert algorithm.surplus == 1


def test_run_goes_on_for_a_number_of_outputs_not_of_seconds():
    """Three outputs asked for and made, two of them with something new: the run goes on
    until it has made five times three, whatever the clock says, and ends there."""
    grammar, constraints = _spec()
    assert _MADE_TIMES == 5
    words = ["x", "y", "x", *["x"] * 10, "xb", "x", "xc"]
    for clock in (lambda: 0.0, itertools.count(0, 0.001).__next__):
        algorithm = TablaoAlgorithm(grammar, constraints)
        trees, number = _stream(grammar, words)
        out = [number[id(tree)] for tree in itertools.islice(
            algorithm._ordered(iter(trees), 3, clock), 3)]
        # The fourteenth is made in time and takes the place of the third.
        assert out == [1, 2, 14]
        assert algorithm.surplus == 10
    algorithm = TablaoAlgorithm(grammar, constraints)
    trees, number = _stream(grammar, ["x", "y", "x", *["x"] * 12, "xb"])
    out = [number[id(tree)] for tree in itertools.islice(
        algorithm._ordered(iter(trees), 3, lambda: 0.0), 3)]
    # The sixteenth comes after fifteen were made: the third had gone out by then.
    assert out == [1, 2, 3]
    # Nor does it go on for more than twenty seconds after the outputs asked for were made.
    algorithm = TablaoAlgorithm(grammar, constraints)
    trees, number = _stream(grammar, ["x", "y", "x", "x", "x", "x", "xb"])
    out = [number[id(tree)] for tree in itertools.islice(
        algorithm._ordered(iter(trees), 3, itertools.count(0, 7).__next__), 3)]
    assert out == [1, 2, 3]


# Items of more than one character: Tablao draws the count of the repetition and the
# presence of the tail first, with nodes of its own in the grammar's rule.
COUNTED = r"""
<start> ::= <head> <item>{0,3} <tail>?
<head> ::= 'h' | 'H'
<item> ::= 'ab' | 'cd'
<tail> ::= 'end'
"""


def test_goals_are_read_off_outputs_whose_rule_tablao_has_changed():
    from fandango import Fandango
    from fandango.evolution.algorithm.tablao.repetition import CountedRepetition
    from fandango.language.symbols.non_terminal import NonTerminal

    fandango = Fandango(COUNTED, use_cache=False, use_stdlib=False)
    goals = Goals(fandango.grammar)
    solutions = fandango.fuzz(desired_solutions=12, algorithm="tablao", random_seed=1)
    assert len(solutions) == 12 and len({str(solution) for solution in solutions}) == 12
    rule = fandango.grammar.rules[NonTerminal("<start>")]
    assert any(isinstance(node, CountedRepetition) for node in rule.children())
    # The goals are those of the rule as it was written.
    taken = set().union(*(goals.of(solution) for solution in solutions))
    assert taken <= goals.all
    assert {goals.describe(goal) for goal in taken} >= {
        "<head>: ('h' | 'H') option 'h'", "<head>: ('h' | 'H') option 'H'",
        "<start>: <item>{0,3} none", "<start>: <item>{0,3} several",
        "<start>: <tail>? none", "<start>: <tail>? one"}


# A length that the body must match, so that a changed segment needs a repair.
AIMED = r"""
<start> ::= <seg>{1,4}
<seg> ::= <len> <body> <tail>?
<len> ::= <digit>
<body> ::= <plain> | <rich>
<plain> ::= 'p' | 'q'
<rich> ::= 'r' <digit>{2,5}
<tail> ::= ';'
<digit> ::= '0' | '1' | '2' | '3' | '4' | '5' | '6' | '7' | '8' | '9'
where forall <s> in <seg>: int(str(<s>.<len>)) == len(str(<s>.<body>))
"""


def test_aim_takes_an_option_or_a_count_no_output_took():
    """From one small output, aims reach the other option of a literal choice, the
    optional part, several segments and the long body, each in a valid output."""
    import random

    from fandango.constraints.constraint import Constraint
    from fandango.evolution.algorithm.tablao.sampler import _profile

    random.seed(3)
    grammar, constraints = parse(AIMED, use_cache=False, use_stdlib=False)
    hard = [constraint for constraint in constraints if isinstance(constraint, Constraint)]
    algorithm = TablaoAlgorithm(grammar, constraints)
    goals, mender = algorithm._goals, algorithm.sampler.mender
    assert mender is not None
    seed = next(iter(grammar.parse_forest("1p")))
    algorithm._keep_seed(seed, _profile(seed)[0])
    algorithm._reached |= goals.of(seed)
    # Aims wait while the other sources still find something new by themselves.
    assert algorithm._aim_target() is None
    algorithm._made_count = 1000
    assert algorithm._aim_target() is not None
    for _ in range(300):
        algorithm._aim_due.clear()  # no waiting between the tries of this test
        algorithm._aim_key = None
        tree = algorithm._aim(mender)
        if tree is None:
            continue
        assert all(constraint.check(tree) for constraint in hard)
        # Each one takes something no output before it took.
        assert goals.of(tree) - algorithm._reached
        algorithm._reached |= goals.of(tree)
        algorithm._keep_seed(tree, _profile(tree)[0])
    assert algorithm.aims[1] >= 4
    taken = {goals.describe(goal) for goal in algorithm._reached}
    assert {"<plain>: ('p' | 'q') option 'q'", "<seg>: <tail>? one",
            "<start>: <seg>{1,4} several", "<body>: (<plain> | <rich>) option <rich>",
            "<rich>: <digit>{2,5} several"} <= taken


def test_aim_that_fails_waits_longer_each_time_and_is_given_up():
    import math
    import random

    from fandango.evolution.algorithm.tablao.sampler import (
        _AIM_FAILS,
        _AIM_WAIT,
        _GRAFT_WAIT,
        _profile,
    )

    random.seed(1)
    # No body is that long: the long body is out of reach, and so is its option.
    grammar, constraints = parse(
        AIMED + "where forall <r> in <rich>: len(str(<r>)) > 9\n",
        use_cache=False, use_stdlib=False)
    algorithm = TablaoAlgorithm(grammar, constraints)
    goals, mender = algorithm._goals, algorithm.sampler.mender
    seed = next(iter(grammar.parse_forest("1p")))
    algorithm._keep_seed(seed, _profile(seed)[0])
    goal = next(goal for goal in goals.all
                if goals.describe(goal) == "<body>: (<plain> | <rich>) option <rich>")
    # Every other goal counts as taken: the aim has this one left.
    algorithm._reached |= goals.all - {goal}
    algorithm._made_count = 1000
    fails = 0
    while True:
        algorithm._aim_key = None
        assert algorithm._aim(mender) is None
        # The repair makes the segment valid by taking the long body out again, which
        # counts for two failures; a constraint missed counts for one.
        assert algorithm._aim_miss in ("undone", "invalid")
        fails += 2 if algorithm._aim_miss == "undone" else 1
        assert algorithm._aim_fails[goal] == fails
        if fails >= _AIM_FAILS:
            break
        assert algorithm._aim_due[goal] == (
            algorithm._seeded + _AIM_WAIT * _GRAFT_WAIT ** (fails - 1))
        algorithm._aim_key = None
        assert algorithm._aim_target() is None  # not due
        algorithm._aim_due[goal] = algorithm._seeded
    assert algorithm._aim_due[goal] == math.inf  # given up
    algorithm._aim_key = None
    assert algorithm._aim_target() is None


# Two places for a pair, and a length the first place must match.
NESTED = r"""
<start> ::= <n> <left> <right>
<n> ::= <digit>
<left> ::= 'L' <pair>
<right> ::= 'R' <pair>
<pair> ::= <x> | <y>
<x> ::= 'x'
<y> ::= 'yy'
<digit> ::= '0' | '1' | '2' | '3' | '4' | '5' | '6' | '7' | '8' | '9'
where forall <s> in <start>: int(str(<s>.<n>)) == len(str(<s>.<left>))
"""


def test_link_puts_a_part_where_no_output_has_it():
    """One output holds x on the left and y on the right. A link gives the left the pair
    of the right, or the right the pair of the left, and the length follows."""
    import random

    from fandango.constraints.constraint import Constraint
    from fandango.evolution.algorithm.tablao.sampler import _nesting

    random.seed(5)
    grammar, constraints = parse(NESTED, use_cache=False, use_stdlib=False)
    hard = [constraint for constraint in constraints if isinstance(constraint, Constraint)]
    algorithm = TablaoAlgorithm(grammar, constraints)
    assert ("<left>", "<pair>", "<y>") in algorithm._chains_left
    seed = next(iter(grammar.parse_forest("2LxRyy")))
    algorithm._note_nesting(seed)
    assert ("<left>", "<pair>", "<x>") not in algorithm._chains_left
    assert algorithm._chain_target() is None  # the other sources may still find it
    algorithm._made_count = 1000
    wanted = {("<left>", "<pair>", "<y>"), ("<right>", "<pair>", "<x>")}
    assert wanted <= algorithm._chains_left
    found = set()
    for _ in range(40):
        algorithm._chain_due.clear()
        algorithm._chain_key = None
        tree = algorithm._link()
        if tree is None:
            continue
        assert all(constraint.check(tree) for constraint in hard)
        new = _nesting(tree) & algorithm._chains_left
        assert new  # each one holds a chain no output held
        found |= new
        algorithm._note_nesting(tree)
    assert found == wanted
    assert algorithm.links[1] == 2


def test_what_few_outputs_hold_gets_further_variants():
    """An output with the optional tail and the long body is the only one of its kind
    among the outputs made. Once nothing new is coming, it gets variants that keep what
    is rare in it."""
    import random

    from fandango.constraints.constraint import Constraint
    from fandango.evolution.algorithm.tablao.sampler import _THIN, _profile

    random.seed(2)
    grammar, constraints = parse(AIMED, use_cache=False, use_stdlib=False)
    hard = [constraint for constraint in constraints if isinstance(constraint, Constraint)]
    algorithm = TablaoAlgorithm(grammar, constraints)
    goals = algorithm._goals
    common = next(iter(grammar.parse_forest("1p1q")))
    rare = next(iter(grammar.parse_forest("1p3r12;")))
    tail = next(goal for goal in goals.all if goals.describe(goal) == "<seg>: <tail>? one")
    assert tail in goals.of(rare) and tail not in goals.of(common)
    # As a run counts them: many outputs like the first, one like the second.
    for goal in goals.of(common):
        algorithm._holders[goal] = 50
    for goal in goals.of(rare) - goals.of(common):
        algorithm._holders[goal] = 1
        algorithm._keepers[goal] = rare
    for tree in (common, rare):
        algorithm._keep_seed(tree, _profile(tree)[0])
        algorithm._shapes.add(_profile(tree)[1])
        algorithm.sampler._emitted.add(str(tree))
    assert algorithm._thin_target() is None  # the other sources may still find more
    algorithm._made_count = 1000
    goal, tree = algorithm._thin_target()
    assert tree is rare and algorithm._holders[goal] == 1 <= _THIN
    made = []
    for _ in range(30):
        algorithm._thin_due.clear()
        variant = algorithm._thicken()
        if variant is not None:
            made.append(variant)
    assert made and algorithm.thickened[1] == len(made)
    for variant in made:
        assert all(constraint.check(variant) for constraint in hard)
        assert str(variant) != str(rare)
        # Each keeps something of what only the rare output held.
        assert goals.of(variant) & (goals.of(rare) - goals.of(common))
    assert len({str(variant) for variant in made}) == len(made)


# A count read from a field: the repair fits the items to the digit, not the digit to them.
COUNTED_ITEMS = r"""
<start> ::= <n> <item>{int(str(<n>))} <end>
<n> ::= <digit>
<item> ::= 'a' <digit>
<end> ::= ';' | '.'
<digit> ::= '0' | '1' | '2' | '3' | '4' | '5' | '6' | '7' | '8' | '9'
where forall <s> in <start>: str(<s>.<end>) != '!'
"""


def test_aim_at_a_computed_count_sets_the_field_it_is_read_from():
    import random

    from fandango.constraints.constraint import Constraint
    from fandango.evolution.algorithm.tablao.sampler import _profile

    random.seed(7)
    grammar, constraints = parse(COUNTED_ITEMS, use_cache=False, use_stdlib=False)
    hard = [constraint for constraint in constraints if isinstance(constraint, Constraint)]
    algorithm = TablaoAlgorithm(grammar, constraints)
    goals, mender = algorithm._goals, algorithm.sampler.mender
    assert mender is not None
    seed = next(iter(grammar.parse_forest("3a1a2a3;")))
    assert all(constraint.check(seed) for constraint in hard)
    algorithm._keep_seed(seed, _profile(seed)[0])
    counts = {goals.describe(goal): goal for goal in goals.all if goal[0] == "r"}
    assert set(counts) == {"<start>: <item>{int(str(<n>))} " + count
                           for count in ("none", "one", "several")}
    # Every other goal counts as taken: the aims have none and one item left.
    wanted = {goal for name, goal in counts.items() if not name.endswith("several")}
    algorithm._reached |= goals.all - wanted
    algorithm._made_count = 1000
    texts = set()
    for _ in range(40):
        algorithm._aim_due.clear()
        algorithm._aim_key = None
        tree = algorithm._aim(mender)
        if tree is None:
            continue
        assert all(constraint.check(tree) for constraint in hard)
        assert goals.of(tree) & wanted - algorithm._reached
        algorithm._reached |= goals.of(tree)
        texts.add(str(tree)[:1])
    assert texts == {"0", "1"}
    assert wanted <= algorithm._reached


def test_schedule_gives_its_turn_to_the_output_with_the_most_energy():
    """Two outputs in the pool: one like fifty others, one that alone holds the tail and
    the long body. The rare one gets most turns; once its turns yield nothing, it loses
    them; and an output next to something no output has taken gains."""
    import random

    from fandango.evolution.algorithm.tablao.sampler import _Kept, _profile

    random.seed(1)
    grammar, constraints = parse(AIMED, use_cache=False, use_stdlib=False)
    algorithm = TablaoAlgorithm(grammar, constraints)
    goals = algorithm._goals
    assert algorithm._scheduled() is None  # an empty pool
    common = next(iter(grammar.parse_forest("1p1q")))
    rare = next(iter(grammar.parse_forest("1p3r12;")))
    kept = {}
    for tree in (common, rare):
        kept[id(tree)] = _Kept(tree, _profile(tree)[0], goals.of(tree))
        algorithm._pool.append(kept[id(tree)])
    for goal in goals.of(common):
        algorithm._holders[goal] = 50
    for goal in goals.of(rare) - goals.of(common):
        algorithm._holders[goal] = 1
    algorithm._reached |= goals.all  # nothing new lies near either

    def turns(count=200):
        picks = [algorithm._scheduled().tree for _ in range(count)]
        return picks.count(rare), picks.count(common)

    of_rare, of_common = turns()
    assert of_rare > 1.5 * of_common
    # Its turns have yielded nothing: the common output gets them.
    kept[id(rare)].tries = 200
    of_rare, of_common = turns()
    assert of_common > 1.5 * of_rare
    # Both spent alike, and the long body's digits still have a count no output took:
    # the output that holds a long body is the one a variant can reach it from.
    kept[id(common)].tries = 200
    algorithm._holders.update({goal: 50 for goal in goals.of(rare)})
    several = next(goal for goal in goals.all
                   if goals.describe(goal) == "<rich>: <digit>{2,5} several")
    algorithm._reached.discard(several)
    of_rare, of_common = turns()
    assert of_rare > of_common


def test_schedule_puts_out_a_variant_of_an_output_kept():
    import random

    from fandango.constraints.constraint import Constraint
    from fandango.evolution.algorithm.tablao.sampler import _Kept, _profile

    random.seed(4)
    grammar, constraints = parse(AIMED, use_cache=False, use_stdlib=False)
    hard = [constraint for constraint in constraints if isinstance(constraint, Constraint)]
    algorithm = TablaoAlgorithm(grammar, constraints)
    tree = next(iter(grammar.parse_forest("1p3r12;")))
    algorithm._pool.append(_Kept(tree, _profile(tree)[0], algorithm._goals.of(tree)))
    algorithm._keep_seed(tree, _profile(tree)[0])
    algorithm._shapes.add(_profile(tree)[1])
    algorithm.sampler._emitted.add(str(tree))
    outputs = algorithm._scheduled_outputs()
    made = [variant for variant in (next(outputs) for _ in range(12)) if variant is not None]
    assert made and algorithm.beats == [12, len(made)]
    assert algorithm._pool[0].tries == 12 and algorithm._pool[0].made == len(made)
    for variant in made:
        assert all(constraint.check(variant) for constraint in hard)
        assert str(variant) != str(tree)
        # Its shape counts as new when it goes out.
        assert _profile(variant)[1] not in algorithm._shapes


# Terminals of single bits: they have no bytes, and are told apart by their bits alone.
BITS = r"""
<start> ::= <bit>{8}
<bit> ::= 0 | 1
"""


def test_options_that_are_single_bits_are_told_apart():
    grammar, _constraints = parse(BITS, use_cache=False, use_stdlib=False)
    goals = Goals(grammar)
    zeros, ones = grammar.parse(b"\x00"), grammar.parse(b"\xff")
    assert zeros is not None and ones is not None
    taken = [{goals.describe(goal) for goal in goals.of(tree) if goal[0] == "a"}
             for tree in (zeros, ones)]
    # Read one after the other, as in a run: what the first took is kept for the next
    # node with the same children, and a bit that is 1 is no child like a bit that is 0.
    assert len(taken[0]) == 1 and len(taken[1]) == 1 and taken[0] != taken[1]
    mixed = grammar.parse(b"\x0f")
    assert {goals.describe(goal) for goal in goals.of(mixed) if goal[0] == "a"} == (
        taken[0] | taken[1])
