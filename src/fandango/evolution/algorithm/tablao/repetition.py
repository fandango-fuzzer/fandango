"""
Repetition counts as categories inside a class.

The count of a bounded repetition of structured elements (archive members, records, chunks) is
a category whose classes are its counts, as a choice among a few literals is a category whose
classes are its literals. A class leaves it unsplit and draws it uniformly over its counts
before the node budget of the draw is consulted (`CountedRepetition`); the element kinds stay
Fandango's uniform choice per element. Fandango's fuzzer instead stops a repetition at its
minimum once the node budget of a draw is spent, so in a specification with large elements
almost every draw has one member, no optional part and no second record.

A repetition keeps Fandango's count where a constraint the class cannot meet by construction
reads it (a residual constraint, `residual_scope`): there a larger count makes the draw harder
to repair. Where a constraint without a quantifier relates the fields of two of its elements
(`_coupled_inside`), two elements would rarely both be valid, and the count is drawn from none
and one. Counts are categories only for bounded repetitions of at most `MAX_COUNT` elements of
a nonterminal that does not derive a single character, so that byte and character strings
remain data.

Key entry points:
    stratify_counts(grammar, constraints, residual) -- a grammar whose counts are drawn first
    residual_scope(grammar, plan)                   -- what a class's residual constraints read
    count_slots(grammar), empty_slots(tree, slots)  -- computed counts of empty repetitions
"""

from __future__ import annotations

import random
from collections.abc import Iterable, Iterator
from typing import Any

from fandango.errors import FandangoValueError
from fandango.evolution.algorithm.tablao.counting import _single_character
from fandango.evolution.algorithm.tablao.lift import copied_rules
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.concatenation import Concatenation
from fandango.language.grammar.nodes.node import Node
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.repetition import Repetition
from fandango.language.grammar.nodes.terminal import TerminalNode
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.tree import DerivationTree

# Largest repetition bound whose counts are a category.
MAX_COUNT = 16
# Derivation-tree nodes each element of a counted repetition may build at least.
_ELEMENT_NODES = 64


def _character_like(
    grammar: Grammar, node: Node, stack: frozenset[Any] = frozenset()
) -> bool:
    """Whether every derivation of `node` is a single character or byte."""
    if isinstance(node, TerminalNode):
        value: Any = node.symbol._value._value
        if node.symbol.is_regex:
            return _single_character(value)
        return isinstance(value, (bytes, str)) and len(value) == 1
    if isinstance(node, NonTerminalNode):
        if node.symbol in stack or node.symbol not in grammar.rules:
            return False
        return _character_like(
            grammar, grammar.rules[node.symbol], stack | {node.symbol}
        )
    if isinstance(node, Alternative):
        return all(_character_like(grammar, a, stack) for a in node.alternatives)
    return False


class CountedRepetition(Repetition):
    """A bounded repetition whose count is drawn uniformly from its bounds before its elements
    are built.

    Fandango's fuzzer draws the count uniformly too, but stops the repetition at its minimum
    once the derivation-tree node budget of the draw is spent, so in a specification with large
    elements (archive members, records, chunks) almost every draw has the fewest elements and
    no optional part. Here the count is kept whatever the budget, and every element gets at
    least the budget the repetition was given. `largest` caps the counts drawn (the grammar's
    bound still holds for parsing).
    """

    def __init__(self, original: Repetition, largest: int | None = None) -> None:
        super().__init__(
            original.node,
            original._grammar_settings,
            original.id,
            original.min,
            original._max,
            original.distance_to_completion,
        )
        self.bounds_constraint = original.bounds_constraint
        self.iteration = original.iteration
        self.largest = original._max if largest is None else largest

    def fuzz(
        self,
        parent: DerivationTree,
        grammar: Grammar,
        max_nodes: int = 100,
        in_message: bool = False,
        override_current_iteration: int | None = None,
        override_starting_repetition: int = 0,
        override_iterations_to_perform: int | None = None,
    ) -> None:
        if (
            override_current_iteration is not None
            or override_starting_repetition
            or override_iterations_to_perform is not None
        ):
            return Repetition.fuzz(
                self,
                parent,
                grammar,
                max_nodes,
                in_message,
                override_current_iteration,
                override_starting_repetition,
                override_iterations_to_perform,
            )
        assert self.largest is not None  # only bounded repetitions are counted
        count = random.randint(self.min, self.largest)
        self.iteration += 1
        budget = max(max_nodes, _ELEMENT_NODES)
        for index in range(count):
            before = len(parent.children)
            self.node.fuzz(parent, grammar, budget, in_message)
            for child in parent.children[before:]:
                child.origin_repetitions.insert(0, (self.id, self.iteration, index))
        return None


