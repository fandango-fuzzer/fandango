"""Derivations that take what no output has taken yet.

Fandango derives a tree by choosing among the options of an alternative, and the number
of iterations of a repetition, at random. An option that few derivations reach (one of
forty kinds of statement, a marker that only one segment holds) then waits for chance,
and a run that asks for a few hundred outputs ends before chance has come round. The late
tools of the algorithm build such an option into an output that exists
(`TablaoAlgorithm._aim`), one option to an output, once the sources find little by
themselves.

Inside `guided` every derivation looks first at what the outputs so far have left
(`goals.py`):

- where an alternative has an option no output has taken, the derivation takes one of
  those, and where a repetition has a number of iterations (none, one, several) no output
  has taken, it takes that number;
- elsewhere it takes the option that leads to the nearest rule with something left, and
  gives a repetition on the way there at least one iteration. PHP has 146 options that
  200 outputs leave untaken, and half of them lie in rules that no derivation arrived at.

This holds for every source alike, since they all derive through the grammar: the
individuals of Fandango's algorithm, the skeletons of the partition sampler's classes,
the parts that grafts and copies draw anew.

An option can be out of reach: the constraints rule it out (JPEG's reserved segments),
or it is read as an earlier option that derives the same (`Goals` credits the first that
matches). A derivation steered there is lost. So an option or a number is steered to
`_CALLS` times and then left to chance, at most once in a turn of the algorithm; a
derivation is steered `_STEERS` times, each one more thing that may not hold, and led
`_LEADS` times; and a rule that derivations were led to `_LED` times without its options
being taken leads no further.

Whether steering pays depends on the specification. With 200 outputs asked for, steering
and leading together reached a fifth more goals on PHP and a tenth more on XML; on PNG
leading cost goals and steering alone gained them; on ICC and JPEG, whose rare parts the
constraints mostly rule out, either cost goals and time (JPEG's first output came after 20
seconds instead of 2). So each turn of the algorithm derives in one of three ways (`mode`):
left to chance, steered, or steered and led.

The turns are left to chance until the run has its first output, so that a specification
whose rare parts do not hold has it as soon as without the guide (JPEG: 4 seconds, where
led turns from the second on took 19); the next `_WARM` turns are led. Neither is judged:
the first outputs of a run bring many goals whatever the way. From
there each turn draws, for every way, a rate of new goals per second from what its turns
found (a Gamma distribution over the goals found and the seconds taken) and takes the way
with the highest draw (Thompson sampling); the tallies decay over `_MODE_HORIZON` seconds.
The prior of every way is the rate of the run's turns so far, all ways and the first
turns included, worth `_PRIOR_GOALS` goals: a fixed prior is far from the rate on one
specification or another (some 100 goals a second on XML, one on JPEG), and a way that
has found more than it is never tried against one that has not been judged yet. A way that finds
more is taken almost every turn after a few of its own, and one whose rate is still
uncertain is tried now and then. A run that asks for 200 outputs of XML has some 50
turns: a fixed rotation of the ways at its start, and turns of judgment after it, took
half of them.
"""

from __future__ import annotations

import contextlib
import math
import random
from collections.abc import Callable, Iterator
from typing import Any

from fandango.evolution.algorithm.tablao.goals import Goal, Goals, rule_nodes
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.node import Node
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.repetition import Repetition

# Derivations steered to one option, or one number of iterations, before it is left to
# chance.
_CALLS = 8
# Options and numbers one derivation is steered to, and choices in which it is led.
_STEERS = 4
_LEADS = 12
# Choices led towards one rule before it leads no further.
_LED = 200
# The most iterations a repetition is given for "several".
_SEVERAL = 3
# The ways a turn derives (`Guide.mode`): left to chance, steered, steered and led.
_CHANCE, _STEER, _LEAD = 0, 1, 2
_MODES = (_CHANCE, _STEER, _LEAD)
# Led turns after the first output before any is judged, the weight of the prior of a
# way's rate in goals, and the seconds over which the tallies decay.
_WARM = 5
_PRIOR_GOALS = 1.0
_MODE_HORIZON = 120.0

_Place = tuple[str, int]


