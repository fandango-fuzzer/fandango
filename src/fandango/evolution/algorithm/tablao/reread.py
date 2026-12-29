"""
Read a repaired value back into a tree along the tree it was repaired from.

The function of a repair constraint (`repairs.py`) gets a tree and returns bytes. Parsing them
from scratch works out again a structure that is mostly known, and took most of the time of a
specification with such a function. `reread` follows the grammar over the new value instead and
takes the choices of the old tree first, so each byte is read about once. A computed count
(`<byte>{int.from_bytes(bytes(<length>), "big")}`) is read from the part of the tree that is
already there, as the parser does.

A tree is returned only if the grammar's terminals and counts match all of the value, so it is a
derivation of it. If the walk does not get through, the value goes to the parser: an earlier
choice may have to change for a later part to fit, and the walk does not go back that far.
`underivable` tells the values for which no other choice was left to try.
"""

from __future__ import annotations

import math
from typing import Any

from fandango.evolution.algorithm.tablao.ladder import _Check, _check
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

# Grammar nodes looked at per unit of the value, and on top of it, before the parser takes over.
_STEPS_PER_UNIT = 32
_STEPS = 2000


def reread(grammar: Grammar, old: DerivationTree, value: Any) -> DerivationTree | None:
    """The tree of `value` as the symbol of `old`, or None if only a parser can tell."""
    if isinstance(value, bytearray):
        value = bytes(value)
    if type(value) not in (bytes, str) or not value:
        return None
    symbol = old.symbol
    if not isinstance(symbol, NonTerminal) or symbol in grammar.generators:
        return None
    root = DerivationTree(symbol)
    try:
        end = _Reader(grammar, value).rule(root, 0, old)
    except (_Unread, RecursionError):
        return None
    return root if end == len(value) else None


def underivable(grammar: Grammar, old: DerivationTree, value: Any) -> bool:
    """Whether `value` is certainly no derivation of the symbol of `old`: the walk fails and
    had no other way at any point. False if it fits, or if only a parser can tell."""
    if isinstance(value, bytearray):
        value = bytes(value)
    if type(value) not in (bytes, str) or not value:
        return False
    symbol = old.symbol
    if not isinstance(symbol, NonTerminal) or symbol in grammar.generators:
        return False
    reader = _Reader(grammar, value, certain=True)
    try:
        end = reader.rule(DerivationTree(symbol), 0, old)
    except (_Unread, RecursionError):
        return False
    return end != len(value)


class _Unread(Exception):
    """The value or the grammar needs the parser."""


class _Old:
    """The children of an old node, handed out by symbol in their order."""

    def __init__(self, node: DerivationTree | None) -> None:
        self.node = node
        self._left: dict[Any, list[DerivationTree]] = {}
        for child in reversed(node.children) if node is not None else ():
            self._left.setdefault(child.symbol, []).append(child)

    def take(self, symbol: NonTerminal) -> DerivationTree | None:
        left = self._left.get(symbol)
        return left.pop() if left else None


