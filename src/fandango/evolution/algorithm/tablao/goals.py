"""What an output takes of a grammar's rules: options and numbers of iterations.

A grammar edge (a parent and a child nonterminal) says that a rule was used, not how. Two
outputs with the same edges can differ in what a study of coverage counts one by one:

- an option of an alternative, also where the options are literals (`'a' | 'b'`) or
  sequences of the same nonterminals;
- a number of iterations of a repetition, as none, one or several: `<chunk>*` with no
  chunk, with one and with more than one are three different uses of the rule.

`Goals` lists these for the rules reachable from the start symbol and reads them off an
output. A tree does not record which option or how many iterations a node took, so the
node's children are matched against its rule: options in the order they are written, each
repetition as long as it can be. A node whose children have no such derivation (a rule
that was mended by hand, or one that would take too long to match) counts for nothing.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.char_set import CharSet
from fandango.language.grammar.nodes.node import Node
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.repetition import Repetition
from fandango.language.grammar.nodes.terminal import TerminalNode
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.symbols.terminal import Terminal, _compile
from fandango.language.tree import DerivationTree
from fandango.language.tree_value import TreeValueType

# An option: ("a", rule, node, option). Iterations: ("r", rule, node, 0, 1 or 2 for several).
# `node` is the place of the alternative or repetition among the nodes of its rule.
Goal = tuple[str, str, int, int]

_BITS = TreeValueType.TRAILING_BITS_ONLY
# Derivation steps tried for one node before it is given up.
_STEPS = 20_000
# The longest list of children whose derivation is kept for the next node like it, and the
# number of derivations kept.
_KEPT_CHILDREN = 64
_KEPT = 50_000

_NONE: frozenset[Goal] = frozenset()
_Shape = tuple[Any, ...]


class _TooHard(Exception):
    pass


class Goals:
    """The options and iteration counts of a grammar, and those an output takes."""

    def __init__(self, grammar: Grammar, start: str = "<start>") -> None:
        rules = {symbol.name(): rule for symbol, rule in grammar.rules.items()}
        below = {
            name: {
                node.symbol.name()
                for node in rule_nodes(rule)
                if isinstance(node, NonTerminalNode)
            }
            for name, rule in rules.items()
        }
        reachable: set[str] = set()
        pending = [start]
        while pending:
            name = pending.pop()
            if name not in reachable and name in below:
                reachable.add(name)
                pending.extend(below[name])
        self.all: set[Goal] = set()
        self._node: dict[tuple[str, int], Node] = {}
        # The number of nodes of each rule, by which a copy of the rule is known (`guide.py`).
        self.sizes: dict[str, int] = {}
        # The rules that hold an alternative or a repetition, each as a shape of its own
        # with the terminals it names. Tablao swaps nodes of the grammar for nodes that
        # draw their counts first (`repetition.py`); a shape stays as the rule was read.
        self._busy: dict[str, tuple[_Shape, list[Node]]] = {}
        for name in sorted(reachable):
            nodes = rule_nodes(rules[name])
            self.sizes[name] = len(nodes)
            places: dict[int, int] = {}
            for place, node in enumerate(nodes):
                if isinstance(node, (Alternative, Repetition)):
                    places[id(node)] = place
                    self._node[name, place] = node
                if isinstance(node, Alternative):
                    self.all.update(
                        ("a", name, place, option)
                        for option in range(len(node.alternatives))
                    )
                elif isinstance(node, Repetition):
                    low, high = _bounds(node)
                    self.all.update(
                        ("r", name, place, count)
                        for count in (0, 1, 2)
                        if low <= count <= high
                    )
            if places:
                terminals: list[Node] = [
                    node for node in nodes if isinstance(node, (TerminalNode, CharSet))
                ]
                numbers = {id(node): number for number, node in enumerate(terminals)}
                self._busy[name] = (_shape(rules[name], places, numbers), terminals)
        self._kept: dict[tuple[Any, ...], frozenset[Goal]] = {}
        self._steps = 0
        # The latest tree read, with what it takes: an output is asked about twice.
        self._latest: tuple[DerivationTree, set[Goal]] | None = None

    def of(self, tree: DerivationTree) -> set[Goal]:
        """The options and iteration counts that the nodes of `tree` take."""
        if self._latest is not None and self._latest[0] is tree:
            return self._latest[1]
        found: set[Goal] = set()
        busy = self._busy
        pending = [tree]
        while pending:
            node = pending.pop()
            symbol = node.symbol
            if not isinstance(symbol, NonTerminal):
                continue
            children = node.children
            if symbol.name() in busy:
                found |= self._taken(symbol.name(), children)
            pending.extend(children)
        self._latest = (tree, found)
        return found

    def at(self, node: DerivationTree) -> frozenset[Goal]:
        """The options and iteration counts that `node` itself takes in its rule."""
        symbol = node.symbol
        if not isinstance(symbol, NonTerminal) or symbol.name() not in self._busy:
            return _NONE
        return self._taken(symbol.name(), node.children)

    def node(self, name: str, place: int) -> Node | None:
        """The alternative or repetition at `place` of the rule `name`, if there is one."""
        return self._node.get((name, place))

    def describe(self, goal: Goal) -> str:
        """A goal in words: `<rule>: (<a> | <b>) option <b>`, `<rule>: <c>* several`."""
        _kind, name, place, value = goal
        node = self._node[name, place]
        if isinstance(node, Alternative):
            return (
                f"{name}: {node.format_as_spec()} option "
                f"{node.alternatives[value].format_as_spec()}"
            )
        return f"{name}: {node.format_as_spec()} {('none', 'one', 'several')[value]}"

    def _taken(self, name: str, children: list[DerivationTree]) -> frozenset[Goal]:
        shape, terminals = self._busy[name]
        # Per child its nonterminal's name, or None and its terminal: a terminal of the
        # rule is compared with a child only where a derivation puts it.
        names: list[str | None] = []
        leaves: list[Any] = []
        key: list[Any] = [name]
        for child in children:
            symbol = child.symbol
            if isinstance(symbol, NonTerminal):
                names.append(symbol.name())
                leaves.append(None)
                key.append(names[-1])
            else:
                names.append(None)
                leaves.append(symbol if isinstance(symbol, Terminal) else None)
                # The value with its bits: a terminal of single bits has no bytes.
                key.append((0, getattr(symbol, "_value", None)))
        keep = len(names) <= _KEPT_CHILDREN
        if keep:
            try:
                kept = self._kept.get(tuple(key))
            except TypeError:
                keep, kept = False, None  # a value that cannot be a key
            if kept is not None:
                return kept
        self._steps = 0
        found = _NONE
        try:
            for end, events in self._derive(shape, name, terminals, names, leaves, 0):
                if end == len(names):
                    # A repetition of three at least has no count among none, one and
                    # several that its bounds allow: what it takes is no goal.
                    found = events if events <= self.all else events & self.all
                    break
        except _TooHard:
            pass  # too many ways to read the children: the node counts for no goal
        if keep and len(self._kept) < _KEPT:
            self._kept[tuple(key)] = found
        return found

    def _derive(
        self,
        shape: _Shape,
        name: str,
        terminals: list[Node],
        names: list[str | None],
        leaves: list[Any],
        at: int,
    ) -> Iterator[tuple[int, frozenset[Goal]]]:
        """Each way `shape` derives the children from `at` on: where it ends, and the
        options and iteration counts it takes."""
        self._steps += 1
        if self._steps > _STEPS:
            raise _TooHard
        kind = shape[0]
        if kind == "n":
            if at < len(names) and names[at] == shape[1]:
                yield at + 1, _NONE
        elif kind == "t":
            if (
                at < len(names)
                and leaves[at] is not None
                and _fits(terminals[shape[1]], leaves[at])
            ):
                yield at + 1, _NONE
        elif kind == "a":
            for option, inner in enumerate(shape[2]):
                for end, events in self._derive(
                    inner, name, terminals, names, leaves, at
                ):
                    yield end, events | {("a", name, shape[1], option)}
        elif kind == "c":
            yield from self._sequence(shape[1], 0, name, terminals, names, leaves, at)
        else:
            yield from self._repeated(shape, name, terminals, names, leaves, at)

    def _sequence(
        self,
        shapes: tuple[Any, ...],
        index: int,
        name: str,
        terminals: list[Node],
        names: list[str | None],
        leaves: list[Any],
        at: int,
    ) -> Iterator[tuple[int, frozenset[Goal]]]:
        if index == len(shapes):
            yield at, _NONE
            return
        for middle, first in self._derive(
            shapes[index], name, terminals, names, leaves, at
        ):
            for end, rest in self._sequence(
                shapes, index + 1, name, terminals, names, leaves, middle
            ):
                yield end, first | rest

    def _repeated(
        self,
        shape: _Shape,
        name: str,
        terminals: list[Node],
        names: list[str | None],
        leaves: list[Any],
        at: int,
    ) -> Iterator[tuple[int, frozenset[Goal]]]:
        _kind, place, low, high, inner = shape
        if inner[0] in "nt":
            # A run of one symbol is counted, not derived element by element: the payload
            # of a packet is a thousand bytes under one repetition.
            most = len(names) if high == float("inf") else min(len(names), at + high)
            end = at
            if inner[0] == "n":
                wanted = inner[1]
                while end < most and names[end] == wanted:
                    end += 1
            else:
                terminal = terminals[inner[1]]
                while (
                    end < most
                    and leaves[end] is not None
                    and _fits(terminal, leaves[end])
                ):
                    end += 1
            self._steps += end - at
            for stop in range(end, at + low - 1, -1):
                yield stop, frozenset({("r", name, place, min(stop - at, 2))})
            return
        # The derivations still to try of each iteration taken, where each one ends, and
        # what each one takes.
        ways: list[Iterator[tuple[int, frozenset[Goal]]]] = []
        ends = [at]
        events: list[frozenset[Goal]] = []
        while True:
            while len(ways) < high:
                way = self._derive(inner, name, terminals, names, leaves, ends[-1])
                step = _forward(way, ends[-1])
                if step is None:
                    break
                ways.append(way)
                ends.append(step[0])
                events.append(step[1])
            while True:
                if len(ways) >= low:
                    yield (
                        ends[-1],
                        _NONE.union(*events) | {("r", name, place, min(len(ways), 2))},
                    )
                if not ways:
                    return
                way = ways.pop()
                ends.pop()
                events.pop()
                step = _forward(way, ends[-1])
                if step is not None:
                    ways.append(way)
                    ends.append(step[0])
                    events.append(step[1])
                    break


def _shape(node: Node, places: dict[int, int], numbers: dict[int, int]) -> _Shape:
    """A rule's node as the reader keeps it: ("n", name), ("t", number of the terminal),
    ("a", place, options), ("c", items) or ("r", place, fewest, most, what is repeated)."""
    if isinstance(node, NonTerminalNode):
        return ("n", node.symbol.name())
    if isinstance(node, (TerminalNode, CharSet)):
        return ("t", numbers[id(node)])
    if isinstance(node, Alternative):
        return (
            "a",
            places[id(node)],
            tuple(_shape(option, places, numbers) for option in node.alternatives),
        )
    if isinstance(node, Repetition):
        low, high = _bounds(node)
        return ("r", places[id(node)], low, high, _shape(node.node, places, numbers))
    return ("c", tuple(_shape(item, places, numbers) for item in node.children()))


def _forward(
    way: Iterator[tuple[int, frozenset[Goal]]], at: int
) -> tuple[int, frozenset[Goal]] | None:
    """The next derivation of `way` that ends after `at` (an iteration takes a child)."""
    for step in way:
        if step[0] > at:
            return step
    return None


def rule_nodes(rule: Node) -> list[Node]:
    """The nodes of a rule's right-hand side, in the order that gives a goal its place."""
    pending, found = [rule], []
    while pending:
        node = pending.pop()
        found.append(node)
        if not isinstance(node, NonTerminalNode):
            pending.extend(node.children())
    return found


def _bounds(repetition: Repetition) -> tuple[int, int | float]:
    """The fewest and the most iterations a repetition takes; a computed bound allows any."""
    if repetition.bounds_constraint is not None:
        return 0, float("inf")
    high = repetition.internal_max
    return repetition.min, float("inf") if high is None else high


def _fits(node: Node, leaf: Terminal) -> bool:
    """Whether a tree's terminal `leaf` is a value of the grammar's terminal `node`."""
    value = leaf._value
    try:
        if isinstance(node, CharSet):
            return not value.is_type(_BITS) and value.to_string() in node.chars
        assert isinstance(node, TerminalNode)
        terminal = node.symbol
        mine = terminal._value
        if mine.is_type(_BITS) or value.is_type(_BITS):
            return (
                mine.is_type(_BITS) and value.is_type(_BITS) and int(mine) == int(value)
            )
        word = (
            value.to_bytes()
            if value.is_type(TreeValueType.BYTES)
            else value.to_string()
        )
        text, word = terminal._align_type(word)
        if terminal.is_regex:
            return _compile(text).fullmatch(word) is not None
        return bool(text == word)
    except Exception:
        return False