def _coupled_inside(
    grammar: Grammar, element: NonTerminalNode, coupled: list[set[str]]
) -> bool:
    """Whether a constraint that is not quantified reads two fields of the element's subtree.

    Fandango checks such a constraint on every combination of the fields' occurrences, so with
    two elements it relates the fields of different elements (`<len> == len(<body>)` holds for
    every length and every body): two elements of different content cannot both satisfy it.
    """
    from fandango.evolution.algorithm.tablao.resolvers.local import _nested_names

    inside = _nested_names(grammar, frozenset({element.symbol.name()}))
    return any(len(names & inside) >= 2 for names in coupled)


def residual_scope(grammar: Grammar, plan: Any) -> frozenset[str]:
    """The nonterminals that the residual constraints of a class's plan read, and every
    nonterminal that can occur inside them.

    The residual constraints are those no resolver meets by construction; the residual solver
    (or the local search) repairs them after the draw. A repetition in this scope keeps
    Fandango's count: in bmp_large, for instance, the run-length stream must decode to as many
    lines as the image has rows, at most four, while its grammar allows sixteen lines of sixteen
    runs, and a search that has to shrink a stream drawn at full size rarely succeeds.
    """
    from fandango.evolution.algorithm.tablao.classifier import FieldKind
    from fandango.evolution.algorithm.tablao.resolvers.local import _nested_names

    read: set[str] = set()
    for fc in plan.field_classes.values():
        if fc.kind is FieldKind.RESIDUAL:
            for constraint in fc.constraints:
                if hasattr(constraint, "get_access_points"):
                    read |= {nt.name() for nt in constraint.get_access_points()}
    return _nested_names(grammar, frozenset(read)) if read else frozenset()


def _stratified(
    node: Node,
    grammar: Grammar,
    coupled: list[set[str]],
    kept: frozenset[str],
    owner: str,
) -> Node:
    """`node`, a part of the rule of `owner`, with its bounded repetitions of structured
    elements counted first (in place below)."""
    if isinstance(node, Repetition):
        node.node = _stratified(node.node, grammar, coupled, kept, owner)
        upper = node._max
        if (
            upper is not None
            and node.min < upper <= MAX_COUNT
            and isinstance(node.node, NonTerminalNode)
            and not _character_like(grammar, node.node)
            and owner not in kept
            and node.node.symbol.name() not in kept
            and type(node) is not CountedRepetition
        ):
            if upper >= 2 and _coupled_inside(grammar, node.node, coupled):
                # Two elements would rarely both be valid: at most one is drawn.
                return CountedRepetition(node, largest=1) if node.min == 0 else node
            return CountedRepetition(node)
        return node
    if isinstance(node, Concatenation):
        node.nodes = [
            _stratified(part, grammar, coupled, kept, owner) for part in node.nodes
        ]
    elif isinstance(node, Alternative):
        node.alternatives = [
            _stratified(part, grammar, coupled, kept, owner)
            for part in node.alternatives
        ]
    return node


def stratify_counts(
    grammar: Grammar,
    constraints: Iterable[Any] = (),
    residual: frozenset[str] = frozenset(),
) -> Grammar:
    """A copy of `grammar` whose bounded repetitions of structured elements draw their counts
    before their elements are built (`CountedRepetition`).

    A repetition in the rule of a nonterminal of `residual` (`residual_scope`), or of an element
    in it, keeps Fandango's count. A repetition of elements that a constraint without a
    quantifier relates field by field (`_coupled_inside`) draws none or one element, since two
    would rarely both be valid; it keeps Fandango's count if it needs more than one.
    """
    from fandango.constraints.exists import ExistsConstraint
    from fandango.constraints.forall import ForallConstraint

    coupled = [
        {nt.name() for nt in constraint.get_access_points()}
        for constraint in constraints
        if not isinstance(constraint, (ForallConstraint, ExistsConstraint))
        and hasattr(constraint, "get_access_points")
    ]
    rules = copied_rules(grammar.rules)
    for symbol in list(rules):
        rules[symbol] = _stratified(
            rules[symbol], grammar, coupled, residual, symbol.name()
        )
    stratified = Grammar(
        grammar.grammar_settings,
        rules,
        fuzzing_mode=grammar.fuzzing_mode,
        local_variables=dict(grammar._local_variables),
        global_variables=dict(grammar._global_variables),
    )
    stratified.generators = dict(grammar.generators)
    stratified.prime()
    return stratified


