"""
Local search for residual constraints.

`ResidualSolver` re-fuzzes a whole residual field at a time and scores a tree by the fraction
of residual constraints that hold. For a constraint over an opaque helper function, such as
BMP's `rle_line_widths(bytes(<rle_stream>), ...) == [<width>] * <height>`, both are too coarse:
a re-fuzzed run-length stream is a fresh random draw, and every draw that misses scores the
same. With `ResidualSolver` alone, the trials for BMP's six run-length classes made 8 such
searches of 400 steps each, found no member, and dropped the classes.

`LocalSearchSolver` searches the neighbourhood of a draw instead. It starts from the tree the
producer built and changes one small part of a residual field's subtree per step. The moves
are:

  * regrow: replace the subtree of one nonterminal inside a residual field by a fresh draw of
    the same nonterminal (Fandango's own subtree mutation, one node instead of the field);
  * repeat: add a freshly drawn element to a repetition, or remove one, within its bounds;
  * step: change one terminal value (a byte, a character, or a choice among literal
    alternatives) by Korel's alternating variable method (Korel 1990): one unit up or down,
    and after a decrease further moves that way with doubled steps, repeated from the new
    value until neither direction decreases the distance.

A regrow or repeat move is kept if the tree's distance from satisfying its constraints does not
grow and, at equal distance, the residual subtrees do not grow: moves of equal distance let the
search cross a plateau (a helper function that rejects every nearby stream), and preferring the
smaller tree there keeps it from drifting towards large ones. A step is kept only if it
decreases the distance.

The distance is the branch distance of `distance.py`, summed over the residual constraints and
the constraints of the fields nested inside the residual fields (a run length must stay at
least 1 while the stream around it changes), each squashed into [0, 1). It falls when a list
of line widths comes closer to `[width] * height`, element by element, and when a remainder
comes closer to zero, so a divisibility constraint `len(bytes(<data>)) % <k> == 0` is met by
adding or removing elements.

A search evaluates the distance at most `max_steps` times, restarts from a fresh draw of the
residual fields after `restart_after` moves without a decrease, and stops once the moves have
built `max_nodes` derivation-tree nodes. No move leaves a residual field's own domain (the
constraints that read the field alone). Nodes, not seconds, bound the work, so a seed fixes the
outcome on any machine. Moves change the producer's tree in place and are undone in place when
they are not kept; only nodes inside residual fields are touched.

The fields derived from a residual field (an image size, a file size) are left out of the
distance and recomputed by the producer after the search, with the generator outputs.
"""

from __future__ import annotations

import math
import random
import time
from collections.abc import Callable, Iterable, Iterator
from typing import Any
from weakref import WeakKeyDictionary

from fandango.constraints.comparison import ComparisonConstraint
from fandango.constraints.constraint import Constraint
from fandango.constraints.expression import ExpressionConstraint
from fandango.evolution.algorithm.tablao.classifier import FieldKind
from fandango.evolution.algorithm.tablao.distance import constraint_distance, squash
from fandango.evolution.algorithm.tablao.plan import GenerationPlan
from fandango.evolution.algorithm.tablao.reach import graph
from fandango.evolution.algorithm.tablao.resolvers.base import GenerationContext
from fandango.evolution.algorithm.tablao.resolvers.construct import Constructor, Tally
from fandango.evolution.algorithm.tablao.resolvers.residual import ResidualSolver
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.node import Node
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.repetition import Repetition
from fandango.language.grammar.nodes.terminal import TerminalNode
from fandango.language.search import AnnotatedSearch, RuleSearch
from fandango.language.symbols import Symbol
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.symbols.terminal import Terminal
from fandango.language.tree import DerivationTree, nodes_created

