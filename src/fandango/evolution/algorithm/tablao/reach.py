"""
Which nonterminals the symbols of a grammar derive, worked out once per grammar.

Inference and the local search ask, for one symbol after another of every class's grammar,
which symbols it derives. Walking the rules anew for each question is quadratic in the size
of the grammar: on PHP, with 510 rules and some dozens of class grammars, it took most of the
54 seconds before the first output. Here the rules are read once, and the answers for all
symbols follow from the grammar's strongly connected components.
"""

from __future__ import annotations

from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.symbols.non_terminal import NonTerminal


class Graph:
    """The nonterminals each rule names (`direct`) and those each symbol derives."""

    def __init__(self, grammar: Grammar) -> None:
        self.rules = len(grammar.rules)
        self.direct: dict[NonTerminal, tuple[NonTerminal, ...]] = {}
        for symbol, rule in grammar.rules.items():
            named: dict[NonTerminal, None] = {}
            nodes = [rule]
            while nodes:
                node = nodes.pop()
                if isinstance(node, NonTerminalNode):
                    named[node.symbol] = None
                nodes.extend(node.children())
            self.direct[symbol] = tuple(named)
        self._defined = frozenset(self.direct)
        self._below = self._components()
        self._reach: dict[NonTerminal, frozenset[NonTerminal]] = {}
        self._names: dict[NonTerminal, frozenset[str]] = {}
        # What inference has worked out from the graph (`inference._unbounded`,
        # `inference._occurrences`).
        self.unbounded: frozenset[NonTerminal] | None = None
        self.occurrences: dict[NonTerminal, dict[NonTerminal, float]] = {}
        # The most and the least each symbol occurs in a derivation of a start symbol
        # (`inference._most`, `fold._min_occurrences`): inference and folding ask for them
        # for one grammar many times over (1.6 of the 7 seconds of PHP's inference).
        self.most: dict[NonTerminal, dict[NonTerminal, float]] = {}
        self.least: dict[NonTerminal, dict[NonTerminal, float]] = {}

    def _components(self) -> dict[NonTerminal, frozenset[NonTerminal]]:
        """For every symbol, itself and all it derives. The symbols of one strongly
        connected component derive the same ones and share one set; Tarjan's algorithm
        gives a component after those it leads to, so their sets are there to take."""
        direct = self.direct
        below: dict[NonTerminal, frozenset[NonTerminal]] = {}
        index: dict[NonTerminal, int] = {}
        low: dict[NonTerminal, int] = {}
        waiting: list[NonTerminal] = []
        on: set[NonTerminal] = set()
        for root in direct:
            if root in index:
                continue
            index[root] = low[root] = len(index)
            waiting.append(root)
            on.add(root)
            work = [(root, iter(direct[root]))]
            while work:
                node, rest = work[-1]
                deeper = False
                for following in rest:
                    if following not in index:
                        index[following] = low[following] = len(index)
                        waiting.append(following)
                        on.add(following)
                        work.append((following, iter(direct.get(following, ()))))
                        deeper = True
                        break
                    if following in on:
                        low[node] = min(low[node], index[following])
                if deeper:
                    continue
                work.pop()
                if work:
                    parent = work[-1][0]
                    low[parent] = min(low[parent], low[node])
                if low[node] != index[node]:
                    continue
                members = []
                while True:
                    member = waiting.pop()
                    on.discard(member)
                    members.append(member)
                    if member == node:
                        break
                found = set(members)
                for member in members:
                    for following in direct.get(member, ()):
                        if following not in found:
                            found |= below[following]
                shared = frozenset(found)
                for member in members:
                    below[member] = shared
        return below

    def below(self, symbol: NonTerminal) -> frozenset[NonTerminal]:
        """`symbol` and every nonterminal it derives, with or without a rule."""
        return self._below.get(symbol) or frozenset({symbol})

    def reach(self, symbol: NonTerminal) -> frozenset[NonTerminal]:
        """The nonterminals with a rule that `symbol` derives, itself included if it has one."""
        found = self._reach.get(symbol)
        if found is None:
            found = self._reach[symbol] = self.below(symbol) & self._defined
        return found

    def names(self, symbol: NonTerminal) -> frozenset[str]:
        """The names of `below(symbol)`."""
        found = self._names.get(symbol)
        if found is None:
            found = self._names[symbol] = frozenset(
                s.name() for s in self.below(symbol)
            )
        return found


def graph(grammar: Grammar) -> Graph:
    """The grammar's `Graph`, kept on the grammar: a class's grammar is a copy of its own and
    is not changed once made. A grammar with another number of rules gets a new one."""
    found = grammar.__dict__.get("_tablao_graph")
    if found is None or found.rules != len(grammar.rules):
        found = grammar.__dict__["_tablao_graph"] = Graph(grammar)
    return found