def count_slots(grammar: Grammar) -> dict[str, list[tuple[Repetition, list[Node]]]]:
    """Per nonterminal whose rule is one sequence: its repetitions with a computed count,
    each with the items that stand before it in the sequence.

    Fandango finds a repetition in a tree through its elements, so it neither checks nor
    repairs a computed count where the repetition has none. In these rules the place of the
    missing elements can be told from the items before it (`empty_slots`).
    """
    slots: dict[str, list[tuple[Repetition, list[Node]]]] = {}
    for symbol, rule in grammar.rules.items():
        items = list(rule.children()) if isinstance(rule, Concatenation) else [rule]
        for at, item in enumerate(items):
            if not isinstance(item, Repetition) or item.bounds_constraint is None:
                continue
            before = items[:at]
            # One child each, or the children that carry a repetition's id.
            if all(
                isinstance(b, (NonTerminalNode, TerminalNode, Repetition))
                for b in before
            ):
                slots.setdefault(symbol.name(), []).append((item, before))
    return slots


def empty_slots(
    tree: DerivationTree, slots: dict[str, list[tuple[Repetition, list[Node]]]]
) -> Iterator[tuple[DerivationTree, int, Repetition]]:
    """The places in `tree` where a repetition with a computed count has no element: the
    node, the index among its children where the elements would stand, and the repetition.
    The index is past the node's children if the node lacks an item of its rule."""
    stack = [tree]
    while stack:
        node = stack.pop()
        children = node.children
        stack.extend(children)
        if not isinstance(node.symbol, NonTerminal):
            continue
        for item, before in slots.get(node.symbol.name(), ()):
            if any(
                i == item.id
                for child in children
                for i, _, _ in child.origin_repetitions
            ):
                continue  # it has elements: Fandango's check covers it
            at = 0
            for earlier in before:
                if isinstance(earlier, Repetition):
                    while at < len(children) and any(
                        i == earlier.id for i, _, _ in children[at].origin_repetitions
                    ):
                        at += 1
                else:
                    at += 1
            yield node, at, item


def repetitions_present(tree: DerivationTree) -> set[str]:
    """The ids of the repetitions that have an element in `tree` (or in a generator's
    sources), found in one pass. A computed count whose repetition is not among them has
    nothing to check, and `DerivationTree.find_by_origin` walks the whole tree to say so:
    with some hundred counts (ICC) that walk was most of what settling them cost."""
    present: set[str] = set()
    stack = [tree]
    while stack:
        node = stack.pop()
        if not node.symbol.is_non_terminal:
            continue
        for identifier, _, _ in node.origin_repetitions:
            present.add(identifier)
        stack.extend(node._children)
        if node._sources:
            stack.extend(node._sources)
    return present


def slot_bound(
    node: DerivationTree, at: int, item: Repetition, upper: bool = False
) -> tuple[Any, DerivationTree | None]:
    """The least (or with `upper` the greatest) count of `item` at child index `at` of `node`
    (`empty_slots`), read from what stands before that place, and the node it was read from."""
    bounds = item.bounds_constraint
    assert bounds is not None
    read = bounds.max if upper else bounds.min
    if at:
        return read(node.children[at - 1], context_includes_end=True)
    try:
        return read(node, context_includes_end=False)
    except FandangoValueError:
        # The count is read from the node itself (WOFF2's `<data> ::= <chunk>{n(<data>)} ...`,
        # where `n` looks up a header field from the node): no such node stands before it.
        return read(node, context_includes_end=True)