class _Reader:
    """One walk over `word`. Each method reads a part of the grammar from a position, adds the
    trees to `parent`, and returns the position after it, or None if the part does not fit.
    With `certain`, a point where the walk could also go on another way raises `_Unread`."""

    def __init__(
        self, grammar: Grammar, word: bytes | str, certain: bool = False
    ) -> None:
        self._certain = certain
        self._grammar = grammar
        self._word = word
        self._left = _STEPS + _STEPS_PER_UNIT * len(word)
        self._checks: dict[int, _Check] = {}

    def rule(
        self, node: DerivationTree, at: int, old: DerivationTree | None
    ) -> int | None:
        """The rule of `node`, which has no children yet; `old` is the node it repairs."""
        rule = self._grammar.rules.get(node.nonterminal)
        if rule is None:
            raise _Unread
        return self._part(rule, at, node, _Old(old), top=True)

    def _part(
        self, part: Node, at: int, parent: DerivationTree, old: _Old, top: bool = False
    ) -> int | None:
        self._left -= 1
        if self._left < 0:
            raise _Unread
        if isinstance(part, TerminalNode):
            return self._terminal(part, at, parent)
        if isinstance(part, NonTerminalNode):
            if part.symbol in self._grammar.generators or part.sender is not None:
                raise _Unread
            child = DerivationTree(part.symbol)
            parent.add_child(child)
            return self.rule(child, at, old.take(part.symbol))
        if isinstance(part, Concatenation):
            end: int | None = at
            for item in part.nodes:
                assert end is not None
                end = self._part(item, end, parent, old)
                if end is None:
                    return None
            return end
        if isinstance(part, Repetition):
            return self._repetition(part, at, parent, old)
        if isinstance(part, Alternative) and not part.is_permutation:
            return self._alternative(part, at, parent, old, top)
        raise _Unread

    def _check(self, node: TerminalNode) -> _Check:
        check = self._checks.get(id(node))
        if check is None:
            check = _check(node.symbol)
            if check is None or check[0] is not type(self._word):
                raise _Unread  # bits, an empty terminal, or one of the other type
            self._checks[id(node)] = check
        return check

    def _terminal(
        self, node: TerminalNode, at: int, parent: DerivationTree
    ) -> int | None:
        _kind, fits, width = self._check(node)
        if width is None:
            if self._certain:
                raise _Unread  # the expression may match less
            value = node.symbol._value
            pattern = (
                value.to_bytes() if isinstance(self._word, bytes) else value.to_string()
            )
            found = _compile(pattern).match(self._word, at)
            if found is None or found.end() == at:
                return None
            width = found.end() - at
        chunk = self._word[at : at + width]
        if len(chunk) != width or not fits(chunk):
            return None
        parent.add_child(DerivationTree(Terminal(chunk)))
        return at + width

    def _alternative(
        self,
        part: Alternative,
        at: int,
        parent: DerivationTree,
        old: _Old,
        top: bool,
    ) -> int | None:
        from fandango.evolution.algorithm.tablao.inference import _alternative_index

        choices = part.alternatives
        if (
            top
            and old.node is not None
            and not all(isinstance(choice, TerminalNode) for choice in choices)
        ):
            taken = _alternative_index(choices, old.node)
            if taken is not None:
                choices = [choices[taken], *choices[:taken], *choices[taken + 1 :]]
        before = len(parent.children)
        for index, choice in enumerate(choices):
            end = self._part(choice, at, parent, old)
            if end is not None:
                if self._certain:
                    for other in choices[index + 1 :]:
                        aside = DerivationTree(parent.symbol)
                        aside._parent = parent._parent
                        if self._part(other, at, aside, _Old(None)) is not None:
                            raise _Unread
                return end
            _cut(parent, before)
        return None

    def _repetition(
        self, part: Repetition, at: int, parent: DerivationTree, old: _Old
    ) -> int | None:
        low: Any = part.min
        high: Any = math.inf if isinstance(part, (Star, Plus)) else part.max
        if part.bounds_constraint is not None:
            try:
                low, _ = slot_bound(parent, len(parent.children), part)
                high, _ = slot_bound(parent, len(parent.children), part, upper=True)
            except Exception:
                raise _Unread from None
        part.iteration += 1
        iteration = part.iteration
        count = 0
        while count < high:
            before = len(parent.children)
            end = self._part(part.node, at, parent, old)
            if end is None or end == at:
                _cut(parent, before)
                break
            for child in parent.children[before:]:
                child.origin_repetitions.insert(0, (part.id, iteration, count))
            at = end
            count += 1
            if self._certain and count > low:
                raise _Unread  # fewer elements would do as well
        return at if count >= low else None


def _cut(parent: DerivationTree, length: int) -> None:
    if len(parent.children) > length:
        parent.set_children(parent.children[:length])