DEFAULT_MAX_STEPS = 2000
# Searches by moves that may fail, and rounds of fresh draws, before the classes of a
# specification change over to the other way (`SearchMode`).
_MOVE_TRIALS = 2
_REDRAW_ROUNDS = 8
# Rounds of fresh draws before the first full searches by moves.
_REDRAW_OPENING = 2
# The share of its steps that a search by moves gets before either way has solved a draw
# (`SearchMode.steps`).
_OPENING_SHARE = 4
DEFAULT_RESTART_AFTER = 200
DEFAULT_MAX_NODES = 400_000
# A wall-clock limit (time.monotonic()) for every search, or None; set by the caller.
DEADLINE: list[float | None] = [None]


def _expired() -> bool:
    """Whether the caller's wall-clock limit (`DEADLINE`) has passed."""
    return DEADLINE[0] is not None and time.monotonic() >= DEADLINE[0]


# Node budget of a regrown subtree (Fandango's default for `Grammar.fuzz`).
_REGROW_NODES = 50
# The fields whose constraints the search keeps intact while it changes the residual fields.
# Derived and reference fields are recomputed after the search instead.
_RECOMPUTED = (FieldKind.FREE, FieldKind.DERIVED, FieldKind.REFERENCE)


def _grammar_nodes(grammar: Grammar) -> Iterator[Node]:
    """Every grammar node reachable from the rules (each rule's node graph once)."""
    seen: set[int] = set()
    stack = list(grammar.rules.values())
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        yield node
        stack.extend(node.children())


def _nested_names(grammar: Grammar, roots: frozenset[str]) -> frozenset[str]:
    """Names of the nonterminals that can occur inside the subtrees of `roots`, and the roots."""
    found = set(roots)
    for name in roots:
        found |= _names_below(grammar, name)
    return frozenset(found)


def _names_below(grammar: Grammar, root: str) -> frozenset[str]:
    """Names of the nonterminals that can occur inside a subtree of `root`, and `root`."""
    return graph(grammar).names(NonTerminal(root))


# Every this many incremental measures of the distance, a full one (`_distance`).
_FULL_EVERY = 16

# Per grammar, and gone with it: an address (`id`) is used again for a later grammar.
_CONTAINING: WeakKeyDictionary[Grammar, dict[str, Any]] = WeakKeyDictionary()


def _containing_names(grammar: Grammar, field: str) -> frozenset[str]:
    """Names of the nonterminals whose subtrees can contain `field`, and `field`."""
    memo = _CONTAINING.setdefault(grammar, {})
    if not memo:
        parents: dict[str, set[str]] = {}
        for symbol, rule in grammar.rules.items():
            stack: list[Any] = [rule]
            while stack:
                node = stack.pop()
                if isinstance(node, NonTerminalNode):
                    parents.setdefault(node.symbol.name(), set()).add(symbol.name())
                else:
                    stack.extend(node.children())
        memo["__parents__"] = parents
    found: frozenset[str] | None = memo.get(field)
    if found is None:
        parents = memo["__parents__"]
        seen, stack = {field}, [field]
        while stack:
            for parent in parents.get(stack.pop(), ()):
                if parent not in seen:
                    seen.add(parent)
                    stack.append(parent)
        found = memo[field] = frozenset(seen)
    return found


def _constraint_names(constraint: Constraint) -> frozenset[str] | None:
    """The field names a constraint reads (quantifier aliases resolved), or None when it
    names none or navigates the tree itself (`.parent`): then any move can change it."""
    from fandango.evolution.algorithm.tablao.dependencies import _quantified_referenced

    if "parent" in constraint.format_as_spec():
        return None
    names = _quantified_referenced(constraint)
    return names or None


def _reads_by_name(constraint: Constraint) -> bool:
    """Whether a comparison or expression constraint reads every field by its name alone."""
    if not isinstance(constraint, (ComparisonConstraint, ExpressionConstraint)):
        return False
    for search in constraint.searches.values():
        inner = search.inner if isinstance(search, AnnotatedSearch) else search
        if type(inner) is not RuleSearch:
            return False
    return True


def _raw(terminal: Symbol) -> str | bytes | int | None:
    """The Python value of a terminal symbol."""
    return terminal.value()._value


