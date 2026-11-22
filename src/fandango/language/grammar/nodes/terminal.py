import functools
import random
import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import exrex

import fandango.language.grammar.nodes as nodes
from fandango.errors import FandangoValueError
from fandango.language.grammar.has_settings import HasSettings
from fandango.language.grammar.nodes.node import Node, NodeType
from fandango.language.symbols import Symbol, Terminal
from fandango.language.tree import DerivationTree
from fandango.language.tree_value import TreeValueType
from fandango.logger import LOGGER

if TYPE_CHECKING:
    import fandango.language.grammar.node_visitors


def _expand_classes(parsed: Any) -> list[Any]:
    """A parsed pattern (an `re` parser `SubPattern`, which is not a `Sequence`, or a list of
    its items) with each character class turned into an alternation of its
    characters, in the order exrex lists them. exrex draws a class member with one `choice`
    over that list, which it builds anew on every draw; drawing an alternative is one `choice`
    over a list of the same length, so the draws and the result are the same."""
    sre = exrex.sre_parse
    expanded = []
    for op, av in parsed:
        if op == sre.IN:
            members = exrex._in(av)  # type: ignore [no-untyped-call]
            if all(isinstance(m, str) and len(m) == 1 for m in members):
                op, av = sre.BRANCH, (None, [[(sre.LITERAL, ord(m))] for m in members])
        elif op == sre.MAX_REPEAT or op == sre.MIN_REPEAT:
            av = (av[0], av[1], _expand_classes(av[2]))
        elif op == sre.BRANCH:
            av = (av[0], [_expand_classes(alternative) for alternative in av[1]])
        elif op == sre.SUBPATTERN:
            av = (*av[:3], _expand_classes(av[3]))
        elif op == sre.ASSERT:
            av = (av[0], _expand_classes(av[1]))
        expanded.append((op, av))
    return expanded


@functools.cache
def _parsed_regex(pattern: str) -> list[Any]:
    return _expand_classes(exrex.parse(pattern))  # type: ignore [no-untyped-call]


def _getone(pattern: str) -> str:
    """`exrex.getone(pattern)`, parsing each pattern only once (`_expand_classes`). Drawing a
    string reads the parsed pattern without changing it."""
    return exrex._randone(_parsed_regex(pattern), 20)  # type: ignore [no-untyped-call, no-any-return]


class TerminalNode(Node):
    def __init__(
        self,
        symbol: Terminal,
        grammar_settings: Sequence[HasSettings],
    ):
        self.symbol = symbol
        super().__init__(
            NodeType.TERMINAL, grammar_settings, distance_to_completion=1.0
        )

    def to_symbol(self) -> Symbol:
        return self.symbol

    def fuzz(
        self,
        parent: DerivationTree,
        grammar: "fandango.language.grammar.grammar.Grammar",
        max_nodes: int = 100,
        in_message: bool = False,
    ) -> None:
        repetitions = 1
        # Gmutator mutation (1a)
        if random.random() < self.settings.get("terminal_should_repeat"):
            if random.random() < 0.5:
                repetitions = 0
                return  # nop, don't add a node
            else:
                repetitions = nodes.MAX_REPETITIONS
        for _ in range(repetitions):
            if not self.symbol.is_regex:
                parent.add_child(DerivationTree(self.symbol))
            else:

                def get_one(pattern: str) -> str:
                    # Gmutator mutation (3)
                    if random.random() < self.settings.get("invert_regex"):
                        attempts = 0
                        while attempts < self.settings.get("max_out_of_regex_tries"):
                            attempt = exrex.getone(".*")  # type: ignore [no-untyped-call] # exrex doesn't provide types
                            assert isinstance(attempt, str)
                            if not re.match(pattern, attempt):
                                return attempt
                            attempts += 1
                        LOGGER.warning(
                            f"Failed to generate a non-matching regex: {pattern}, falling back to matching regex"
                        )

                    res = _getone(pattern)
                    assert isinstance(res, str)
                    return res

                instance: str | bytes
                if self.symbol.is_type(TreeValueType.BYTES):
                    # Exrex can't do bytes, so we decode to str and back
                    pattern = self.symbol.value().to_string("latin-1")
                    instance = get_one(pattern).encode("latin-1")
                elif self.symbol.is_type(TreeValueType.STRING):
                    instance = get_one(str(self.symbol.value()))
                else:
                    raise FandangoValueError(
                        f"Unsupported type: {self.symbol.value().type_}"
                    )
                parent.add_child(DerivationTree(Terminal(instance)))

    def accept(
        self,
        visitor: "fandango.language.grammar.node_visitors.node_visitor.NodeVisitor[fandango.language.grammar.node_visitors.node_visitor.AggregateType, fandango.language.grammar.node_visitors.node_visitor.ResultType]",
    ) -> Any:  # should be ResultType, beartype falls on its face
        return visitor.visitTerminalNode(self)

    def format_as_spec(self) -> str:
        return self.symbol.format_as_spec()

    def __eq__(self, other: object) -> bool:
        return isinstance(other, TerminalNode) and self.symbol == other.symbol

    def __hash__(self) -> int:
        return hash(self.symbol)