class Guide:
    """What no output has taken, and the steering of derivations to it."""

    def __init__(self, goals: Goals, grammar: Grammar) -> None:
        self._goals = goals
        self._reached: set[Goal] = set()
        # The nonterminals each option of an alternative names, and those a repetition
        # repeats; the rules that name each rule.
        self._names: dict[_Place, tuple[frozenset[str], ...]] = {}
        self._parents: dict[str, set[str]] = {}
        # The repetitions whose number of iterations other fields decide: no derivation
        # chooses it (`TablaoAlgorithm._aimed_through_field` sets the field).
        self._computed: set[_Place] = set()
        for symbol, rule in grammar.rules.items():
            name = symbol.name()
            if name not in goals.sizes:
                continue
            for place, node in enumerate(rule_nodes(rule)):
                if isinstance(node, NonTerminalNode):
                    self._parents.setdefault(node.symbol.name(), set()).add(name)
                elif isinstance(node, Alternative):
                    self._names[name, place] = tuple(_named(o) for o in node.alternatives)
                elif isinstance(node, Repetition):
                    self._names[name, place] = (_named(node.node),)
                    if node.bounds_constraint is not None:
                        self._computed.add((name, place))
        # Derivations steered to each goal; choices led towards each rule.
        self.asked: dict[Goal, int] = {}
        self._led: dict[str, int] = {}
        # What a derivation of this turn can still be steered to, by its place: options
        # of alternatives, numbers of iterations of repetitions.
        self._left: dict[_Place, list[int]] = {}
        # Every rule from which a rule with something left is derived: the steps to the
        # nearest such rule, and that rule. Worked out when asked for (`_far`).
        self._way: dict[str, tuple[int, str]] | None = None
        self._known = -1
        self._spent = False
        self._steers, self._leads = _STEERS, _LEADS
        # Whether derivations are left alone for now (`paused`).
        self._paused = 0
        self.steered = self.led = 0
        # The way the present turn derives, and per way the decayed new goals and seconds
        # of the turns that took it, and the turns.
        self.mode = _LEAD
        self._found = [0.0] * len(_MODES)
        self._seconds = [0.0] * len(_MODES)
        # The decayed goals and seconds of every turn of the run, for the prior.
        self._all = [0.0, 0.0]
        self.turns = [0] * len(_MODES)
        # The led turns left before the ways are judged, and whether the present turn is.
        self._warm = _WARM
        self._judged = False
        self._rng = random.Random(len(goals.all))

    def reset(self, reached: set[Goal]) -> None:
        """A run begins: `reached` is the set its outputs' goals are added to."""
        self._reached = reached
        self.asked.clear()
        self._led.clear()
        self._known = -1
        self.steered = self.led = 0
        self.mode = _LEAD
        self._found = [0.0] * len(_MODES)
        self._seconds = [0.0] * len(_MODES)
        self._all = [0.0, 0.0]
        self.turns = [0] * len(_MODES)
        self._warm = _WARM
        self._judged = False
        self._rng = random.Random(len(self._goals.all))
        self.turn()

    def pick(self) -> int:
        """The way the coming turn derives (`mode`)."""
        self._judged = False
        if not self._reached:
            mode = _CHANCE  # no output yet
        elif self._warm > 0:
            mode = _LEAD
            self._warm -= 1
        else:
            self._judged = True
            prior = self._prior_seconds()
            draws = [self._rng.gammavariate(_PRIOR_GOALS + self._found[m], 1.0)
                     / (prior + self._seconds[m]) for m in _MODES]
            mode = max(_MODES, key=lambda m: draws[m])
        self.mode = mode
        return mode

    def _prior_seconds(self) -> float:
        """The seconds in which the run's turns so far found `_PRIOR_GOALS` goals."""
        found, seconds = self._all
        return _PRIOR_GOALS * (seconds + 1e-3) / (found + _PRIOR_GOALS)

    def credit(self, found: int, seconds: float) -> None:
        """The present turn found `found` new goals in `seconds`."""
        mode = self.mode
        decay = math.exp(-seconds / _MODE_HORIZON)
        self._all = [self._all[0] * decay + found, self._all[1] * decay + seconds]
        if self._judged:
            self._found = [f * decay for f in self._found]
            self._seconds = [t * decay for t in self._seconds]
            self._found[mode] += found
            self._seconds[mode] += seconds
        self.turns[mode] += 1

    @property
    def rates(self) -> list[float]:
        """The mean of each way's rate of new goals per second, as `pick` draws it."""
        prior = self._prior_seconds()
        return [round((_PRIOR_GOALS + self._found[m]) / (prior + self._seconds[m]), 2)
                for m in _MODES]

    def turn(self) -> None:
        """A turn of the algorithm begins: everything still open can be steered to."""
        self._steers, self._leads = _STEERS, _LEADS
        if self._known == len(self._reached) and not self._spent:
            return
        self._known, self._spent = len(self._reached), False
        left: dict[_Place, list[int]] = {}
        asked = self.asked
        computed = self._computed
        for goal in self._goals.all - self._reached:
            if asked.get(goal, 0) < _CALLS and (goal[1], goal[2]) not in computed:
                left.setdefault((goal[1], goal[2]), []).append(goal[3])
        self._left = left
        self._way = None

    def begin(self) -> None:
        """A derivation begins."""
        self._steers, self._leads = _STEERS, _LEADS

    @contextlib.contextmanager
    def paused(self) -> Iterator[None]:
        """Leave the derivations inside the block to chance (samples that estimate what
        the grammar derives by itself)."""
        self._paused += 1
        try:
            yield
        finally:
            self._paused -= 1

    def places(self, grammar: Grammar) -> dict[int, _Place]:
        """The place (`goals.py`) of each alternative and repetition of `grammar`, by
        the node's id.

        A class's grammar is a copy of the specification's with some rules specialized;
        a rule that reads as the specification's does (as many nodes, and at every place
        of an alternative one of as many options) has its places, any other has none.
        """
        kept = grammar.__dict__.get("_tablao_places")
        if kept is not None and kept[0] is self._goals and kept[1] == len(grammar.rules):
            return kept[2]
        found: dict[int, _Place] = {}
        for symbol, rule in grammar.rules.items():
            name = symbol.name()
            nodes = rule_nodes(rule)
            if self._goals.sizes.get(name) != len(nodes):
                continue
            own: dict[int, _Place] = {}
            for place, node in enumerate(nodes):
                written = self._goals.node(name, place)
                if isinstance(node, Alternative):
                    if not isinstance(written, Alternative) or (
                            len(node.alternatives) != len(written.alternatives)):
                        break
                elif isinstance(node, Repetition) != isinstance(written, Repetition):
                    break
                elif not isinstance(node, Repetition):
                    continue
                own[id(node)] = (name, place)
            else:
                found.update(own)
        grammar.__dict__["_tablao_places"] = (self._goals, len(grammar.rules), found)
        return found

    def _far(self) -> dict[str, tuple[int, str]]:
        """For every rule from which one with something left is derived, the steps to the
        nearest such rule and its name."""
        if self._way is None:
            led = self._led
            way = {name: (0, name) for name in {place[0] for place, left in
                                                self._left.items() if left}
                   if led.get(name, 0) < _LED}
            level = list(way)
            while level:
                above = []
                for name in level:
                    steps, source = way[name]
                    for parent in self._parents.get(name, ()):
                        if parent not in way:
                            way[parent] = (steps + 1, source)
                            above.append(parent)
                level = above
            self._way = way
        return self._way

    def _leading(self, names: frozenset[str]) -> tuple[int, str] | None:
        """The nearest rule with something left that one of `names` derives, with the
        steps to it, if there is one."""
        way = self._far()
        found = [way[name] for name in names if name in way]
        return min(found) if found else None

    def _take(self, place: _Place, kind: str, value: int) -> None:
        left = self._left[place]
        left.remove(value)
        goal = (kind, place[0], place[1], value)
        self.asked[goal] = self.asked.get(goal, 0) + 1
        self._steers -= 1
        self._spent = True
        if not left:
            # The place has nothing left for this turn: its rule may lead nowhere now.
            self._way = None
        self.steered += 1

    def option(self, node: Alternative, grammar: Grammar, max_nodes: int) -> Node | None:
        """The option of `node` a derivation with `max_nodes` to spend is steered or led
        to, or None where it is left to chance."""
        if (self._paused or not self._left or self.mode == _CHANCE
                or self._steers <= 0 and self._leads <= 0):
            return None
        place = self.places(grammar).get(id(node))
        if place is None:
            return None
        # As Fandango chooses: among the options the nodes left can still complete.
        near = [option for option, alternative in enumerate(node.alternatives)
                if alternative.distance_to_completion < max_nodes]
        left = self._left.get(place)
        if left and self._steers > 0:
            fresh = [option for option in near if option in left]
            if fresh:
                option = random.choice(fresh)
                self._take(place, "a", option)
                return node.alternatives[option]
        if self._leads <= 0 or len(near) < 2 or self.mode != _LEAD:
            return None
        names = self._names[place]
        ways = [(self._leading(names[option]), option) for option in near]
        found = [(way, option) for way, option in ways if way is not None]
        if not found:
            return None
        steps = min(way[0] for way, _option in found)
        best = [(way, option) for way, option in found if way[0] == steps]
        if len(best) == len(near):
            return None  # every option leads as near: chance decides
        way, option = random.choice(best)
        self._lead(way[1])
        return node.alternatives[option]

    def _lead(self, source: str) -> None:
        self._leads -= 1
        self.led += 1
        led = self._led[source] = self._led.get(source, 0) + 1
        if led >= _LED:
            self._way = None

    def count(self, node: Repetition, grammar: Grammar) -> int | None:
        """The number of iterations a derivation gives `node` where it is steered or led,
        or None where it is left to chance."""
        if (self._paused or not self._left or self.mode == _CHANCE
                or node.bounds_constraint is not None):
            return None
        if self._steers <= 0 and self._leads <= 0:
            return None
        place = self.places(grammar).get(id(node))
        if place is None:
            return None
        low, high = node.min, node.max
        left = self._left.get(place)
        if left and self._steers > 0:
            fresh = [kind for kind in left if low <= kind <= high]
            if fresh:
                kind = random.choice(fresh)
                self._take(place, "r", kind)
                return kind if kind < 2 else random.randint(2, max(2, min(high, _SEVERAL)))
        if self._leads <= 0 or low > 0 or high < 1 or self.mode != _LEAD:
            return None
        way = self._leading(self._names[place][0])
        if way is None:
            return None
        self._lead(way[1])
        return random.randint(1, max(1, min(high, _SEVERAL)))