def _single_value(value: object) -> int | None:
    """The code of a one-byte or one-character terminal value, or None."""
    if isinstance(value, bytes) and len(value) == 1:
        return value[0]
    if isinstance(value, str) and len(value) == 1:
        return ord(value)
    return None


class SearchMode:
    """How the classes of one specification go about a draw that misses a constraint: by
    the moves of a local search, or by fresh draws.

    Where the constraints are opaque calls that fix fields up from one another (a length,
    a table reference: JPEG), a move in one field leaves another stale and no search by
    moves ends, while one draw in some dozens holds after the repair alone. The way in use
    gives way to the other once it has failed several times without ever having solved a
    draw: moves after `_MOVE_TRIALS` failed searches, fresh draws after `_REDRAW_ROUNDS`
    failed rounds (`Producer.produce_one`). The classes share the mode, as their
    constraints are written the same way; some of them may have no member at all, so a
    few failures are not held against fresh draws.

    The first time fresh draws give way after `_REDRAW_OPENING` rounds, as the moves before
    them were short: on TGA two short searches failed by chance, and none of the fresh draws
    held. With eight rounds of them the 28 classes took 23 seconds for their first turns and
    6 missed theirs, with two rounds 15 seconds and 3 (means of three seeds).

    The first searches by moves are short (`steps`): where they solve a draw they do so
    within a few hundred steps (OGG, 200 to 400), and where fresh draws are the way the
    two full searches that showed it took the first seconds of every run (2.8 on PHP, 4
    on JPEG). They get all their steps once moves have solved a draw, or fresh draws have
    had their rounds without solving one.
    """

    def __init__(self, switches: bool = True) -> None:
        """With `switches` off every search is a full one by moves (`PartitionSampler`'s
        `plain`)."""
        self.switches = switches
        self.moves = True
        self.solved_by = {True: 0, False: 0}
        self.failed = 0
        # How the direct moves did, by what a draw holds (`construct.py`).
        self.tally: Tally = {}
        # Whether fresh draws had their rounds and gave way to moves again.
        self.returned = False

    def steps(self, most: int) -> int:
        """The steps a search by moves gets of its `most`."""
        if not self.switches or self.solved_by[True] or self.returned:
            return most
        return max(1, most // _OPENING_SHARE)

    def note(self, solved: bool) -> None:
        if solved:
            self.solved_by[self.moves] += 1
            self.failed = 0
            return
        self.failed += 1
        if (
            self.switches
            and not self.solved_by[self.moves]
            and self.failed
            >= (
                _MOVE_TRIALS
                if self.moves
                else _REDRAW_ROUNDS
                if self.returned
                else _REDRAW_OPENING
            )
        ):
            self.returned = self.returned or not self.moves
            self.moves = not self.moves
            self.failed = 0


class LocalSearchSolver(ResidualSolver):
    """Satisfies residual constraints by local search over the residual fields' subtrees.

    Example:
        solver = LocalSearchSolver(grammar, plan, constraints)
        ok = solver.solve(ctx)   # True if every residual constraint holds
    """

    def __init__(
        self,
        grammar: Grammar,
        plan: GenerationPlan,
        constraints: tuple[Constraint, ...],
        *,
        max_steps: int = DEFAULT_MAX_STEPS,
        restart_after: int = DEFAULT_RESTART_AFTER,
        max_nodes: int = DEFAULT_MAX_NODES,
    ) -> None:
        """Initialize the solver.

        Args:
            grammar: The class grammar (for drawing subtrees).
            plan: The class's plan (residual fields and the classes of nested fields).
            constraints: The residual constraints to satisfy.
            max_steps: Moves per search.
            restart_after: Moves without a decrease of the distance before a restart.
            max_nodes: Derivation-tree nodes the moves of one search may build.
        """
        # A residual field's constraints include those that derive other fields from it (an
        # image size from the pixel data). The producer recomputes those fields after the
        # search, so the search leaves them out.
        recomputed = {
            id(c)
            for fc in plan.field_classes.values()
            if fc.kind in (FieldKind.DERIVED, FieldKind.REFERENCE)
            for c in fc.constraints
        }
        constraints = tuple(c for c in constraints if id(c) not in recomputed)
        super().__init__(grammar, plan.residual_fields, constraints)
        self._plan = plan
        self._max_steps = max_steps
        self._restart_after = max(1, restart_after)
        # Called with the context after every restart: the producer settles the computed
        # counts of the fresh draw, as it does for a first draw.
        self.after_restart: Callable[[GenerationContext], object] | None = None
        # Whether a search makes moves (`SearchMode`); the partition sampler gives its
        # classes one mode to share. Short searches (probes, mends) keep to moves.
        self.mode = SearchMode()
        self._adaptive = max_steps >= DEFAULT_MAX_STEPS
        self._max_nodes = max_nodes
        nested = _nested_names(grammar, plan.residual_fields)
        seen = {id(c) for c in constraints}
        guards: list[Constraint] = []
        for name in sorted(nested):
            fc = plan.field_classes.get(name)
            if fc is None or fc.kind in _RECOMPUTED or name in plan.residual_fields:
                continue
            for constraint in fc.constraints:
                if isinstance(constraint, Constraint) and id(constraint) not in seen:
                    seen.add(id(constraint))
                    guards.append(constraint)
        self._objective: tuple[Constraint, ...] = tuple(constraints) + tuple(guards)
        self._constructor = Constructor(
            self._objective, self._may_change, self._affected
        )
        # Incremental distance: each objective constraint's last distance, and per field the
        # constraints a move inside it can change (`_affected`).
        self._grammar_for_names = grammar
        self._parts: dict[int, float] | None = None
        self._last_field: str | None = None
        self._since_full = 0
        self._affected_by: dict[str, tuple[Constraint, ...]] = {}
        # Nonterminals inside the residual fields whose subtree can hold another residual
        # field: a move on one of them replaces residual nodes.
        self._containers = frozenset(
            name
            for name in nested
            if (_nested_names(grammar, frozenset({name})) - {name})
            & plan.residual_fields
        )
        # Constraints that read fields by name only (`<width>`, not `<a>.<b>`): a field that
        # occurs once outside the residual fields is bound to its node instead of being
        # searched for in the whole tree at every step.
        measured = list(self._objective) + [
            c for own in self._own.values() for c in own
        ]
        self._by_name = {id(c) for c in measured if _reads_by_name(c)}
        self._named = sorted(
            {
                nt
                for c in measured
                if id(c) in self._by_name
                for nt in c.get_access_points()
            },
            key=lambda nt: nt.name(),
        )
        self._roots: dict[str, list[DerivationTree]] = {}
        self._scope: dict[NonTerminal, DerivationTree] = {}
        # Repetitions by id (to know the bounds of a repetition in a tree), the nonterminals
        # whose rule is one regular-expression terminal (a byte, a character class), and those
        # whose rule chooses among literal terminals (in their written order).
        self._repetitions: dict[str, Repetition] = {
            node.id: node
            for node in _grammar_nodes(grammar)
            if isinstance(node, Repetition)
        }
        self._patterns: dict[str, Terminal] = {}
        self._literals: dict[str, list[Terminal]] = {}
        for symbol, rule in grammar.rules.items():
            if isinstance(rule, TerminalNode) and rule.symbol.is_regex:
                self._patterns[symbol.name()] = rule.symbol
            elif (
                isinstance(rule, Alternative)
                and len(rule.alternatives) > 1
                and all(
                    isinstance(a, TerminalNode) and not a.symbol.is_regex
                    for a in rule.alternatives
                )
            ):
                self._literals[symbol.name()] = [
                    a.symbol for a in rule.alternatives if isinstance(a, TerminalNode)
                ]

    def solve(self, ctx: GenerationContext) -> bool:
        """Drive the residual fields to satisfy the constraints; return success.

        The tree is changed in place. On failure it is left at the last kept state.
        """
        if not self._constraints:
            return True
        if _expired():
            return False
        self._enter_domains(ctx)
        if self._satisfied(ctx.tree):
            return True
        self._suggestion_repair(ctx)
        if self._satisfied(ctx.tree):
            return True
        if self._constructor.construct(ctx, _expired, self.mode.tally):
            return True
        if not self._fields or not self.moves:
            return False
        most = self.mode.steps(self._max_steps) if self._adaptive else self._max_steps
        if self._constructor.steps is not None:
            most = min(most, self._constructor.steps)
        try:
            solved = self._search(ctx, most)
        finally:
            # Fitness caches hold every tree the search visited.
            for constraint in self._objective:
                constraint.cache.clear()
        if solved:
            self._constructor.found()
        self.note(solved)
        return solved

    def _may_change(self, field: str) -> bool:
        """Whether a direct move may set `field`: one the search changes, or one that only
        other fields' constraints read, whose dependents are computed again afterwards."""
        return self._plan.kind_of(field) in (FieldKind.RESIDUAL, FieldKind.FREE)

    @property
    def moves(self) -> bool:
        """Whether a search makes moves; if not, the producer draws anew instead."""
        return self.mode.moves or not self._adaptive

    def note(self, solved: bool) -> None:
        """Record how a search by moves, or a round of fresh draws, ended."""
        if self._adaptive:
            self.mode.note(solved)

    # --- search -------------------------------------------------------------------

    def _search(self, ctx: GenerationContext, most: int) -> bool:
        """The local search proper; every evaluation of the distance counts as a step."""
        self._steps = 0
        tree = ctx.tree
        self._locate(tree)
        current = self._evaluate(tree, None)
        if current is not None and current[0] == 0.0 and self._satisfied(tree):
            return True
        budget = nodes_created() + self._max_nodes
        stale = 0
        while (
            self._steps < most
            and nodes_created() <= budget
            and (DEADLINE[0] is None or time.monotonic() < DEADLINE[0])
        ):
            if current is None or stale >= self._restart_after:
                self._restart(ctx)
                tree = ctx.tree
                self._locate(tree)
                current = self._evaluate(tree, None)
                stale = 0
                if current is not None and current[0] == 0.0 and self._satisfied(tree):
                    return True
                continue
            choice = self._choose()
            if choice is None:
                self._steps += 1
                stale += 1
                continue
            kind, node, field = choice
            if kind == "step":
                climbed = self._climb(tree, node, field, current)
                if climbed is None:
                    stale += 1
                    continue
                current = climbed
                stale = 0
                if current[0] == 0.0 and self._satisfied(tree):
                    return True
                continue
            children = self._repeated(node) if kind == "repeat" else self._regrown(node)
            if children is None:
                self._steps += 1
                stale += 1
                continue
            previous = node.children
            node.set_children(children)
            moved_roots = node.nonterminal.name() in self._containers
            if moved_roots:
                self._locate(tree)
                self._parts = None  # residual nodes were replaced: measure everything
            candidate = self._evaluate(tree, field)
            if candidate is not None and candidate[0] == 0.0 and self._satisfied(tree):
                return True
            if candidate is not None and candidate <= current:
                stale = 0 if candidate[0] < current[0] else stale + 1
                current = candidate
                continue
            node.set_children(previous)
            if moved_roots:
                self._locate(tree)
            stale += 1
        return False

    def _evaluate(
        self, tree: DerivationTree, field: str | None
    ) -> tuple[float, int] | None:
        """(distance, size) of the tree, or None if `field` left its own domain.

        A move never leaves the field's own domain (a height of 2**31 would make
        `[<width>] * <height>` a list of 2**31 elements).
        """
        self._steps += 1
        if field is not None and not self._inside(tree, field):
            return None
        return self._distance(tree, field), self._size()

    def _climb(
        self,
        tree: DerivationTree,
        node: DerivationTree,
        field: str,
        current: tuple[float, int],
    ) -> tuple[float, int] | None:
        """Move one terminal value by the alternating variable method: try one unit up and
        down, and after a decrease keep moving that way with doubled steps; repeat from the
        new value until neither direction decreases the distance. Returns the new (distance,
        size), or None (the value restored) if no move decreased it."""
        start = node.children
        best = current
        while True:
            improved = False
            for direction in random.sample((1, -1), 2):
                before = node.children
                moved = self._stepped(node, direction)
                if moved is None:
                    continue
                node.set_children(moved)
                candidate = self._evaluate(tree, field)
                if candidate is None or candidate[0] >= best[0]:
                    node.set_children(before)
                    continue
                best, improved = candidate, True
                if best[0] == 0.0:
                    return best
                delta = direction
                while True:
                    delta *= 2
                    before = node.children
                    moved = self._stepped(node, delta)
                    if moved is None:
                        break
                    node.set_children(moved)
                    candidate = self._evaluate(tree, field)
                    if candidate is None or candidate[0] >= best[0]:
                        node.set_children(before)
                        break
                    best = candidate
                    if best[0] == 0.0:
                        return best
                break
            if not improved or self._steps >= self._max_steps:
                break
        if best is current:
            node.set_children(start)
            return None
        return best

    def _locate(self, tree: DerivationTree) -> None:
        """Find the residual fields' nodes, and bind each field that occurs once outside
        them, for the constraints that read fields by name only.

        Moves change the tree in place below these nodes, so the nodes stay valid until a
        restart or a move on a node that contains a residual field.
        """
        # One walk over the tree buckets every symbol the search needs.
        wanted = {NonTerminal(field) for field in self._fields} | set(self._named)
        found: dict[Any, Any] = {symbol: [] for symbol in wanted}
        stack = [tree]
        while stack:
            node = stack.pop()
            if not node.symbol.is_non_terminal:
                continue
            bucket = found.get(node.symbol)
            if bucket is not None and not node.read_only:
                bucket.append(node)
            if node._sources:
                stack.extend(reversed(node._sources))
            stack.extend(reversed(node._children))
        self._roots = {field: found[NonTerminal(field)] for field in self._fields}
        inside = {id(node) for nodes in self._roots.values() for node in nodes}

        def within(node: DerivationTree) -> bool:
            parent = node.parent
            while parent is not None:
                if id(parent) in inside:
                    return True
                parent = parent.parent
            return False

        self._scope = {}
        for symbol in self._named:
            nodes = found[symbol]
            if len(nodes) == 1 and not within(nodes[0]):
                self._scope[symbol] = nodes[0]

    def _inside(self, tree: DerivationTree, field: str) -> bool:
        """Whether a residual field satisfies the constraints that read it alone."""
        return all(
            constraint_distance(c, tree, self._scope_for(c)) == 0.0
            for c in self._own.get(field, ())
        )

    def _size(self) -> int:
        """Derivation-tree nodes in the residual fields (smaller wins a tie in distance)."""
        return sum(node.size() for nodes in self._roots.values() for node in nodes)

    def _scope_for(self, constraint: Constraint) -> dict[Any, Any] | None:
        return self._scope if id(constraint) in self._by_name else None

    def _distance(self, tree: DerivationTree, field: str | None = None) -> float:
        """The sum of the squashed constraint distances.

        After a move inside `field`, only the constraints that move can change are measured
        again (`_affected`), with those of the previous move, which may have been undone
        since. Every other move changes the tree inside the field it was evaluated for, or is
        followed by a full measure (a restart, a move that replaces residual nodes). A spec
        helper can still read past the names a constraint mentions (`<l>.parent`), so every
        `_FULL_EVERY`-th measure is a full one; success is decided by `_satisfied` alone.
        """
        if field is None or self._parts is None or self._since_full >= _FULL_EVERY:
            measured = self._objective
            self._parts = {}
            self._since_full = 0
        else:
            measured = self._affected(field)
            if self._last_field is not None and self._last_field != field:
                seen = {id(c) for c in measured}
                measured = measured + tuple(
                    c for c in self._affected(self._last_field) if id(c) not in seen
                )
            self._since_full += 1
        for constraint in measured:
            self._parts[id(constraint)] = squash(
                constraint_distance(constraint, tree, self._scope_for(constraint))
            )
            # Constraints measured through Fandango's fitness cache every tree they see.
            if constraint.cache:
                constraint.cache.clear()
        self._last_field = field
        return math.fsum(self._parts.values())

    def _affected(self, field: str) -> tuple[Constraint, ...]:
        """The objective constraints a change inside `field` can change: those that read a
        name occurring inside the field, or a name whose subtree can contain the field, or
        that name no field (or navigate with `.parent`) and are measured after every move."""
        found = self._affected_by.get(field)
        if found is None:
            related = _nested_names(
                self._grammar_for_names, frozenset({field})
            ) | _containing_names(self._grammar_for_names, field)
            found = tuple(
                c
                for c in self._objective
                if (names := _constraint_names(c)) is None or names & related
            )
            self._affected_by[field] = found
        return found

    def _restart(self, ctx: GenerationContext) -> None:
        """A fresh draw of every residual field, inside its own domain."""
        ctx.tree = self._refuzz_all(ctx.tree)
        self._enter_domains(ctx)
        if self.after_restart is not None:
            self.after_restart(ctx)
        # As for a first draw: the constraints that assign a field (`x == f(...)`).
        self._suggestion_repair(ctx)

    # --- moves --------------------------------------------------------------------

    def _sites(
        self, fields: Iterable[Any] | None = None
    ) -> list[tuple[DerivationTree, str]]:
        """The nonterminal nodes inside the residual fields (or those of `fields`) that a
        move may change, each with the residual field it lies in."""
        sites: list[tuple[DerivationTree, str]] = []
        seen: set[int] = set()
        generators = self._grammar.generators
        for field in self._fields if fields is None else fields:
            stack = list(reversed(self._roots[field]))
            while stack:
                node = stack.pop()
                if (
                    id(node) in seen
                    or node.read_only
                    or not node.symbol.is_non_terminal
                ):
                    continue
                seen.add(id(node))
                if node.symbol in generators:
                    continue
                sites.append((node, field))
                stack.extend(reversed(node.children))
        return sites

    def _choose(self) -> tuple[str, DerivationTree, str] | None:
        """A random move: (kind, node, the residual field the node lies in), or None.

        The move is made inside a field that a constraint still missed can depend on (as
        WalkSAT flips a variable of an unsatisfied clause): a change anywhere else cannot
        bring the tree closer. Half the moves take one of those fields at random and then a
        node inside it, so that a field of a few nodes (a header's check bits) gets its moves
        next to one of thousands (the data the same constraints read).
        """
        sites = self._sites()
        if not sites:
            return None
        missed = {key for key, part in (self._parts or {}).items() if part > 0.0}
        if missed:
            fields = [
                field
                for field in self._fields
                if any(id(c) in missed for c in self._affected(field))
            ]
            if fields and len(fields) < len(self._fields) or len(fields) > 1:
                if random.random() < 0.5:
                    fields = [random.choice(fields)]
                focused = self._sites(fields)
                if focused:
                    sites = focused
        steps = [site for site in sites if self._steppable(site[0])]
        repeats = [site for site in sites if self._repetition_groups(site[0])]
        kinds = (
            ["regrow"] + (["repeat"] if repeats else []) + (["step"] if steps else [])
        )
        kind = random.choice(kinds)
        pool = {"step": steps, "repeat": repeats}.get(kind, sites)
        node, field = random.choice(pool)
        return kind, node, field

    def _regrown(self, node: DerivationTree) -> list[DerivationTree] | None:
        try:
            fresh = self._grammar.fuzz(node.nonterminal, max_nodes=_REGROW_NODES)
        except Exception:
            return None
        return list(fresh.children)

    def _steppable(self, node: DerivationTree) -> bool:
        name = node.nonterminal.name()
        if name not in self._patterns and name not in self._literals:
            return False
        children = node.children
        return (
            len(children) == 1
            and children[0].symbol.is_terminal
            and (
                name in self._literals
                or _single_value(_raw(children[0].symbol)) is not None
            )
        )

    def _stepped(self, node: DerivationTree, delta: int) -> list[DerivationTree] | None:
        """The node's terminal moved by `delta` (clipped to its range), within its pattern or
        literal list; None if it cannot move."""
        leaf = node.children[0].terminal
        name = node.nonterminal.name()
        if name in self._literals:
            options = self._literals[name]
            try:
                index = options.index(leaf)
            except ValueError:
                return None
            target = min(len(options) - 1, max(0, index + delta))
            if target == index:
                return None
            return [DerivationTree(options[target])]
        value = _raw(leaf)
        code = _single_value(value)
        assert code is not None  # `_steppable`
        limit = 0xFF if isinstance(value, bytes) else 0x10FFFF
        target = min(limit, max(0, code + delta))
        if target == code:
            return None
        moved = bytes([target]) if isinstance(value, bytes) else chr(target)
        pattern = self._patterns[name]
        matched, length = pattern.check(moved)
        if not matched or length != len(moved):
            return None
        return [DerivationTree(Terminal(moved))]

    def _repetition_groups(
        self, node: DerivationTree
    ) -> dict[tuple[Any, ...], list[int]]:
        """The repetitions among a node's children: (id, iteration) -> element indexes."""
        groups: dict[tuple[Any, ...], list[int]] = {}
        for child in node.children:
            if child.origin_repetitions:
                rep_id, iteration, index = child.origin_repetitions[0]
                if rep_id in self._repetitions:
                    indexes = groups.setdefault((rep_id, iteration), [])
                    if index not in indexes:
                        indexes.append(index)
        if not groups:
            rule = self._grammar.rules.get(node.nonterminal)
            if isinstance(rule, Repetition) and not node.children:
                groups[(rule.id, 0)] = []
        return groups

    def _repeated(self, node: DerivationTree) -> list[DerivationTree] | None:
        """The node's children with one repetition element added or removed."""
        groups = self._repetition_groups(node)
        key = random.choice(sorted(groups, key=str))
        repetition = self._repetitions[key[0]]
        indexes = groups[key]
        count = len(indexes)
        grow = []
        if count < repetition.max:
            grow.append(True)
        if count > repetition.min:
            grow.append(False)
        if not grow:
            return None
        children = list(node.children)

        def member(child: DerivationTree, index: int | None = None) -> bool:
            if not child.origin_repetitions:
                return False
            rep_id, iteration, position = child.origin_repetitions[0]
            return (rep_id, iteration) == key and (index is None or position == index)

        if not random.choice(grow):
            index = random.choice(indexes)
            return [child for child in children if not member(child, index)]
        holder = DerivationTree(node.symbol)
        try:
            repetition.node.fuzz(holder, self._grammar, _REGROW_NODES)
        except Exception:
            return None
        added = list(holder.children)
        position = max(indexes, default=-1) + 1
        for child in added:
            child.origin_repetitions = [(key[0], key[1], position)] + list(
                child.origin_repetitions
            )
        places = [i for i, child in enumerate(children) if member(child)]
        if places:
            # Before a random element, or after the last one.
            starts = sorted(
                {
                    min(i for i, c in enumerate(children) if member(c, index))
                    for index in indexes
                }
            )
            at = random.choice(starts + [max(places) + 1])
        else:
            at = 0
        return children[:at] + added + children[at:]
