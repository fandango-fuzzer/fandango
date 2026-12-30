"""
Read a repaired value back into a tree along the tree it was repaired from.

The function of a repair constraint (`repairs.py`) gets a tree and returns bytes. Parsing them
from scratch works out again a structure that is mostly known, and took most of the time of a
specification with such a function. `reread` walks the grammar over the new value instead, and at
every choice first goes the way the old tree went: the same alternative, as many elements, a
terminal of the same length. If the value is longer or shorter than before, the two are aligned
first (`_ends`), and a part that varies in length ends where its bytes in the old value did.

A computed count (`<byte>{int.from_bytes(bytes(<length>), "big")}`) is read from the part of the
tree that is already there, as the parser does. In an ambiguous grammar the walk finds a tree near
the old one, where a parser finds any: a CPIO name and its padding keep their border.

Where the first way does not get through, the walk goes back and takes others: first only one
other way in all, then a few, then any number of them. A wrong turn costs little this way, in a
grammar where nearly everything can follow (a PNG's unknown chunks). A walk that has looked at
every way and does not get through shows that the value has no derivation. The steps are bounded;
beyond that, and for what the walk does not know (bits, permutations, messages between parties),
the value goes to the parser.
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Callable, Iterator
from difflib import SequenceMatcher
from typing import Any

from fandango.evolution.algorithm.tablao.fold import regex_width
from fandango.evolution.algorithm.tablao.repetition import slot_bound
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.concatenation import Concatenation
from fandango.language.grammar.nodes.node import Node
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.repetition import Plus, Repetition, Star
from fandango.language.grammar.nodes.terminal import TerminalNode
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.symbols.terminal import Terminal, _compile
from fandango.language.tree import DerivationTree
from fandango.language.tree_value import BYTES_TO_STRING_ENCODING, TreeValueType

# Steps of the walk per unit of the value, and on top of it, before the parser takes over.
_STEPS_PER_UNIT = 32
_STEPS = 2000
# How many times a walk may leave the way tried first, walk after walk.
_DETOURS = (0, 1, 3, math.inf)
# The longest values that are aligned: it takes about 10 ms for 2,000 bytes.
_ALIGNED = 1 << 16
# How far ahead in the old tree the counterpart of a new node is looked for.
_AHEAD = 8

# Where a way through a part of the grammar ends: in the value, and in the old node's children.
_End = tuple[int, int]
# A terminal's test of a chunk of the value, and the least and the greatest length it can have.
_Test = tuple[Callable[[Any], bool], int, int | float]


def reread(
    grammar: Grammar, old: DerivationTree, value: Any
) -> tuple[DerivationTree | None, bool]:
    """The tree of `value` as the symbol of `old`, or None, and whether that is certain:
    (None, True) for a value that has no derivation, (None, False) if only a parser can tell.
    """
    if isinstance(value, bytearray):
        value = bytes(value)
    symbol = old.symbol
    if type(value) not in (bytes, str) or not isinstance(symbol, NonTerminal):
        return None, False
    reader = _Reader(grammar, value, _ends(old, value))
    try:
        for detours in _DETOURS:
            reader.detours, reader.skipped = detours, False
            root = DerivationTree(symbol)
            for end in reader.rule(root, 0, old):
                if end == len(value):
                    return root, True
            if not reader.skipped:
                return None, True
    except (_Unread, RecursionError):
        pass  # only a parser can tell
    return None, False


class _Unread(Exception):
    """The value or the grammar needs the parser."""


class _Level:
    """An element of a repetition: where it starts, and the ways to go on from there."""

    def __init__(self, start: _End, length: int, ways: list[bool]) -> None:
        self.start = start
        self.length = length  # of the parent's children
        self.ways = ways  # True: one element more; False: end here; the next one last
        self.elements: Iterator[_End] | None = None
        self.cost = 0  # of the way taken
        self.matched = False  # whether a way led on so far


class _Reader:
    """A walk over `word`. Each generator reads a part of the grammar from a position. For each
    way through, it leaves the trees among the children of `parent` and yields where it ends;
    asked for the next way, it first takes away what was added after its start.

    `detours` is how many times the walk may still take another way than the first that led on;
    `skipped` tells that there was one it did not take."""

    def __init__(
        self, grammar: Grammar, word: bytes | str, ends: dict[int, int] | None
    ) -> None:
        self.detours: int | float = 0
        self.skipped = False
        self._ends = ends
        self._grammar = grammar
        self._word = word
        self._left = _STEPS + _STEPS_PER_UNIT * len(word)
        self._tests: dict[int, _Test] = {}

    def rule(
        self, node: DerivationTree, at: int, old: DerivationTree | None
    ) -> Iterator[int]:
        """The rule of `node`, which has no children yet; `old` is the node it repairs."""
        rule = self._grammar.rules.get(node.nonterminal)
        if rule is None:
            raise _Unread
        for end, _ in self._part(rule, (at, 0), node, old, whole=True):
            yield end

    def _step(self) -> None:
        self._left -= 1
        if self._left < 0:
            raise _Unread

    def _leave(self, cost: int) -> bool:
        """Whether the walk may take a way of this cost, which it then pays for."""
        if cost > self.detours:
            self.skipped = True
            return False
        self.detours -= cost
        return True

    def _part(
        self,
        part: Node,
        start: _End,
        parent: DerivationTree,
        old: DerivationTree | None,
        whole: bool = False,
    ) -> Iterator[_End]:
        """`part`, which is the whole rule of `parent` if `whole` says so."""
        self._step()
        if isinstance(part, TerminalNode):
            return self._terminal(part, start, parent, old)
        if isinstance(part, NonTerminalNode) and part.sender is None:
            return self._nonterminal(part, start, parent, old)
        if isinstance(part, Concatenation):
            return self._concatenation(part, start, parent, old)
        if isinstance(part, Repetition):
            return self._repetition(part, start, parent, old)
        if isinstance(part, Alternative) and not part.is_permutation:
            return self._alternative(part, start, parent, old, whole)
        raise _Unread

    def _nonterminal(
        self,
        part: NonTerminalNode,
        start: _End,
        parent: DerivationTree,
        old: DerivationTree | None,
    ) -> Iterator[_End]:
        at, place = start
        length = len(parent.children)
        counterpart = None
        if old is not None:
            for index in range(place, min(place + _AHEAD, len(old.children))):
                if old.children[index].symbol == part.symbol:
                    counterpart, place = old.children[index], index + 1
                    break
        child = DerivationTree(part.symbol)
        parent.add_child(child)
        for end in self.rule(child, at, counterpart):
            yield end, place
            _cut(parent, length)
            parent.add_child(child)
        _cut(parent, length)

    def _concatenation(
        self,
        part: Concatenation,
        start: _End,
        parent: DerivationTree,
        old: DerivationTree | None,
    ) -> Iterator[_End]:
        items = part.nodes
        if not items:
            yield start
            return
        ways = [self._part(items[0], start, parent, old)]
        while ways:
            end = next(ways[-1], None)
            if end is None:
                ways.pop()
            elif len(ways) == len(items):
                yield end
            else:
                ways.append(self._part(items[len(ways)], end, parent, old))

    def _alternative(
        self,
        part: Alternative,
        start: _End,
        parent: DerivationTree,
        old: DerivationTree | None,
        whole: bool,
    ) -> Iterator[_End]:
        from fandango.evolution.algorithm.tablao.inference import _alternative_index

        choices = part.alternatives
        if old is not None and not all(isinstance(c, TerminalNode) for c in choices):
            taken = _alternative_index(choices, old) if whole else None
            if taken is None and start[1] < len(old.children):
                symbol = old.children[start[1]].symbol
                taken = next(
                    (i for i, c in enumerate(choices) if _opens(c) == symbol), None
                )
            if taken is not None:
                choices = [choices[taken], *choices[:taken], *choices[taken + 1 :]]
        cost = 0
        for choice in choices:
            if not self._leave(cost):
                return
            paid, matched = cost, False
            for end in self._part(choice, start, parent, old):
                matched = True
                yield end
            self.detours += paid
            if matched:
                cost = 1

    def _repetition(
        self,
        part: Repetition,
        start: _End,
        parent: DerivationTree,
        old: DerivationTree | None,
    ) -> Iterator[_End]:
        low: Any = part.min
        high: Any = math.inf if isinstance(part, (Star, Plus)) else part.max
        if part.bounds_constraint is not None:
            try:
                low, _ = slot_bound(parent, len(parent.children), part)
                high, _ = slot_bound(parent, len(parent.children), part, upper=True)
            except Exception:
                raise _Unread from None
        count, last = (0, None) if old is None else _elements(old, start[1], part.id)
        # Up to here, one element more is tried first: the old count or, if the value is aligned,
        # the place where the old elements end now.
        most: int | float = math.inf if old is None else count
        until: int | float = math.inf
        if self._ends is not None and last is not None:
            most, until = math.inf, self._ends[id(last)]
        part.iteration += 1
        iteration = part.iteration

        def level(at: _End, count: int) -> _Level:
            ways = [False] if count >= low else []
            if count < high:
                more_first = count < most and at[0] < until
                ways.insert(len(ways) if more_first else 0, True)
            return _Level(at, len(parent.children), ways)

        levels = [level(start, 0)]
        while levels:
            top = levels[-1]
            count = len(levels) - 1
            if top.elements is not None:
                end = next(top.elements, None)
                if end is None:
                    top.elements = None
                    self.detours += top.cost
                # An element of no length more than the count needs leads nowhere new.
                elif end[0] > top.start[0] or count < low:
                    top.matched = True
                    origin = (part.id, iteration, count)
                    for child in parent.children[top.length :]:
                        if origin not in child.origin_repetitions:
                            child.origin_repetitions.insert(0, origin)
                    levels.append(level(end, count + 1))
                continue
            top.cost = int(top.matched)
            if not top.ways or not self._leave(top.cost):
                levels.pop()
                continue
            _cut(parent, top.length)
            if top.ways.pop():
                top.elements = self._part(part.node, top.start, parent, old)
            else:
                top.matched = True
                yield top.start
                self.detours += top.cost

    def _terminal(
        self,
        node: TerminalNode,
        start: _End,
        parent: DerivationTree,
        old: DerivationTree | None,
    ) -> Iterator[_End]:
        test = self._tests.get(id(node))
        if test is None:
            test = self._tests[id(node)] = _test(node.symbol, type(self._word))
        fits, low, high = test
        at, place = start
        longest = int(min(high, len(self._word) - at))
        widths: Any = range(longest, low - 1, -1)
        if old is not None and place < len(old.children):
            counterpart = old.children[place]
            if counterpart.is_terminal:
                place += 1
                if low < high:
                    likely = [_length(counterpart, type(self._word))]
                    if self._ends is not None:
                        likely.insert(0, self._ends[id(counterpart)] - at)
                    widths = _first([w for w in likely if low <= w <= longest], widths)
        length = len(parent.children)
        cost = 0
        for width in widths:
            self._step()
            chunk = self._word[at : at + width]
            if fits(chunk):
                if not self._leave(cost):
                    return
                parent.add_child(DerivationTree(Terminal(chunk)))
                yield at + width, place
                _cut(parent, length)
                self.detours += cost
                cost = 1


def _first(likely: list[int], widths: range) -> Iterator[int]:
    yield from dict.fromkeys(likely)
    for width in widths:
        if width not in likely:
            yield width


def _ends(old: DerivationTree, value: bytes | str) -> dict[int, int] | None:
    """Where the parts of `old` end in `value`, by their ids, or None if it is as long as before
    (or too long to align): the parts are then taken to be as long as they were."""
    kind = type(value)
    leaves: list[tuple[DerivationTree, int]] = []  # each node with its end
    at = 0
    pending: list[tuple[DerivationTree, bool]] = [(old, False)]
    while pending:
        node, done = pending.pop()
        if done:
            leaves.append((node, at))
        elif node.is_terminal:
            width = _length(node, kind)
            if width < 0:
                return None
            at += width
            leaves.append((node, at))
        else:
            pending.append((node, True))
            pending.extend((child, False) for child in reversed(node.children))
    if at == len(value) or max(at, len(value)) > _ALIGNED:
        return None
    before = old.to_bytes() if kind is bytes else old.to_string()
    if len(before) != at:
        return None
    # The blocks both have in common; the last one is empty and stands at the ends of both.
    blocks = SequenceMatcher(None, before, value).get_matching_blocks()
    starts = [block.a for block in blocks]

    def moved(end: int) -> int:
        index = bisect_left(starts, end)  # the first block from `end` on
        if index and end <= blocks[index - 1].a + blocks[index - 1].size:
            block = blocks[index - 1]
            if end < block.a + block.size or blocks[index].a == end:
                # Inside a block; or at its end, where something was put in: the part that
                # ends here is as it was, and what is new belongs to the parts after it.
                return block.b + end - block.a
        # Between two blocks, by the distance from the second: what follows a part that varies
        # in length is mostly of a fixed one (a checksum).
        after = blocks[index]
        return max(0, after.b - (after.a - end))

    return {id(node): moved(end) for node, end in leaves}


def _cut(parent: DerivationTree, length: int) -> None:
    if len(parent.children) > length:
        parent.set_children(parent.children[:length])


def _opens(part: Node) -> Any:
    """The symbol of the nonterminal that `part` begins with, if it does."""
    while isinstance(part, Concatenation) and part.nodes:
        part = part.nodes[0]
    return part.symbol if isinstance(part, NonTerminalNode) else None


def _elements(
    old: DerivationTree, place: int, repetition: str
) -> tuple[int, DerivationTree | None]:
    """How many elements the repetition had among the children of `old` from `place` on, and the
    last node of them."""
    count, last = 0, None
    for child in old.children[place:]:
        index = next((o[2] for o in child.origin_repetitions if o[0] == repetition), -1)
        if index < 0:
            break
        count, last = max(count, index + 1), child
    return count, last


def _length(leaf: DerivationTree, kind: type) -> int:
    value = leaf.symbol.value()
    try:
        return len(value.to_bytes() if kind is bytes else value.to_string())
    except Exception:
        return -1


def _test(terminal: Terminal, kind: type) -> _Test:
    """How `terminal` matches a chunk of a value of type `kind`, as the parser does it: a string
    literal by its bytes, and a regular expression for strings on the decoded bytes."""
    value = terminal._value
    if not (value.is_type(TreeValueType.BYTES) or value.is_type(TreeValueType.STRING)):
        raise _Unread  # bits, or no terminal of its own
    try:
        if not terminal.is_regex:
            text = value.to_bytes() if kind is bytes else value.to_string()
            return text.__eq__, len(text), len(text)
        raw = value.is_type(TreeValueType.BYTES)
        pattern = _compile(
            value.to_bytes() if raw and kind is bytes else value.to_string()
        )
    except Exception:
        raise _Unread from None
    low: int = 0
    high: int | float = math.inf
    try:
        low, high = regex_width(value.to_bytes() if raw else value.to_string())
    except Exception:
        pass  # any length
    if raw or kind is str:
        return lambda chunk: pattern.fullmatch(chunk) is not None, low, high
    return (
        lambda chunk: (
            pattern.fullmatch(chunk.decode(BYTES_TO_STRING_ENCODING)) is not None
        ),
        low,
        high,
    )