def _named(node: Node) -> frozenset[str]:
    """The nonterminals that a rule's node names."""
    return frozenset(inner.symbol.name() for inner in rule_nodes(node)
                     if isinstance(inner, NonTerminalNode))


# The guide of the open block; `Alternative.fuzz`, `Repetition.fuzz` and `Grammar.fuzz` as
# they were before it; and the blocks open.
_guide: Guide | None = None
_choose: Callable[..., None] | None = None
_repeat: Callable[..., None] | None = None
_derive: Callable[..., Any] | None = None
_open = 0


def _steered(self: Alternative, parent: Any, grammar: Grammar, max_nodes: int = 100,
             in_message: bool = False) -> None:
    guide = _guide
    if guide is not None:
        chosen = guide.option(self, grammar, max_nodes)
        if chosen is not None:
            chosen.fuzz(parent, grammar, max_nodes, in_message)
            return
    assert _choose is not None
    _choose(self, parent, grammar, max_nodes, in_message)


def _counted(self: Repetition, parent: Any, grammar: Grammar, max_nodes: int = 100,
             in_message: bool = False, override_current_iteration: int | None = None,
             override_starting_repetition: int = 0,
             override_iterations_to_perform: int | None = None) -> None:
    guide = _guide
    if guide is not None and override_iterations_to_perform is None:
        override_iterations_to_perform = guide.count(self, grammar)
        if override_iterations_to_perform is not None:
            override_starting_repetition = 0
    assert _repeat is not None
    _repeat(self, parent, grammar, max_nodes, in_message, override_current_iteration,
            override_starting_repetition, override_iterations_to_perform)


