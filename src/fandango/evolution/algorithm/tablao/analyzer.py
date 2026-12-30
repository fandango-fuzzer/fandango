"""
Constraint analysis: split a spec into disjunctive modes (classes).

A Fandango spec's hard constraints form an implicit conjunction (all must hold). When a
constraint is disjunctive (`A or B`), the valid input space splits into separate regions
("classes of validity"), one per way of satisfying the spec. This module computes that
split by reducing the top-level conjunction to disjunctive normal form (DNF): each DNF
term is a `Mode`, a conjunction of atomic constraints that must all hold together.

Downstream, the planner compiles each `Mode` into a concrete generation plan.

Design notes:
  - Only the two boolean combinators (`DisjunctionConstraint`, `ConjunctionConstraint`)
    are decomposed. Every other constraint type (comparison, membership, implication,
    forall/exists, ...) is treated as an atom. This is sound: we never split a constraint
    we do not understand, we just keep it whole inside a mode for the classifier/residual
    solver to handle. It also keeps the analyzer decoupled from the full class hierarchy.
  - The ConstraintVisitor pattern is not used here: its visit methods return None and
    traverse by side effect, which cannot build DNF compositionally (we must combine
    children's results). Two isinstance checks against the combinators are sound and
    minimal.
  - Soft constraints (`SoftValue`) are optimization objectives, not satisfaction
    requirements, so they do not split classes. They are collected separately and shared
    by every mode.

Example:
    >>> from fandango.language.parse.parse import parse
    >>> g, cs = parse("<start>::=<a>\\n<a>::=<d>+\\n<d>::='0'|'1'\\n"
    ...               "where int(<a>) > 5 or int(<a>) < 2\\n",
    ...               use_stdlib=False, use_cache=False)
    >>> modes = ConstraintAnalyzer(cs).detect_modes()
    >>> len(modes)
    2
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from fandango.constraints.conjunction import ConjunctionConstraint
from fandango.constraints.constraint import Constraint
from fandango.constraints.disjunct import DisjunctionConstraint
from fandango.constraints.soft import SoftValue
from fandango.evolution.algorithm.tablao.decompose import (
    split_conjuncts,
    split_disjuncts,
)
from fandango.language.symbols.non_terminal import NonTerminal

# A conjunction of atomic constraints, represented as a tuple. Internal to DNF building.
_Term = tuple[Constraint, ...]

# Safety cap: if the DNF would explode past this many modes, fall back to a single
# unsplit mode (the disjunctions are preserved and handled downstream). Keeps the
# analyzer total and fast on pathological specs instead of blowing up combinatorially.
DEFAULT_MAX_MODES = 256


class _TooManyModes(Exception):
    """Stop DNF expansion before allocating more than the configured mode cap."""


@dataclass(frozen=True)
class Mode:
    """One disjunctive mode: a class's hard-constraint conjunction.

    A `Mode` is one DNF term of the spec's hard constraints: every constraint in
    `constraints` must hold simultaneously for an input to belong to this class.

    Attributes:
        constraints: The atomic hard constraints that must all hold (their conjunction).
            Empty means "no hard constraint" (a single free class).
        soft: Soft-value objectives, shared across all modes of the spec. Not part of
            class membership; carried for the planner to optimize.
        nonterminals: Names of every nonterminal referenced by `constraints`.
        signature: A canonical, order-independent key used to deduplicate modes.
    """

    constraints: tuple[Constraint, ...]
    soft: tuple[SoftValue, ...]
    nonterminals: frozenset[str]
    signature: tuple[str, ...] = field(compare=True)


class ConstraintAnalyzer:
    """Splits a spec's constraints into disjunctive modes (classes).

    Responsibility: pure constraint analysis. Partitions hard vs soft constraints,
    reduces the hard conjunction to DNF, deduplicates identical modes, and attaches the
    shared soft objectives. Does NOT touch the grammar, build plans, or generate inputs.

    Example:
        analyzer = ConstraintAnalyzer(constraints)
        modes = analyzer.detect_modes()
    """

    def __init__(
        self,
        constraints: list[Constraint | SoftValue],
        *,
        max_modes: int = DEFAULT_MAX_MODES,
        normalize: bool = False,
        present: frozenset[NonTerminal] | None = None,
    ) -> None:
        """Initialize the analyzer.

        Args:
            constraints: The spec's constraints, as returned by `parse()` (a mix of
                hard `Constraint`s and `SoftValue`s).
            max_modes: Cap on the number of modes; beyond it the analyzer returns one
                unsplit mode (still correct, just not split). Must be >= 1.
            normalize: Also split parenthesized `or` expressions and literal membership sets
                (`f(<x>) in [...]`) into modes, as class inference does (`inference.py`).
                Off by default: a spec then splits only at its `DisjunctionConstraint`s.
            present: The nonterminals that occur in every input. Given, a conjunction is
                split only where that keeps its meaning (`_splits_exactly`); None splits
                every conjunction.

        Raises:
            ValueError: If `max_modes` < 1.
        """
        if max_modes < 1:
            raise ValueError("max_modes must be >= 1")
        self._hard: tuple[Constraint, ...] = tuple(
            c for c in constraints if isinstance(c, Constraint)
        )
        self._soft: tuple[SoftValue, ...] = tuple(
            c for c in constraints if isinstance(c, SoftValue)
        )
        self._max_modes = max_modes
        self._normalize = normalize
        self._present = present

    def detect_modes(self) -> list[Mode]:
        """Detect all disjunctive modes of the spec.

        Reduces the top-level conjunction of hard constraints to DNF, deduplicates terms
        with identical signatures, and wraps each as a `Mode` with the shared soft
        objectives. A spec with no disjunction yields exactly one mode; a spec with no
        hard constraints yields one empty (all-free) mode.

        Returns:
            A list of `Mode`, one per distinct class. Never empty.
        """
        terms = self._dnf_terms()
        modes: list[Mode] = []
        seen: set[tuple[str, ...]] = set()
        for term in terms:
            signature = tuple(sorted(c.format_as_spec() for c in term))
            if signature in seen:
                continue
            seen.add(signature)
            nonterminals = frozenset(
                nt.name() for c in term for nt in c.get_access_points()
            )
            modes.append(
                Mode(
                    constraints=term,
                    soft=self._soft,
                    nonterminals=nonterminals,
                    signature=signature,
                )
            )
        return modes

    def _dnf_terms(self) -> list[_Term]:
        """Reduce the hard-constraint conjunction to DNF terms.

        Returns one term (a conjunction tuple) per class. Falls back to a single
        unsplit term if the product would exceed `max_modes`.
        """
        combos: list[_Term] = [()]  # one empty conjunction (the all-free mode)
        for constraint in self._hard:
            try:
                disjuncts = _disjuncts(
                    constraint, self._max_modes, self._normalize, self._present
                )
            except _TooManyModes:
                return [self._hard]
            if len(combos) * len(disjuncts) > self._max_modes:
                return [self._hard]
            new_combos = [a + b for a in combos for b in disjuncts]
            combos = new_combos
        return combos


def _splits_exactly(
    constraint: Constraint,
    children: Iterable[Any],
    present: frozenset[NonTerminal] | None,
) -> bool:
    """Whether a parenthesized conjunction means the same as its conjuncts as separate
    constraints.

    Fandango evaluates an expression on every combination of the nodes it reads, so it holds on
    an input that lacks one of them: `(len(bytes(<rle_data>)) == n and u(<compression>) > 0)`
    holds on every input without `<rle_data>`, and split, `u(<compression>) > 0` would have to
    hold on all of them. The split keeps the meaning if every field the whole reads and a
    conjunct does not occurs in every input. (A top-level `and` is a `ConjunctionConstraint`,
    whose conjuncts Fandango already evaluates one by one.)"""
    if present is None:
        return True
    reads = [set(child.get_access_points()) for child in children]
    whole = set(constraint.get_access_points()).union(*reads)
    return all(whole - read <= present for read in reads)


def _disjuncts(
    constraint: Constraint,
    max_modes: int,
    normalize: bool = False,
    present: frozenset[NonTerminal] | None = None,
) -> list[_Term]:
    """Return the disjuncts of a constraint as a list of conjunction terms.

    Each returned tuple is one alternative (a conjunction of atoms). The union of the
    alternatives is logically equivalent to `constraint`.

    - DisjunctionConstraint: union of its children's disjuncts (flattens nesting).
    - ConjunctionConstraint: cartesian product of its children's disjuncts (distributes
      `and` over `or`).
    - An opaque `and`-`ExpressionConstraint` (a parenthesized conjunction that the
      parser collapsed into one Python expression, e.g. inside an `or`-branch): split
      into its conjuncts (`decompose.split_conjuncts`) and treat exactly like a
      ConjunctionConstraint. This exposes each branch field to the classifier so it can
      be derived/domain-sampled constructively instead of being lumped into RESIDUAL.
    - Anything else: a single atom (treated opaquely).

    Args:
        constraint: The constraint to decompose.

    Returns:
        A non-empty list of conjunction terms.
    """
    if isinstance(constraint, DisjunctionConstraint):
        terms: list[_Term] = []
        for child in constraint.constraints:
            child_terms = _disjuncts(child, max_modes, normalize, present)
            if len(terms) + len(child_terms) > max_modes:
                raise _TooManyModes
            terms.extend(child_terms)
        return terms
    children = (
        constraint.constraints
        if isinstance(constraint, ConjunctionConstraint)
        else split_conjuncts(constraint)
    )
    if (
        children is not None
        and not isinstance(constraint, ConjunctionConstraint)
        and not _splits_exactly(constraint, children, present)
    ):
        children = None
    if children is not None:
        combos: list[_Term] = [()]
        for child in children:
            child_disjuncts = _disjuncts(child, max_modes, normalize, present)
            if len(combos) * len(child_disjuncts) > max_modes:
                raise _TooManyModes
            combos = [a + b for a in combos for b in child_disjuncts]
        return combos
    if normalize:
        parts = split_disjuncts(constraint)
        if parts is not None:
            terms = []
            for part in parts:
                terms.extend(_disjuncts(part, max_modes, normalize, present))
            if len(terms) <= max_modes:
                return terms
    return [(constraint,)]