def _begun(self: Grammar, *args: Any, **kwargs: Any) -> Any:
    if _guide is not None:
        _guide.begin()
    assert _derive is not None
    return _derive(self, *args, **kwargs)


@contextlib.contextmanager
def guided(guide: Guide | None) -> Iterator[None]:
    """Steer the derivations inside the block with `guide` (None: leave them alone).

    The methods that derive are the classes', so the blocks count themselves as
    `ladder.direct` does: the first one opened puts the steering in and the last one
    closed takes it out. The guide is that of the block opened last.
    """
    global _guide, _choose, _repeat, _derive, _open
    if guide is None:
        yield
        return
    before = _guide
    if _open == 0:
        _choose, _repeat, _derive = Alternative.fuzz, Repetition.fuzz, Grammar.fuzz
        Alternative.fuzz = _steered  # type: ignore[method-assign,assignment]
        Repetition.fuzz = _counted  # type: ignore[method-assign,assignment]
        Grammar.fuzz = _begun  # type: ignore[method-assign,assignment]
    _open += 1
    _guide = guide
    try:
        yield
    finally:
        _guide = before
        _open -= 1
        if _open == 0:
            if Alternative.fuzz is _steered:
                Alternative.fuzz = _choose  # type: ignore[method-assign,assignment]
            if Repetition.fuzz is _counted:
                Repetition.fuzz = _repeat  # type: ignore[method-assign,assignment]
            if Grammar.fuzz is _begun:
                Grammar.fuzz = _derive  # type: ignore[method-assign,assignment]
            _choose = _repeat = _derive = None
