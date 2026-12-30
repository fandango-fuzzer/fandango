"""
The partition sampler: inputs drawn class by class from an inferred partition.

`inference.infer_partition` divides a specification's valid inputs into classes. The
sampler then emits inputs class by class:

  * the classes that still yield new inputs take turns (round-robin), and a class that keeps
    yielding duplicates is retired until every class is, so a degenerate class (PNG's indexed
    colour with a one-entry palette) stops absorbing the budget;
  * each output is the best of a few constructive draws of its class (`producer.Producer`): an
    unseen serialization first, then new grammar features (productions and k-paths), or, with
    adaptive random testing (`use_art`), the value distance from the class's latest outputs.

Everything random goes through the global `random` module, as the resolvers do, so one
`random.seed(...)` makes a run reproducible.

Key entry points:
    PartitionSampler(grammar, constraints).generate(count)  -> Iterator[DerivationTree]
    TablaoAlgorithm                                         -- the `--algorithm tablao` adapter
    tree_features(tree)                                     -- the novelty feature set
"""

from __future__ import annotations

import collections
import contextlib
import copy
import itertools
import math
import os
import random
import re
import time
from collections.abc import Callable, Generator, Iterator, Sequence
from typing import Any, cast

from fandango.constraints.constraint import Constraint
from fandango.constraints.forall import ForallConstraint
from fandango.constraints.soft import SoftValue
from fandango.errors import FandangoGeneratorError
from fandango.evolution.algorithm.base import GeneticAlgorithm
from fandango.evolution.algorithm.tablao.analyzer import Mode
from fandango.evolution.algorithm.tablao.caches import FitnessCache, shrink_caches
from fandango.evolution.algorithm.tablao.collector import paced
from fandango.evolution.algorithm.tablao.diversity import (
    profile_distance,
    value_profile,
)
from fandango.evolution.algorithm.tablao.goals import Goal, Goals, rule_nodes
from fandango.evolution.algorithm.tablao.guide import Guide, guided
from fandango.evolution.algorithm.tablao.inference import (
    base_turns,
    count_groups,
    families,
    infer_partition,
    value_turns,
)
from fandango.evolution.algorithm.tablao.ladder import direct, known, lookarounds
from fandango.evolution.algorithm.tablao.lift import copied_rules, lift, with_helpers
from fandango.evolution.algorithm.tablao.plan import GenerationPlan
from fandango.evolution.algorithm.tablao.producer import (
    Producer,
    fuzz_budget,
    minimal_size,
)
from fandango.evolution.algorithm.tablao.repetition import (
    count_slots,
    empty_slots,
    repetitions_present,
    residual_scope,
    slot_bound,
    stratify_counts,
)
from fandango.evolution.algorithm.tablao.resolvers import local as _local
from fandango.evolution.algorithm.tablao.resolvers.local import SearchMode
from fandango.language.grammar import FuzzingMode, nodes, regex_sampler
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.tree import DerivationTree, nodes_created
from fandango.language.tree_value import TreeValueType
from fandango.logger import LOGGER

# Candidate draws per output (at least 1).
DEFAULT_MAX_CANDIDATES = 4
# Consecutive duplicate outputs after which a class whose candidates also keep repeating is
# retired.
DEFAULT_PATIENCE = 2
# Classes a step tries before it emits a duplicate.
_DUPLICATE_TRIES = 4
# EMA weight for the per-class feature-gain rate.
_ALPHA = 0.1
# A class retires only after `patience` duplicate outputs in a row AND `_RETIRE_WINDOW`
# consecutive duplicate candidates (8 full steps): retirement is permanent, and noisier tests
# (step failures, a rate EMA) retired large but biased classes (PNG grayscale, 256 values).
_RETIRE_WINDOW = 32
# Below this recent feature-gain rate a class is feature-saturated: candidates are no longer
# searched for feature gains, only for an unseen serialization.
_SATURATED = 0.1
# Longest nonterminal path counted as a feature.
_KPATH = 3
# Extra draws a class makes when all its candidates belong to earlier classes.
_EXCLUDED_RETRIES = 8
# Extra draws a class makes when all its candidates are marked `unsolved` (`use_local_search`).
_UNSOLVED_RETRIES = 8
# Outputs of a class that no trial showed feasible (`inference.InputClass.proven`) that all
# miss its mode, after which it retires. Each output is the best of up to
# `DEFAULT_MAX_CANDIDATES + _UNSOLVED_RETRIES` draws, so this tries about a hundred.
_UNPROVEN_PATIENCE = 8
_UNPROVEN_REDRAWS = 128
_INFERRED_REDRAWS = 2048
# The base of the wait of an unproven class after an output that missed, in sampler steps.
_UNPROVEN_WAIT = 2
# Classes whose patience the unproven classes sharing a choice have between them.
_SHARED_CLASSES = 3
# Seconds the first searches of a class added on a guess get at least.
_GROWN_FLOOR = 2.0
# Seconds the first searches of an inferred class get while no step has yielded yet.
_FIRST_TRIES = (4.0, 8.0, 16.0)
# Candidates of the first tries of a class that inference did not draw from (`use_trials`
# off): few beside a step's own, so that a class without a member costs little. With 2, 4 and
# 8, two in five of TGA's run-length coded classes missed their first turn.
_FIRST_DRAWS = (8, 8, 8)
# Adaptive random testing inside a class (`use_art`): outputs of a class kept for the value
# distance (the "forgetting" variant of Chan, Chen and Towey 2006 bounds the comparisons per
# candidate), candidates per output when they are cheap, and the derivation-tree nodes per
# candidate below which a draw counts as cheap. Four candidates find as many classes and
# branches per input as the usual ten on the formats Tablao was first built on, at up to 2.4
# times the outputs per second.
_ART_MEMORY = 32
_ART_CANDIDATES = 4
_ART_CHEAP_NODES = 2000


def _label(node: DerivationTree) -> str:
    symbol = node.symbol
    if symbol.is_non_terminal:
        return node.nonterminal.name()
    value = symbol._value
    if value.is_type(TreeValueType.TRAILING_BITS_ONLY):
        return "bits:" + "".join(map(str, value._trailing_bits))  # no string form alone
    return f"'{node!s}'"


def tree_features(tree: DerivationTree, k: int = _KPATH) -> set[str]:
    """The grammar features of one tree: instantiated productions and nonterminal k-paths.

    A production is `A -> x y` over child nonterminal names and terminal values, so two trees
    that differ only in a byte value have different features; an empty expansion is `A -> ε`
    (an empty container is a distinct structure). A k-path is a chain of up to `k` nested
    nonterminals.
    """
    features: set[str] = set()
    # Trails and terminal labels repeat within a tree; each is formatted once.
    paths: dict[tuple[str, ...], list[str]] = {}
    labels: dict[int, str] = {}

    def label(node: DerivationTree) -> str:
        symbol = node.symbol
        if symbol.is_non_terminal:
            return node.nonterminal.name()
        text = labels.get(id(symbol))
        if text is None:
            text = labels[id(symbol)] = _label(node)
        return text

    stack: list[tuple[DerivationTree, tuple[str, ...]]] = [(tree, ())]
    while stack:
        node, trail = stack.pop()
        symbol = node.symbol
        if symbol.is_non_terminal:
            name = node.nonterminal.name()
            trail = (trail + (name,))[-k:]
            trail_paths = paths.get(trail)
            if trail_paths is None:
                trail_paths = paths[trail] = [
                    "path:" + "/".join(trail[start:]) for start in range(len(trail))
                ]
            features.update(trail_paths)
            features.add(
                f"{name} -> "
                + (
                    " ".join([label(c) for c in node.children])
                    if node.children
                    else "ε"
                )
            )
        stack.extend((child, trail) for child in node.children)
    return features


def _in_mode(tree: DerivationTree, mode: Mode) -> bool:
    try:
        return all(c.check(tree) for c in mode.constraints if isinstance(c, Constraint))
    except Exception:
        return False


def natural_weights(
    grammar: Grammar,
    classes: list[Any],
    grouped: dict[str, tuple[int, int, int]] | None = None,
) -> list[float]:
    """The probability of each class under Fandango's grammar fuzzer, renormalized over the
    classes that exist.

    The fuzzer takes each alternative of a rule with equal probability, so a class that fixes
    choices with k_1, ..., k_m alternatives has weight 1 / (k_1 * ... * k_m). A class of a
    repeated choice has the share of fuzzed inputs in it instead (`InputClass.natural_share`),
    as do its parts and the presence and family categories (`InputClass.shared`).
    The constraint modes of one structure (classes with the same choices) share its weight
    equally. A count group (`count_groups`) has the share of the alternatives it groups.
    """
    from fandango.language.symbols.non_terminal import NonTerminal

    def alternatives(name: str) -> int:
        rule = grammar.rules.get(NonTerminal(name))
        return max(1, len(getattr(rule, "alternatives", ()) or ()))

    modes: dict[tuple[Any, ...], int] = {}
    for input_class in classes:
        modes[input_class.choices] = modes.get(input_class.choices, 0) + 1
    raw = []
    for input_class in classes:
        weight = input_class.natural_share / modes[input_class.choices]
        repeated = {name for name, _index, _k, _kept in input_class.requirements}
        repeated |= input_class.shared
        for name, index in input_class.choices:
            if name in repeated:
                continue
            if grouped and name in grouped:
                position, members, before = grouped[name]
                weight *= (members if index == position else 1) / before
            else:
                weight /= alternatives(name)
        raw.append(weight)
    total = sum(raw)
    return [weight / total for weight in raw]


def breadth_first(keys: list[tuple[Any, ...]]) -> list[int]:
    """The positions of classes in the order of a round: every alternative of the first
    category takes a turn before any takes a second, and so on within each alternative's
    classes. `keys[i]` is class i's choices (and constraint mode), outermost first; classes
    that share a choice keep their order. In inference order, consecutive classes differ in
    their innermost choice, so a round would vary one alternative's details before reaching
    the next alternative."""

    def order(indices: list[int], depth: int) -> list[int]:
        groups: dict[Any, Any] = {}
        for i in indices:
            groups.setdefault(
                keys[i][depth] if depth < len(keys[i]) else None, []
            ).append(i)
        if list(groups) == [None]:
            return indices
        lists = [
            members if key is None else order(members, depth + 1)
            for key, members in groups.items()
        ]
        merged: list[int] = []
        for turn in range(max(len(members) for members in lists)):
            merged.extend(members[turn] for members in lists if turn < len(members))
        return merged

    return order(list(range(len(keys))), 0)


class _Class:
    """One class's producer and allocation statistics."""

    def __init__(
        self,
        grammar: Grammar,
        plan: GenerationPlan,
        start_symbol: str,
        excluded: tuple[Mode, ...] = (),
        earlier: tuple[int, ...] = (),
        local_search: bool = False,
        count_weights: bool = False,
        requirement: Callable[[DerivationTree], bool] | None = None,
        unproven: Mode | None = None,
        mode: SearchMode | None = None,
        whole: Grammar | None = None,
    ) -> None:
        # The mode of a class that no trial draw showed feasible (`InputClass.proven`): its
        # outputs are checked against it until one holds, and it retires after
        # `_UNPROVEN_PATIENCE` outputs that all miss it.
        self.unproven = unproven
        self.requirement = requirement
        self.misses = 0
        # The sampler step from which an unproven class whose output missed has turns again.
        self.due = 0
        # Whether the class was added during the run, on a guess (`PartitionSampler.grow`).
        self.grown = False
        # Modes of the earlier classes of the same structure, and those classes' positions: an
        # input satisfying one of them belongs to the first such class (first match,
        # `inference.py`), not to this one.
        self.excluded = excluded
        self.earlier = earlier
        self.producer = Producer(
            grammar,
            plan,
            start_symbol=start_symbol,
            local_search=local_search,
            count_weights=count_weights,
            requirement=requirement,
            whole=whole,
        )
        if mode is not None and hasattr(self.producer._residual_solver, "mode"):
            cast(Any, self.producer._residual_solver).mode = mode
        self.visits = 0
        # Turns that gave a new input of the class.
        self.outputs = 0
        self.duplicate_streak = 0
        self.gain_rate = 1.0
        self.duplicate_candidates = 0  # consecutive candidates that repeated an output
        # Value profiles of the class's latest outputs (`use_art`).
        self.profiles: list[dict[Any, Any]] = []

    def spread(
        self, profile: dict[Any, Any], recent: Sequence[dict[Any, Any]] = ()
    ) -> float:
        """The candidate's value distance to the nearest of the class's latest outputs, or
        before the class's first output to the nearest of `recent`, the run's latest outputs of
        every class (1.0 if there are none)."""
        memory = self.profiles or recent
        if not memory:
            return 1.0
        return min(profile_distance(profile, other) for other in memory)

    def remember(self, profile: dict[Any, Any] | None) -> None:
        """Keep the value profile of an output of this class (the latest `_ART_MEMORY`)."""
        if profile is None:
            return
        self.profiles.append(profile)
        if len(self.profiles) > _ART_MEMORY:
            del self.profiles[0]

    def owner(self, tree: DerivationTree) -> int | None:
        """The position of the earlier class `tree` belongs to, or None if it belongs here."""
        for position, mode in zip(self.earlier, self.excluded, strict=False):
            if _in_mode(tree, mode):
                return position
        return None

    @property
    def checks_owner(self) -> bool:
        """Whether a candidate can belong to another class."""
        return bool(self.excluded)

    @property
    def feature_saturated(self) -> bool:
        return self.gain_rate < _SATURATED

    def observe_candidate(self, gained: bool, unseen: bool) -> None:
        self.gain_rate = (1 - _ALPHA) * self.gain_rate + _ALPHA * (
            1.0 if gained else 0.0
        )
        self.duplicate_candidates = 0 if unseen else self.duplicate_candidates + 1

    def exhausted(self, patience: int) -> bool:
        """Retired: `patience` duplicate outputs and `_RETIRE_WINDOW` duplicate candidates, or
        `_UNPROVEN_PATIENCE` outputs of an unproven class that all missed its mode, or as
        many fresh draws of such a class that all missed a constraint: `_UNPROVEN_REDRAWS`
        for a class added on a guess (a class without a member fails every one of them, a
        class in which one draw in twenty holds almost never does), and `_INFERRED_REDRAWS`
        for an inferred class, which stands for a part of the partition. With the first
        number, which one turn can make, eight of TGA's 28 classes were retired after a turn
        of a second, and with other seeds the same classes held at their second or third."""
        if self.unproven is not None and (
            self.misses >= _UNPROVEN_PATIENCE
            or self.producer.fruitless
            >= (_UNPROVEN_REDRAWS if self.grown else _INFERRED_REDRAWS)
        ):
            return True
        return (
            self.duplicate_streak >= patience
            and self.duplicate_candidates >= _RETIRE_WINDOW
        )

    def member(self, tree: DerivationTree) -> bool:
        """Whether `tree` is not known to miss a constraint: it is not marked `unsolved`, and
        for an unproven class it satisfies the class's mode and requirement."""
        return not getattr(tree, "unsolved", False) and (
            self.unproven is None
            or (
                _in_mode(tree, self.unproven)
                and (self.requirement is None or self.requirement(tree))
            )
        )

    def holds(self, tree: DerivationTree) -> bool:
        """Whether `tree` is not known to miss a constraint (`member`); the first output of
        an unproven class that is not proves the class, and one that is counts as a miss."""
        if self.member(tree):
            self.unproven = None
            return True
        if self.unproven is not None:
            self.misses += 1
        return False

    def record_output(self, unseen: bool) -> None:
        self.visits += 1
        self.outputs += unseen
        self.duplicate_streak = 0 if unseen else self.duplicate_streak + 1


class PartitionSampler:
    """The partition sampler: emits novel inputs class by class over an inferred partition.

    Example:
        gen = PartitionSampler(grammar, constraints)
        for tree in gen.generate(1000):
            emit(str(tree))
    """

    def __init__(
        self,
        grammar: Grammar,
        constraints: list[Constraint | SoftValue],
        *,
        start_symbol: str = "<start>",
        max_classes: int | None = None,
        max_modes: int = 256,
        use_turns: bool = True,
        use_fold: bool = True,
        use_local_search: bool = True,
        use_art: bool = True,
        use_count_weights: bool = True,
        use_pairwise: bool = True,
        use_repetitions: bool = True,
        use_presence: bool = True,
        use_optional: bool = True,
        use_slots: bool = True,
        use_forms: bool = True,
        use_homogeneous: bool = True,
        use_tokens: bool = True,
        use_cases: bool = True,
        use_members: bool = True,
        use_lift: bool = True,
        use_value_turns: bool = True,
        use_families: bool = True,
        use_values: bool = True,
        use_counts: bool = True,
        use_run_memory: bool = True,
        use_blocked_turns: bool = True,
        use_trials: bool = True,
        plain: bool = False,
        art_candidates: int = _ART_CANDIDATES,
    ) -> None:
        """Infer the classes of the specification and set up one producer per class.

        The `use_*` options are all on by default; turning one off is an ablation.

        Args:
            grammar: The spec grammar.
            constraints: The spec's constraints (hard + soft), as from `parse()`.
            start_symbol: The grammar start symbol.
            max_classes: Class budget for inference; by default `DEFAULT_MAX_CLASSES`, or
                the class count of the specification's largest category if that is larger.
            max_modes: Cap on the constraint modes inference separates; beyond it the
                constraints stay one unsplit mode. With `max_classes=1` and `max_modes=1` the
                whole specification is one class (Tablao without a partition).
            use_turns: Let the classes take turns. Off (an ablation), each input's class is
                drawn at random with the probability that Fandango's grammar fuzzer gives it
                (`natural_weights`); classes, construction and candidate choice are unchanged.
            use_fold: Partially evaluate constraint modes inside inferred classes
                (`fold.py`).
            use_local_search: Satisfy residual constraints by local search on the residual
                subtrees (`resolvers/local.py`), in the trials and in generation, instead of
                re-fuzzing them (`resolvers/residual.py`).
            use_art: Choose among a step's candidates by their value distance from the class's
                latest outputs (`diversity.py`) instead of by structural novelty, and draw every
                candidate of a step while candidates are cheap instead of stopping at the first
                novel one.
            use_count_weights: Build a field of constrained length from an alternative chosen
                in proportion to the strings of that length it derives, not uniformly
                (`counting.py`).
            use_pairwise: Choose the inferred classes of categories beyond the budget so that
                every pair of their choices occurs in some class (`inference.py`).
            use_repetitions: Draw the count of every bounded repetition of structured elements
                uniformly from its bounds before its elements are built, in every class, where
                no residual constraint reads it (`repetition.CountedRepetition`).
            use_presence: Infer the deepest level of nesting an input reaches as a category
                (`inference.presence_chains`).
            use_optional: Infer whether an optional part of a repeated choice's first
                occurrence is present, and which value an enumeration it holds once takes, as
                categories (`inference._optional_parts`).
            use_slots: Infer the richest level of structure that parallel slots of the input
                hold as a category (`inference.slot_chains`).
            use_forms: Infer whether an input takes a marked form that every level of its
                nesting offers (a multi-line string, a line break inside an array) as a
                category (`inference.form_chains`).
            use_homogeneous: Split a repeated choice by the alternative that every occurrence
                takes, with a class for the inputs that mix them, instead of by its first
                occurrence, and split the choices inside a homogeneous class (`inference.py`).
            use_tokens: Split repeated choices between lexical tokens only after the
                structural ones, and hold back only those by the half-budget rule
                (`inference.py`).
            use_cases: Fold a subexpression over fields with a few literal values when it
                takes one value on all of them, so that a helper function the analysis cannot
                read still decides a class's feasibility (`fold.literal_values`).
            use_members: Split a membership in a few literal values that folding leaves plain
                inside a class (a mask that only one compression and bit count allow) into one
                class per value, after the structural splits and within the budget
                (`inference.py`).
            use_value_turns: With turns (`use_turns`), give the small enumerations that a
                class leaves unsplit their values in turn within the class, one per output of
                the class, instead of leaving them to chance (`inference.value_turns`).
            use_lift: Move constraints that enumerate one field's values into the field's rule
                before inference (`lift.py`), so a choice written as a constraint has the
                classes of one written as grammar alternatives.
            use_families: Split a choice of numbered sibling copies (`<entry1>` to
                `<entry4>`) by the alternative that every copy takes, with one class for the
                mixes (`families` in `inference.py`), instead of the first copy's choice alone.
            use_values: Rank a choice that selects a value rather than a structure (an
                argument in 1, 2, 4 or 8 bytes, an optional space before '>', an array of one
                to four items) with the literal enumerations, after the structural choices
                (`inference.value_choices`).
            use_counts: Group the alternatives of a choice that hold one element repeated 0, 1,
                ..., m times behind a header of their count (arrays of up to four items, each
                count with a header of its own) into one structure whose count is drawn inside it, so the choice splits
                by structure (`inference.count_groups`).
            use_run_memory: With `use_art`, measure a class's candidates before its first
                output against the run's latest outputs of every class, instead of taking the
                first.
            use_blocked_turns: With value turns, let the categories the budget blocked take
                turns within each class after its own draw: a choice held once takes each
                alternative, a choice held several times or a family its least alternative at
                every occurrence (`inference.base_turns`).
            use_trials: Let inference draw from every class to drop the ones without a
                member. Off, every class starts unproven and its own outputs prove or retire
                it, which `TablaoAlgorithm` asks for when its other sources put out meanwhile.
            plain: Take the classes as the paper's Algorithm 1 does: always the class with the
                fewest turns, ties in the fixed order; a turn that builds no valid input gives
                none; and a search for a residual constraint is always one by moves
                (`SearchMode`). `rounding` still holds, if the caller sets it.
            art_candidates: Candidates drawn per output with `use_art` while they are cheap.
        """
        # Lifted once here, so that the classes' repetition counts and the natural weights see
        # the grammar and constraints inference saw.
        lifted: list[str] = []
        if use_lift:
            grammar, constraints, lifted = lift(grammar, constraints)
        grouped: dict[str, tuple[int, int, int]] = {}
        if use_counts:
            grammar, grouped = count_groups(grammar)
        hard = [c for c in constraints if isinstance(c, Constraint)]
        classes, self.inference = infer_partition(
            grammar,
            constraints,
            start_symbol=start_symbol,
            max_classes=max_classes,
            max_modes=max_modes,
            use_fold=use_fold,
            pairwise=use_pairwise,
            local_search=use_local_search,
            count_weights=use_count_weights,
            use_presence=use_presence,
            use_optional=use_optional,
            use_slots=use_slots,
            use_forms=use_forms,
            homogeneous=use_homogeneous,
            tokens=use_tokens,
            cases=use_cases,
            members=use_members,
            use_lift=False,
            use_families=use_families,
            values=use_values,
            trials=use_trials,
        )
        self._use_trials = use_trials
        self._plain = plain
        self.inference.lifted_symbols = lifted
        self.inference.count_groups = sorted(grouped)
        # What `grow` needs to add classes during the run. Inference read a choice between
        # helpers of one literal each as a choice between the literals; a class is grown, as
        # every producer draws, with the helpers in their place (`with_helpers`).
        self._grow_base = (
            with_helpers(grammar),
            start_symbol,
            use_local_search,
            use_count_weights,
            classes[0].plan if classes else None,
        )
        self._grown: set[frozenset[Any]] = set()
        # A grown class is checked against every hard constraint: one that folding shows
        # infeasible is not added (`_grown_class`), and one whose outputs all miss retires
        # like an inferred class that no trial showed feasible.
        self._grow_mode = Mode(
            constraints=tuple(hard),
            soft=(),
            nonterminals=frozenset(
                nt.name() for c in hard for nt in c.get_access_points()
            ),
            signature=(),
        )
        self._grow_cases = use_cases and use_fold
        self._barred: set[frozenset[Any]] = set()
        # With `use_repetitions` each class draws from a copy of its grammar whose repetition
        # counts are drawn first, outside what its residual constraints read; classes with the
        # same grammar and scope share the copy.
        grammars: dict[tuple[Any, ...], Grammar] = {}
        keys = [
            (id(i.grammar), residual_scope(i.grammar, i.plan))
            if use_repetitions
            else None
            for i in classes
        ]
        for i, key in zip(classes, keys, strict=False):
            if key is not None and key not in grammars:
                grammars[key] = stratify_counts(i.grammar, hard, key[1])
        # One way of searching for all the classes (`SearchMode`).
        self._search_mode = SearchMode(switches=not plain)
        self._classes = [
            _Class(
                grammars.get(cast(Any, key), i.grammar),
                i.plan,
                start_symbol,
                i.excluded,
                i.earlier,
                local_search=use_local_search,
                count_weights=use_count_weights,
                requirement=i.requirement,
                unproven=None if i.proven else i.mode,
                mode=self._search_mode,
                whole=grammar,
            )
            for i, key in zip(classes, keys, strict=False)
        ]
        if use_turns and use_value_turns:
            start = NonTerminal(start_symbol)
            for input_class, class_ in zip(classes, self._classes, strict=False):
                class_.producer.value_turns = tuple(
                    value_turns(class_.producer._grammar, start, input_class.plan)
                )
            if use_blocked_turns:
                family_members = {
                    NonTerminal(f"<family{index}>"): members
                    for index, members in enumerate(families(grammar, start))
                }
                for input_class, class_ in zip(classes, self._classes, strict=False):
                    class_.producer.base_turns = tuple(
                        base_turns(
                            class_.producer._grammar,
                            start,
                            input_class.plan,
                            list(self.inference.blocked_symbols),
                            family_members,
                            set(class_.producer.value_turns),
                        )
                    )
        self.labels = [i.label for i in classes]
        # A round's order: breadth-first over the classes' choices (`breadth_first`).
        turns = breadth_first([(*i.choices, ("mode", i.mode_index)) for i in classes])
        self._turn = {
            id(self._classes[position]): rank for rank, position in enumerate(turns)
        }
        self._steps = 0
        # The inferred classes by the choices they make (`_missed`).
        self._choices: dict[int, tuple[Any, ...]] = {}
        self._sharing: dict[tuple[Any, ...], list[_Class]] = {}
        for input_class, class_ in zip(classes, self._classes, strict=False):
            self._choices[id(class_)] = tuple(input_class.choices)
            for choice in input_class.choices:
                self._sharing.setdefault(choice, []).append(class_)
        if use_turns and use_value_turns:
            # The classes of a round take different values of the enumerations they leave free
            # after their first (`turn_values`).
            for class_ in self._classes:
                class_.producer.turn_offset = self._turn[id(class_)]
        # Without turns: the probability of drawing each class.
        self._weights = (
            None if use_turns else natural_weights(grammar, classes, grouped)
        )
        # Index of the class that produced the latest output; it plays no part in generation.
        self.last_class: int | None = None
        # Whether only classes that wait for a turn of the first rounds have turns (`waits`;
        # set by the caller).
        self.rounding = False
        self.rounds = 1
        # Seconds a step that ends in a valid output takes, lately (set by the caller).
        self.typical_step = 0.0
        self._max_candidates = DEFAULT_MAX_CANDIDATES
        self._patience = DEFAULT_PATIENCE
        self._art = use_art
        self._art_candidates = max(self._max_candidates, art_candidates)
        # Value profile of the candidate `_best_candidate` returned last (`use_art`), and the
        # profiles of the run's latest outputs, against which a class's first candidates are
        # measured before it has outputs of its own (adaptive random testing compares a
        # candidate with the tests executed so far; a class's first round would otherwise
        # take each class's first draw).
        self._last_profile: dict[Any, Any] | None = None
        self._recent: list[dict[Any, Any]] = []
        self._run_memory = use_run_memory
        self._seen: set[str] = set()
        self._emitted: set[str] = set()

    def grow(self, edges: set[tuple[str, str]]) -> bool:
        """Add a class for grammar edges an output reached first (growing classes).

        For each new edge from a nonterminal to one of its alternatives' direct nonterminals,
        where exactly one alternative holds that nonterminal, the class's grammar fixes that
        alternative. The class then takes turns like an inferred one: the sampler's solver
        fills the region another source (Fandango's algorithm) only touched once. Returns
        whether a class was added; at most `_MAX_GROWN` are.
        """
        grammar, start_symbol, local_search, count_weights, plan = self._grow_base
        if plan is None or len(self._grown) >= _MAX_GROWN:
            return False
        choices = []
        for parent, child in sorted(edges):
            symbol = NonTerminal(parent)
            rule = grammar.rules.get(symbol)
            alternatives = getattr(rule, "alternatives", None)
            if not alternatives or len(alternatives) < 2:
                continue
            holding = [
                index
                for index, alternative in enumerate(alternatives)
                if child in _direct_nonterminals(alternative)
            ]
            if len(holding) == 1:
                choices.append((symbol, holding[0]))
        key = frozenset((symbol.name(), index) for symbol, index in choices)
        if not choices or key in self._grown or key in self._barred:
            return False
        class_ = self._grown_class(key, choices[:_GROWN_CHOICES])
        if class_ is None:
            return False
        self._classes.append(class_)
        self._turn[id(class_)] = len(self._turn)
        self.labels.append("grown:" + ",".join(f"{n}={i}" for n, i in sorted(key)))
        return True

    def _grown_class(self, key: frozenset[Any], choices: list[Any]) -> _Class | None:
        """The class whose grammar takes each of `choices` (nonterminal, alternative), or None
        if it cannot be built or the hard constraints cannot hold in it (`fold_mode`, which is
        exact: a header alternative that a constraint on the header's size leaves out)."""
        from fandango.evolution.algorithm.tablao.fold import fold_mode
        from fandango.evolution.algorithm.tablao.inference import (
            ending,
            restrict,
            specialize,
        )

        grammar, start_symbol, local_search, count_weights, plan = self._grow_base
        if plan is None:
            return None
        try:
            grown = grammar
            for symbol, index in choices:
                narrowed = specialize(grown, symbol, index)
                if symbol not in ending(narrowed):
                    # The alternative leads back to its symbol (`<e> ::= <e> <op> <e>`):
                    # alone it has no derivation that ends, and Fandango would derive it
                    # until the interpreter's stack is full. The symbol keeps beside it
                    # the shortest alternative with which it ends.
                    alternatives = cast(Alternative, grown.rules[symbol]).alternatives
                    for base in sorted(
                        range(len(alternatives)),
                        key=lambda i: alternatives[i].distance_to_completion,
                    ):
                        narrowed = restrict(grown, symbol, sorted({index, base}))
                        if symbol in ending(narrowed):
                            break
                grown = narrowed
            if NonTerminal(start_symbol) not in ending(grown):
                self._barred.add(key)
                return None
            if (
                fold_mode(
                    self._grow_mode, grown, NonTerminal(start_symbol), self._grow_cases
                )
                is None
            ):
                self._barred.add(key)
                return None
            class_ = _Class(
                grown,
                plan,
                start_symbol,
                local_search=local_search,
                count_weights=count_weights,
                unproven=self._grow_mode,
                mode=self._search_mode,
            )
        except Exception:
            self._barred.add(key)
            return None
        class_.grown = True
        self._grown.add(key)
        return class_

    def grow_toward(self, seen: set[tuple[str, str]], count: int = 4) -> int:
        """Add classes aimed at grammar edges no output has used yet (directed growth).

        For an unused edge from A to B, the class's grammar takes, at every choice on a
        shortest path from the start symbol to A, the alternative that leads on, and at A an
        alternative holding B. Returns the number of classes added.
        """
        grammar, start_symbol, local_search, count_weights, plan = self._grow_base
        if plan is None:
            return 0
        if not hasattr(self, "_graph"):
            self._graph = _choice_graph(grammar)
        graph = self._graph
        # Shortest choice paths from the start symbol: node -> (parent, choice taken there).
        paths: dict[str, tuple[str | None, int | None]] = {start_symbol: (None, None)}
        frontier = [start_symbol]
        while frontier:
            following = []
            for name in frontier:
                for index, targets in graph.get(name, ()):
                    for target in targets:
                        if target not in paths:
                            paths[target] = (name, index)
                            following.append(target)
            frontier = following
        added = 0
        # The helpers of `count_groups` are in no output (`_ungroup`): an edge into one is
        # never used, and one out of it is used as an edge of the rule it stands in.
        owner = {
            f"<{name[1:-1]}_counted>": name for name in self.inference.count_groups
        }
        candidates = [
            (a, i, b)
            for a in graph
            for i, targets in graph[a]
            for b in targets
            if b not in owner and (owner.get(a, a), b) not in seen and a in paths
        ]
        random.shuffle(candidates)
        for a, index, b in candidates:
            if added >= count or len(self._grown) >= _MAX_GROWN:
                break
            choices = {a: index}
            node = a
            while paths[node][0] is not None:
                parent, via = cast(tuple[str, int | None], paths[node])
                if via is not None and parent not in choices:
                    choices[parent] = via
                node = parent
            # Only choices among several alternatives fix anything.
            fixed = [(n, i) for n, i in choices.items() if i is not None and i >= 0]
            key = frozenset(fixed)
            if not fixed or key in self._grown or key in self._barred:
                continue
            class_ = self._grown_class(
                key, [(NonTerminal(name), i) for name, i in fixed]
            )
            if class_ is None:
                continue
            self._classes.append(class_)
            self._turn[id(class_)] = len(self._turn)
            self.labels.append(f"toward:{a}->{b}")
            added += 1
        return added

    @property
    def mender(self) -> Producer | None:
        """A producer for the whole grammar, used to repair a valid tree after one of its
        parts was replaced (`Producer.mend`); None without a plan. Its residual search is
        short: most of the tree already holds."""
        if not hasattr(self, "_mender"):
            grammar, start_symbol, local_search, count_weights, plan = self._grow_base
            self._mender = (
                None
                if plan is None
                else Producer(
                    grammar,
                    plan,
                    start_symbol=start_symbol,
                    local_search=local_search,
                    count_weights=count_weights,
                    search_steps=_GRAFT_SEARCH_STEPS,
                )
            )
        return self._mender

    @property
    def num_classes(self) -> int:
        """The number of classes."""
        return len(self._classes)

    def class_outputs(self) -> list[int]:
        """Outputs emitted so far by each class, in class order."""
        return [class_.visits for class_ in self._classes]

    def exhausted(self) -> list[bool]:
        """Whether each class is currently retired for yielding only duplicates."""
        return [class_.exhausted(self._patience) for class_ in self._classes]

    def generate(self, count: int) -> Iterator[DerivationTree]:
        """Yield `count` valid trees, each the most novel of its class's candidates."""
        for _ in range(max(0, count)):
            yield self.step()

    def step(self) -> DerivationTree:
        """Select a class, emit its best candidate, and update the allocator.

        When the best candidate is a duplicate, up to `_DUPLICATE_TRIES` classes are tried in
        turn and the first new output among them is emitted; only if none has one is the first
        duplicate emitted. Every tried class has had its turn and counts its duplicate. An
        output known to miss a constraint (marked `unsolved`, or of an unproven class and
        outside its mode) is passed over as a duplicate is, and emitted only if no tried class
        has one that is not.
        """
        tried: set[int] = set()
        fallback: tuple[DerivationTree, str, set[str], int] | None = None
        fallback_profile: tuple[_Class, dict[Any, Any] | None] | None = None
        fallback_holds = False
        self._steps += 1
        deadline = _local.DEADLINE[0]
        error: Exception | None = None
        for _ in range(_DUPLICATE_TRIES):
            if tried and deadline is not None and time.monotonic() >= deadline:
                # The step's time is up: a further class would search for nothing, and
                # the turn would count against it.
                break
            class_ = self._select(tried)
            if class_ is None:
                break
            tried.add(id(class_))
            # The class's enumerations left free take the values of its next turn.
            class_.producer.turn = class_.visits
            if deadline is not None and class_.unproven is not None:
                left = self._search_seconds(class_, deadline - time.monotonic())
                _local.DEADLINE[0] = time.monotonic() + left
            began = time.monotonic()
            try:
                tree, unseen, key, features, owner = self._best_candidate(class_)
            except (FandangoGeneratorError, RecursionError) as raised:
                # A draw that cannot be built is a turn like one that misses: uncounted,
                # the class stayed the least served and took every step (the first class
                # of WOFF2, 24 steps in a row).
                error = raised
                class_.record_output(False)
                if class_.unproven is not None:
                    class_.misses += 1
                    self._missed(class_)
                continue
            finally:
                _local.DEADLINE[0] = deadline
            holds = owner is not None or class_.holds(tree)
            if not holds and class_.unproven is not None:
                self._missed(class_)
            class_.record_output(unseen and holds)
            position = self._classes.index(class_) if owner is None else owner
            if unseen and holds:
                # What a class that yields takes, without the classes tried before it.
                took = time.monotonic() - began
                self.typical_step = (
                    0.8 * self.typical_step + 0.2 * took if self.typical_step else took
                )
                self._remember(class_, self._last_profile)
                return self._emit(tree, key, features, position)
            if fallback is None or (holds and not fallback_holds):
                fallback = (tree, key, features, position)
                fallback_profile = (class_, self._last_profile)
                fallback_holds = holds
        if (
            fallback is not None
            and not fallback_holds
            and deadline is None
            and not self._plain
        ):
            # The classes known to have members may all have retired for their repeats, and
            # the others only miss: a repeat is a valid output. In a portfolio the turn goes
            # to another source instead.
            proven = [
                c for c in self._classes if c.unproven is None and id(c) not in tried
            ]
            if proven:
                class_ = min(proven, key=lambda c: (c.visits, self._turn[id(c)]))
                class_.producer.turn = class_.visits
                tree, unseen, key, features, owner = self._best_candidate(class_)
                class_.record_output(unseen)
                if owner is not None or class_.holds(tree):
                    position = self._classes.index(class_) if owner is None else owner
                    fallback = (tree, key, features, position)
                    fallback_profile = (class_, self._last_profile)
        if fallback is None:
            assert error is not None
            raise error
        if fallback_profile is not None:
            self._remember(*fallback_profile)
        return self._emit(*fallback)

    def _search_seconds(self, class_: _Class, left: float) -> float:
        """The seconds of the `left` ones of a step that the search of an unproven class gets.

        A class that no output has shown to have a member gets less time: one without any
        member (its constraints are opaque calls) would take a full search at every turn
        until it retires. Once the steps that yield tell how long one takes, such a class
        gets three of them: the search of one class added on a guess took 57 of the 330
        seconds of a PHP run. Until then nothing tells how long a search that succeeds
        takes, so an inferred class gets `_FIRST_TRIES` seconds for its first searches, each
        longer than the one before, then a whole step, then a third; a guessed one gets a
        third from the start. Where no class is proven at the start (JPG, whose constraints
        are calls) whole steps for the first searches gave the first two classes 60 of the
        first 260 seconds of a run for no output, before the classes that solve within 3 to
        8 seconds had a turn.
        """
        if self.typical_step:
            least = _GROWN_FLOOR
            if not class_.grown and class_.misses < len(_FIRST_TRIES):
                least = _FIRST_TRIES[class_.misses]
            return min(left, max(least, 3 * self.typical_step))
        if class_.grown or class_.misses > len(_FIRST_TRIES):
            return left / 3
        if class_.misses < len(_FIRST_TRIES):
            return min(left, _FIRST_TRIES[class_.misses])
        return left

    def _missed(self, class_: _Class) -> None:
        """Note that an output of an unproven class missed.

        The class waits `_UNPROVEN_WAIT ** misses` steps: its first tries come at once, and
        a class without any member then leaves the turns to the classes that yield. Where
        other classes do yield, the misses of the classes that share a choice count
        together: once each of them has missed, none has held and they have as many misses
        between them as retire `_SHARED_CLASSES` classes, all retire (WOFF2's 27 classes of
        a directory with one entry, which the font data decides and no draw can choose).
        """
        if self._plain:
            return
        class_.due = self._steps + _UNPROVEN_WAIT**class_.misses
        for choice in self._choices.get(id(class_), ()):
            sharing = self._sharing[choice]
            if (
                all(c.unproven is not None and c.misses for c in sharing)
                and sum(c.misses for c in sharing)
                >= _SHARED_CLASSES * _UNPROVEN_PATIENCE
                and any(c.unproven is None for c in self._classes)
            ):
                for other in sharing:
                    other.misses = max(other.misses, _UNPROVEN_PATIENCE)

    def waits(self, class_: _Class) -> bool:
        """Whether `class_` is still owed a turn of the first rounds: `rounds` inputs, or one
        per value of the largest enumeration it leaves free where that is more
        (`value_turns`: WAVE's 8 channel counts). A turn that missed is made up for, up to
        `_ROUND_MISSES` of them. With `rounds` 0 one input is enough. Classes added during
        the run wait for nothing."""
        if class_.grown or class_.exhausted(self._patience):
            return False
        rules = class_.producer._grammar.rules
        owed = max(
            1,
            self.rounds,
            *(
                len(cast(Alternative, rules[symbol]).alternatives)
                for symbol in class_.producer.value_turns
                if self.rounds
            ),
        )
        return class_.outputs < owed and class_.visits < owed + _ROUND_MISSES

    @property
    def spent(self) -> bool:
        """Whether every class has retired: no step can yield until a class is added."""
        return all(class_.exhausted(self._patience) for class_ in self._classes)

    def _remember(self, class_: _Class, profile: dict[Any, Any] | None) -> None:
        """Keep an output's value profile in its class's memory and in the run's."""
        class_.remember(profile)
        if profile is not None and self._run_memory:
            self._recent.append(profile)
            if len(self._recent) > _ART_MEMORY:
                del self._recent[0]

    def _emit(
        self, tree: DerivationTree, key: str, features: set[str], position: int
    ) -> DerivationTree:
        self._emitted.add(key)
        self._seen |= features
        self.last_class = position
        return tree

    def _select(self, skip: set[int] | frozenset[int] = frozenset()) -> _Class | None:
        """The least-served class among those not retired, in the order of a round
        (`breadth_first`).

        Classes that still yield new inputs share the budget equally, and a class that keeps
        yielding duplicates retires, so a degenerate class stops absorbing the budget. Without
        turns, a class is drawn at random with its natural weight instead.
        """
        if self._weights is not None:
            choices = [
                (c, w)
                for c, w in zip(self._classes, self._weights, strict=False)
                if id(c) not in skip
            ]
            if not choices:
                return None
            return random.choices([c for c, _w in choices], [w for _c, w in choices])[0]
        if self._plain:
            waiting = (
                [class_ for class_ in self._classes if self.waits(class_)]
                if self.rounding
                else []
            )
            active = (
                waiting
                or [
                    class_
                    for class_ in self._classes
                    if not class_.exhausted(self._patience)
                ]
                or self._classes
            )
            return min(
                (class_ for class_ in active if id(class_) not in skip),
                key=lambda class_: (class_.visits, self._turn[id(class_)]),
                default=None,
            )
        if self.rounding:
            # A class that missed its turn is not stood in for by one that had its own: on
            # TGA the first class came out again as the sixth input. It has another turn
            # once the others had theirs.
            waiting = [class_ for class_ in self._classes if self.waits(class_)]
            if waiting:
                return min(
                    (class_ for class_ in waiting if id(class_) not in skip),
                    key=lambda class_: (
                        class_.visits,
                        class_.unproven is not None,
                        self._turn[id(class_)],
                    ),
                    default=None,
                )
        active = [
            class_ for class_ in self._classes if not class_.exhausted(self._patience)
        ] or self._classes
        active = [class_ for class_ in active if id(class_) not in skip]
        due = [class_ for class_ in active if class_.due <= self._steps]
        if not due and skip:
            return None  # the classes left are waiting after a miss (`_UNPROVEN_WAIT`)
        active = due or active
        if not active:
            return None
        if skip:
            # After a class without an output in this step, one known to have members:
            # the tries of the classes that may have none then come one to a step, each
            # followed by an output, instead of four to a step without any.
            return min(
                active,
                key=lambda class_: (
                    class_.unproven is not None,
                    class_.visits,
                    self._turn[id(class_)],
                ),
            )
        # Of the least served, a class known to have members comes first.
        return min(
            active,
            key=lambda class_: (
                class_.visits,
                class_.unproven is not None,
                self._turn[id(class_)],
            ),
        )

    def _best_candidate(
        self, class_: _Class
    ) -> tuple[DerivationTree, bool, str, set[str], int | None]:
        """The class's best candidate: (tree, unseen, key, features, owner).

        A candidate that satisfies an earlier class's mode belongs to that class (`owner`)
        and is not a member of this one; it is returned only if every draw, including
        `_EXCLUDED_RETRIES` extra ones, belonged elsewhere. A candidate that is known to miss a
        constraint (with local search the producer marks a tree `unsolved` when its residual
        search failed or a domain constraint fails on it) ranks after every other, and while
        every candidate drawn has failed, up to `_UNSOLVED_RETRIES` more are drawn.
        """
        best: tuple[bool, int, DerivationTree, str, set[str]] | None = None
        # Whether `best` (without ART) is not marked `unsolved`, and whether any member
        # candidate is not.
        best_solved = False
        solved_drawn = False
        # With ART: (unseen, gain, spread, tree, key, features, profile) per member candidate.
        pool: list[tuple[Any, ...]] = []
        foreign: tuple[DerivationTree, str, set[str], int] | None = None
        draws = 0
        step_work = 0
        self._last_profile = None
        # The first tries of a class without trial draws are as short as a trial: a few
        # candidates, the first member of which is taken where a draw is expensive
        # (`_FIRST_DRAWS`). Where it is cheap the class draws on and chooses among its
        # members as a proven class does: with the first one, XML's first 10 inputs came
        # from 8 of its classes, and from 10 with a choice. Its later tries, and the tries of
        # a class that trials left unproven, draw as a proven class does.
        few = (
            _FIRST_DRAWS[class_.misses]
            if not self._use_trials
            and class_.unproven is not None
            and class_.misses < len(_FIRST_DRAWS)
            else None
        )
        first_member: tuple[Any, ...] | None = None
        members: list[tuple[Any, ...]] = []  # the candidates of `pool` that are members

        def limit() -> int:
            # With ART, candidates are drawn up to the larger set while they are cheap.
            if self._art and draws and step_work < _ART_CHEAP_NODES * draws:
                return self._art_candidates
            return self._max_candidates

        from fandango.evolution.algorithm.tablao.resolvers import local as _local

        def more() -> bool:
            if few is not None and (
                first_member is None
                or not self._art
                or step_work >= _ART_CHEAP_NODES * draws
            ):
                return draws < few and first_member is None
            return (
                draws < limit()
                or (best is None and draws < self._max_candidates + _EXCLUDED_RETRIES)
                or (
                    best is not None
                    and not solved_drawn
                    and draws < limit() + _UNSOLVED_RETRIES
                )
            )

        while (draws == 0 or not _local._expired()) and more():
            draws += 1
            built = nodes_created()
            tree = class_.producer.produce_one()
            work = nodes_created() - built
            step_work += work
            key = str(tree)
            owner = class_.owner(tree) if class_.checks_owner else None
            if owner is not None:  # a member of an earlier class, not of this one
                class_.observe_candidate(False, False)
                if foreign is None:
                    foreign = (tree, key, tree_features(tree), owner)
                continue
            unseen = key not in self._emitted
            solved = not getattr(tree, "unsolved", False)
            solved_drawn = solved_drawn or solved
            features = tree_features(tree)
            gain = sum(1 for feature in features if feature not in self._seen)
            class_.observe_candidate(gain > 0, unseen)
            member = few is not None and class_.member(tree)
            if member and first_member is None:
                first_member = (tree, unseen, key, features)
            if self._art:
                profile = value_profile(tree)
                pool.append(
                    (
                        unseen,
                        gain,
                        class_.spread(profile, self._recent),
                        tree,
                        key,
                        features,
                        profile,
                    )
                )
                if member:
                    members.append(pool[-1])
                best = best or (unseen, 0, tree, key, features)
                # An expensive draw that is new is taken at once; the value distance decides
                # among cheap candidates, and among those that add nothing.
                # In a class's first tries it has to be a member too.
                if (
                    solved
                    and unseen
                    and gain > 0
                    and step_work >= _ART_CHEAP_NODES * draws
                    and (few is None or member)
                ):
                    break
                continue
            if best is None or (solved, unseen, gain) > (best_solved, best[0], best[1]):
                best = (unseen, gain, tree, key, features)
                best_solved = solved
            if solved and unseen and (gain > 0 or class_.feature_saturated):
                break
        if members:
            pool = members
        elif first_member is not None:
            tree, unseen, key, features = first_member
            return tree, unseen, key, features, None
        if best is None:
            assert foreign is not None
            tree, key, features, owner = foreign
            return tree, False, key, features, owner
        if pool:
            # The candidate whose values are farthest from the class's latest outputs. Adding
            # structural novelty to the score favoured the largest candidate (it has the most
            # new features), which drew nested documents to the deepest level; the novelty
            # still decides the early stop above. A
            # candidate marked `unsolved` comes after every other, and an unseen one before a
            # duplicate.
            chosen = max(
                pool, key=lambda c: (not getattr(c[3], "unsolved", False), c[0], c[2])
            )
            unseen, _gain, _spread, tree, key, features, self._last_profile = chosen
            return tree, unseen, key, features, None
        unseen, _gain, tree, key, features = best
        return tree, unseen, key, features, None


# The sources beyond the paper's algorithm: with one of these options, or TABLAO_EXTRAS=1,
# Fandango's genetic algorithm takes turns with the partition sampler, and copies and grafts of
# earlier outputs come between.
_EXTRAS = frozenset(
    {
        "portfolio",
        "genetic",
        "variants",
        "grow",
        "graft",
        "guide",
        "partition",
        "order",
        "rounds",
        "relay",
        "recount",
        "counts",
        "renew",
    }
)


class TablaoAlgorithm(GeneticAlgorithm):
    """GeneticAlgorithm adapter for the partition sampler, selected with
    `--algorithm tablao`.

    Standard GA keyword arguments are accepted and ignored, with a warning for those that
    would have shaped the outputs. With `max_generations` set, `generate()` yields
    `max_generations * population_size` outputs, else indefinitely, unless an output meets
    `stop_criterion` or `stop_after_seconds` have passed.
    """

    @direct()
    @paced()
    def __init__(
        self,
        grammar: Grammar,
        constraints: list[Constraint | SoftValue],
        population_size: int = 100,
        *,
        start_symbol: str = "<start>",
        random_seed: int | None = None,
        stop_criterion: Callable[[DerivationTree], bool] | None = None,
        stop_after_seconds: int | None = None,
        tablao_options: dict[Any, Any] | None = None,
        **_ignored: object,
    ) -> None:
        if random_seed is not None:
            random.seed(random_seed)
        if any(isinstance(c, SoftValue) for c in constraints):
            LOGGER.warning(
                "The 'tablao' algorithm ignores soft constraints (minimizing and "
                "maximizing). Use the 'simple' algorithm for these."
            )
        for setting in ("initial_population", "use_fcc"):
            if _ignored.get(setting):
                LOGGER.warning(f"The 'tablao' algorithm ignores {setting!r}")
        self._stop_criterion = stop_criterion
        self._stop_after_seconds = stop_after_seconds
        self._stop_at: float | None = None
        self._population_size = max(1, population_size)
        # `tablao_options`: `PartitionSampler` keyword overrides (the evaluation's ablations).
        self._sampler_args = (
            grammar,
            constraints,
            start_symbol,
            dict(tablao_options or {}),
        )
        self._hard = [c for c in constraints if isinstance(c, Constraint)]
        options = dict(tablao_options or {})
        # `plain`, the default: the partition sampler alone, as the paper describes it
        # (`_plain_outputs`). `_EXTRAS` turn on the sources below, each off with its own option.
        self._plain = bool(
            options.setdefault(
                "plain",
                not (_EXTRAS & options.keys() or os.environ.get("TABLAO_EXTRAS")),
            )
        )
        self._variants_per_output = options.pop(
            "variants", int(os.environ.get("TABLAO_VARIANTS", _VARIANTS))
        )
        # With `portfolio` Fandango's own algorithm takes turns with the partition sampler.
        self._portfolio = options.pop("portfolio", not os.environ.get("TABLAO_ALONE"))
        # Add classes for the regions Fandango's algorithm reaches first (`PartitionSampler.grow`).
        self._grow = options.pop("grow", not os.environ.get("TABLAO_NO_GROW"))
        # Reach unused grammar edges by grafting them into valid outputs (`_graft_outputs`).
        self._graft = options.pop("graft", not os.environ.get("TABLAO_NO_GRAFT"))
        # Steer derivations to the options no output has taken (`guide.py`).
        guide = options.pop("guide", not os.environ.get("TABLAO_NO_GUIDE"))
        # Ablations: a run without one of its sources, or with its outputs put out in the
        # order they are made.
        self._partition = options.pop(
            "partition", not os.environ.get("TABLAO_NO_PARTITION")
        )
        self._genetic = options.pop("genetic", not os.environ.get("TABLAO_NO_GENETIC"))
        self._order = options.pop("order", not os.environ.get("TABLAO_NO_ORDER"))
        # Every class of the partition has its first turn before copies and other sources
        # (`_first_round`).
        self._rounds = int(
            options.pop("rounds", os.environ.get("TABLAO_ROUNDS", _ROUNDS))
        )
        # Copies are judged by the options and iteration counts they find, against what a
        # new output of a source finds, until the sources stop finding them (`_variants`).
        self._relay = options.pop("relay", bool(os.environ.get("TABLAO_RELAY")))
        # Copies in which a field that a constraint or a computed count names takes a new
        # value, the tree then repaired (`_recount`); per field, its tries and finds.
        self._recounting = options.pop(
            "recount", bool(os.environ.get("TABLAO_RECOUNT"))
        )
        self._recounted: dict[str, list[float]] = {}
        self._recount_last = ""
        # Copies aimed at a computed count no output has taken (`_counted_copy`); with
        # "all", at any option or iteration count no output has taken.
        counts = options.pop("counts", os.environ.get("TABLAO_COUNTS") or False)
        self._counting = bool(counts)
        self._counting_all = counts == "all"
        self._count_goals: list[Any] | None = None
        self._count_fails: dict[Any, Any] = {}
        # Fandango's algorithm starts over from a new population once its outputs have
        # stopped bringing anything (`_genetic_outputs`): "fresh" from random draws, "seeded"
        # with outputs of the run that hold what the fewest outputs hold. Off with "".
        self._renew = options.pop("renew", os.environ.get("TABLAO_RENEW", ""))
        if self._renew not in ("", "fresh", "seeded"):
            raise ValueError(
                f"renew must be '', 'fresh' or 'seeded', not {self._renew!r}"
            )
        if self._plain:
            self._portfolio = self._grow = self._graft = False
            self._variants_per_output = 0
        if self._portfolio:
            # The other sources put out while the classes prove themselves, so inference
            # draws no trials (`PartitionSampler`'s `use_trials`).
            options.setdefault("use_trials", bool(os.environ.get("TABLAO_TRIALS")))
        self._ga_args: dict[str, Any] = dict(
            population_size=population_size,
            start_symbol=start_symbol,
            **{k: v for k, v in _ignored.items() if k in _GA_KEYS},
        )
        self._sampler_args = (grammar, constraints, start_symbol, options)
        from fandango.evolution.algorithm.tablao.producer import repetition_bounds

        counts = repetition_bounds(grammar)
        self._gate: list[Constraint | _EmptyCounts] = [
            *self._hard,
            *(c for c in counts if c not in self._hard),
        ]
        # The repetition each computed count of the gate counts (`_passes`).
        self._counted = {id(c): c.repetition_id for c in counts}
        # Symbols a constraint or a computed count names; a free field contains none.
        self._named = {
            match
            for c in self._gate
            for match in re.findall(r"<[^<>\s]+>", c.format_as_spec())
        }
        empty = _EmptyCounts(grammar)
        if empty.slots:
            self._gate.append(empty)
        self._free_cache: dict[int, bool] = {}
        # Symbols whose regular expression Fandango draws without its lookarounds: a leaf
        # of theirs is checked against the expression before an output goes out.
        self._lookarounds = lookarounds(grammar)
        # Symbols whose derivation can take more than one shape, and the shapes put out.
        self._shapely = _shapely(grammar)
        self._shapes: set[int] = set()
        # Repetitions a copy may resize, the parts of earlier outputs copies may take, and
        # each move's tally: what its copies found (`_find`), tries, seconds, and the
        # options and iteration counts no output had taken among what they found.
        self._repetitions = _resizable(grammar)
        self._donors: collections.deque[_Parts] = collections.deque(maxlen=_DONORS)
        self._moves = {
            name: [0.0, 0.0, 0.0, 0.0]
            for name in (
                "redraw",
                "splice",
                "resize",
                "redraw mended",
                "splice mended",
                "resize mended",
                "recount mended",
                "count",
                "values",
            )
        }
        # Seconds a new shape costs now over all outputs, seconds a find costs through a
        # new output of a source, what a new shape is worth beside a new option or
        # iteration count (`_find`), and the time the current turn spent on copies with
        # fresh values.
        self._fresh_cost = math.inf
        self._original_cost = math.inf
        # With `relay`: seconds an option or iteration count no output had taken costs
        # through a new output of a source (`_variants`).
        self._goal_cost = math.inf
        self._worth = 1.0
        self._fill_spent = 0.0
        # Every grammar edge an output can use: once all are used, only shapes are new.
        self._all_edges = _reachable_edges(grammar, start_symbol)
        shrink_caches(constraints)
        _quiet_evaluation_errors()
        self.rejected = 0
        self.yields: dict[int, int] = {}
        # What made the last output: "source N", a move's name, or "repeat".
        self.made_by = ""
        self.genetic_restarts = 0
        self.genetic_errors: dict[str, int] = {}
        # New populations of Fandango's algorithm (`renew`), the seconds of its own it has
        # run and has run since its outputs last brought something, and the seconds its
        # present population took to its first output (None before that).
        self.renewals = 0
        self._genetic_spent = self._genetic_dry = 0.0
        self._genetic_built: float | None = None
        self.held = 0  # outputs of Fandango's algorithm kept back as repeats
        # The kinds of the sources of the present run, in their order.
        self.kinds: list[str] = []
        # The options and iteration counts of the grammar, for the order of the outputs,
        # and the outputs left out because others that brought something new took their
        # places (`_generated`).
        self._goals = Goals(grammar, start_symbol)
        self.surplus = 0
        # Derivations take the options no output has taken yet (`guide.py`).
        self._guide = Guide(self._goals, grammar) if self._portfolio and guide else None
        # Aims: the options and iteration counts the outputs made have taken, per goal
        # not taken its failed tries and the number of outputs from which it is tried
        # again, and the tries made and put out.
        self._reached: set[Goal] = set()
        self._aim_fails: dict[Goal, int] = {}
        self._aim_due: dict[Goal, float] = {}
        self._aim_key: tuple[Any, ...] | None = None
        self._aim_choice: tuple[Goal, _Seed] | None = None
        self._aim_idle = 0.0
        self.aims = [0, 0]
        # Links: the chains of three nested nonterminals an output can hold and those no
        # output made holds yet, the latest output with each edge and the latest part with
        # each edge at its top, per chain its failed tries and the number of outputs from
        # which it is tried again, and the tries made and put out.
        by_parent: dict[str, list[str]] = {}
        for parent, child in self._all_edges:
            by_parent.setdefault(parent, []).append(child)
        self._all_chains = frozenset(
            (first, second, third)
            for first, second in self._all_edges
            for third in by_parent.get(second, ())
        )
        self._chains_left = set(self._all_chains)
        self._chain_count = len(self._all_chains)
        self._edge_tree: dict[tuple[str, str], DerivationTree] = {}
        self._edge_part: dict[tuple[str, str], DerivationTree] = {}
        self._chain_fails: dict[tuple[str, str, str], int] = {}
        self._chain_due: dict[tuple[str, str, str], float] = {}
        self._chain_key: tuple[Any, ...] | None = None
        self._chain_choice: tuple[Any, ...] | None = None
        self._chain_idle = 0.0
        self.links = [0, 0]
        # Compás: how many outputs made hold each option and iteration count, for those
        # held by few the latest output that holds it, per such goal its failed tries and
        # the number of outputs from which it is tried again, and the tries made and put
        # out.
        self._holders: dict[Goal, int] = {}
        self._keepers: dict[Goal, DerivationTree] = {}
        self._thin_fails: dict[Goal, int] = {}
        self._thin_due: dict[Goal, float] = {}
        self.thickened = [0, 0]
        # Why the last aim failed, the outputs made, and the count of them at each of the
        # latest finds of the partition sampler and of Fandango's algorithm.
        self._aim_miss = ""
        self._made_count = 0
        self._natural: collections.deque[int] = collections.deque(maxlen=_GAIN_NEED)
        # Whether the partition sampler or Fandango's algorithm has not put out anything
        # yet (`_made` says so each turn).
        self._warming = False
        # Grafting: the latest outputs and the latest that brought a new grammar edge, for
        # each nonterminal with an unused edge below it the latest output that holds it, the
        # edges used so far, per unused edge its failed grafts and the number of outputs
        # from which it is tried again, and the grafts tried and put out.
        self._seeds: collections.deque[_Seed] = collections.deque(maxlen=_SEEDS)
        self._rare: collections.deque[_Seed] = collections.deque(maxlen=_SEEDS)
        self._open = {parent for parent, _ in self._all_edges}
        self._holder: dict[str, _Seed] = {}
        self._seen_edges: set[tuple[str, str]] = set()
        self._seeded = 0
        self._graft_fails: dict[tuple[str, str], int] = {}
        self._graft_due: dict[tuple[str, str], int] = {}
        # Per new part, the seconds and the number of its failed grafts; per unused edge,
        # the edges its failed draws held and the aims its draws have taken (`_aims`).
        self._graft_took: dict[str, float] = {}
        self._graft_tried: dict[str, int] = {}
        self._taken_out = (
            False  # whether the repair of the last graft dropped its new part
        )
        self._graft_came: dict[tuple[str, str], set[tuple[str, str]]] = {}
        self._graft_aimed: dict[tuple[str, str], dict[frozenset[Any], int]] = {}
        self._aim_grammars: dict[frozenset[Any], Grammar | None] = {}
        # The grammar's choices with the sources of generators as parts, and the edges
        # only sources use that no output has used.
        self._deep, hidden = _deep_graph(grammar, start_symbol)
        self._hidden_open = hidden - self._all_edges
        self._below: dict[str, dict[str, tuple[str | None, int]]] = {}
        self._graft_choice: tuple[tuple[str, str], _Seed] | None = None
        self._graft_key: tuple[Any, ...] | None = None
        self._graft_idle = 0.0
        self.grafts = [0, 0]
        self._waited = 0.0
        self._taking_cost = 0.0  # seconds the caller takes with an output
        # Outputs put out, seconds the sources have run, and when the last new shape came.
        self._put = 0
        self._ran = 0.0
        self._fresh_at = 0.0
        # Classes of the partition with an output, and whether the latest is a class's first.
        self._classes_out: set[int | None] = set()
        self._stands = True
        self._rounding = False  # whether classes still wait for their first turn
        self.reset()

    def reset(self) -> None:
        """Start over: a fresh sampler with no classes visited and no outputs recorded."""
        grammar, constraints, start_symbol, options = self._sampler_args
        self._sampler = PartitionSampler(
            grammar, constraints, start_symbol=start_symbol, **options
        )

    @property
    def sampler(self) -> PartitionSampler:
        """The underlying partition sampler."""
        return self._sampler

    def generate(
        self, max_generations: int | None = None, mode: FuzzingMode | None = None
    ) -> Generator[DerivationTree, None, None]:
        """Yield novel outputs (see class docstring).

        Only outputs that meet every hard constraint, computed repetition counts included,
        are yielded, as Fandango's own algorithm yields only solutions; a class's best
        candidate can miss one when its search fails. `rejected` counts those passed over.

        With `portfolio`, Fandango's genetic algorithm runs as a second source, and grafts
        (`_graft_outputs`) as a third while a grammar edge is unused. Each source gets a
        share of the time in proportion to what its outputs add per second, and never less
        than `_MIN_SHARE`: new grammar edges (parent and child nonterminals) first, and new
        shapes, `_EDGE_WORTH` of which count as one edge, once edges are rare. The partition
        sampler reaches classes the genetic algorithm misses, the genetic algorithm is
        faster where the constraints are local, and a graft reaches a part of the grammar
        from an output next to it. Every output, from any source, gets variants.

        An output whose shape was put out before is a repeat. The first output of each of
        the sampler's classes and every graft go out in any case; a repeat goes out while it
        is worth its time and takes no place a new shape could have (`_repeats_welcome`).

        Python's cyclic collector keeps a slower pace until the generator ends or is closed
        (`collector.py`), and the values whose rule needs no parser get their trees without
        it (`ladder.py`).
        """
        if self._stop_after_seconds is not None:
            self._stop_at = time.monotonic() + self._stop_after_seconds
        with (
            paced(),
            direct(),
            guided(self._guide),
            contextlib.closing(self._generated(max_generations)) as outputs,
        ):
            for tree in outputs:
                yield tree
                if self._time_is_up() or (
                    self._stop_criterion is not None and self._stop_criterion(tree)
                ):
                    return

    def _time_is_up(self) -> bool:
        """Whether `stop_after_seconds` have passed since `generate` began."""
        return self._stop_at is not None and time.monotonic() >= self._stop_at

    def _generated(
        self, max_generations: int | None
    ) -> Generator[DerivationTree, None, None]:
        """The outputs of `generate`, in the order they go out: the order they are made in
        without a number of outputs asked for, and that of `_ordered` with one."""
        if self._plain:
            yield from self._plain_outputs(max_generations)
            return
        made = self._made(max_generations)
        try:
            if self.desired_solutions is None or not self._order:
                yield from (tree for tree in made if tree is not None)
            else:
                yield from self._ordered(made, self.desired_solutions)
        finally:
            made.close()

    def _ordered(
        self,
        made: Iterator[DerivationTree | None],
        wanted: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> Iterator[DerivationTree]:
        """The outputs `made`, those that bring something new first.

        An output that takes an option of an alternative or a number of iterations of a
        repetition that no output before it took (`goals.py`) goes out at once. Any other
        waits for those to go first, `_WAIT_MOST` seconds at most. The first outputs of a
        run are then the ones that differ in what they use of the grammar; in the order
        they are made, a new output is followed by its close copies.

        When the outputs made fill the number asked for, those waiting go out and the rest
        follows as it is made. While outputs that bring something new keep coming
        (`_GAIN_NEED` of the last `_GAIN_WINDOW` made), or a source has not put out its
        first output yet, the run goes on instead: each output that brings something new
        takes the place of an output that brought nothing, and the others made
        meanwhile are left out (`surplus`). It goes on until it has made `_MADE_TIMES`
        times the outputs that filled the number, and `_WAIT_MOST` seconds at most, so the
        outputs a run asked for are the ones that cover the most of what it made.

        How long the run goes on is counted in outputs, not in seconds. With a wait that
        was a share of the run's age, a run whose first output came two seconds sooner
        made half as many outputs to choose from (479 for 1,173 on PHP, asked for 200)
        and covered a sixth fewer alternatives.
        """
        known: set[Goal] = set()
        # Options and iteration counts taken so far, of those the grammar has.
        everything, taken = len(self._goals.all), 0
        waiting: collections.deque[tuple[float, DerivationTree]] = collections.deque()
        # Outputs put out and made, and the count of those made at each of the latest
        # outputs that brought something new.
        given = count = 0
        gains: collections.deque[int] = collections.deque(maxlen=_GAIN_NEED)
        ordering = True
        # The outputs made, and the time, when those made filled the number asked for.
        filled, filled_at = 0, 0.0
        for tree in made:
            if not ordering:
                if tree is not None:
                    yield tree
                continue
            now = clock()
            if tree is not None:
                count += 1
                goals = self._taken_by(tree)
                if not goals <= known:
                    taken += len(goals - known)
                    known |= goals
                    gains.append(count)
                    given += 1
                    yield tree
                elif given + len(waiting) < wanted:
                    waiting.append((now, tree))
                else:
                    self.surplus += 1
            if not filled and given + len(waiting) >= wanted:
                filled, filled_at = count, now
            # A source that has put out nothing yet is about to bring the most: Fandango's
            # algorithm takes 20 to 40 seconds for its first generation on JPEG, and a run
            # that asked for 200 outputs ended before it in every second run, with 84
            # nonterminals where the others had 155.
            coming = self._warming or (
                len(gains) == _GAIN_NEED and count - gains[0] < _GAIN_WINDOW
            )
            if (
                taken >= everything
                or given >= wanted
                or filled
                and not (
                    coming
                    and count < _MADE_TIMES * filled
                    and now - filled_at < _WAIT_MOST
                )
            ):
                # Nothing new can come, nothing is coming, or the run has gone on for
                # its share: no more waiting.
                ordering = False
            while waiting and (not ordering or now - waiting[0][0] >= _WAIT_MOST):
                given += 1
                yield waiting.popleft()[1]
        while waiting:
            yield waiting.popleft()[1]

    def _made(
        self, max_generations: int | None
    ) -> Generator[DerivationTree | None, None, None]:
        """The outputs of `generate` as they are made, and None as each turn begins."""
        draws = (
            None if max_generations is None else max_generations * self._population_size
        )
        self._put, self._ran, self._fresh_at = 0, 0.0, 0.0
        sources = (
            [self._partition_outputs()]
            if self._partition or not self._portfolio
            else []
        )
        kinds = ["partition"] if sources else []
        if self._portfolio:
            if self._genetic:
                sources.append(self._genetic_outputs())
                kinds.append("genetic")
            if self._graft:
                sources.append(self._graft_outputs())
                kinds.append("graft")
        self.kinds = list(kinds)
        # The first output of each of the partition sampler's classes stands for the class,
        # and a graft uses a grammar edge no output has used: both are always put out.
        directed = [kind != "genetic" for kind in kinds]
        spent = [0.0] * len(sources)
        gain = [0.0] * len(sources)
        seen = self._seen_edges = set()
        reached = self._reached = set()
        if self._guide is not None:
            self._guide.reset(reached)
        self._made_count = 0
        self._natural.clear()
        # Sources that have put out an output: a source's first one takes the longest.
        begun = [False] * len(sources)
        self._warming = True
        self._chains_left = set(self._all_chains)
        self._edge_tree.clear()
        self._edge_part.clear()
        holders, keepers = self._holders, self._keepers
        holders.clear()
        keepers.clear()
        shapes = self._shapes = set()
        fresh_seconds = fresh_made = 0.0
        source_seconds = source_found = 0.0
        # Options and iteration counts the sources' own outputs found, and the seconds of
        # the sources since one last did.
        source_goals = sources_dry = 0.0
        taking = taken_by = 0.0
        # Time each source's copies may still take: a source's outputs deposit the time they
        # took, its copies draw on it (Fandango's algorithm puts out a generation at once).
        credit = [0.0] * len(sources)
        self.shape_tally: dict[tuple[int, str], list[int]] = {}
        limits = [nodes.MAX_REPETITIONS] * len(sources)
        recent_gain = [0.0] * len(sources)
        recent_fresh = [0.0] * len(sources)
        complete = False
        # Whether the sampler's last turn put something out, and the seconds its turns
        # without an output took in the first rounds.
        yielding, lost = True, 0.0
        next_growth = time.monotonic() + _GROW_EVERY
        next_weighing = 0.0
        recent_spent = [0.0] * len(sources)
        # Seconds of its own each source has run since its last find (see below).
        barren = [0.0] * len(sources)
        while sources and (draws is None or draws > 0):
            # A turn begins: outputs that have waited their time can go out (`_generated`).
            handed = time.monotonic()
            yield None
            ticked = time.monotonic() - handed
            if self._guide is not None:
                self._guide.turn()
                self._guide.pick()
            # A source that ends takes its seconds out of `spent`: the run's do not go back.
            self._ran = max(self._ran, sum(spent))
            # What a source finds is an option or an iteration count no output had taken
            # (`goals.py`). One counts as `_EDGE_WORTH` new shapes, or as all the shapes
            # found so far where those are fewer. A source that has run `b` seconds without
            # one finds at most about one per `b` seconds now, whatever it found before: its
            # first output brings dozens at once, and that credit would otherwise keep its
            # share for the whole run. Where an output takes seconds (WOFF2), a thousand
            # shapes are more than the run finds: counted at that, a find left the sources
            # that had run as long without one equal shares, whatever shapes each made of
            # its time. Once every grammar edge is used, new shapes share the time, and a
            # find counts as so many of them.
            worth = self._worth = min(_EDGE_WORTH, max(1.0, float(len(shapes))))
            finds = [
                min(g, _BARREN_EDGES * (t + 5.0) / (b + 5.0))
                for g, t, b in zip(recent_gain, recent_spent, barren, strict=True)
            ]
            pairs = list(zip(finds, recent_fresh, strict=True))
            gains = (
                [f + worth * g for g, f in pairs]
                if complete
                else [g + f / worth for g, f in pairs]
            )
            rates = [
                ((g + 0.1) / (t + 5.0)) ** _SHARPNESS
                for g, t in zip(gains, recent_spent, strict=False)
            ]
            # Grafting takes turns only while it has an unused edge to aim at. The time is
            # shared among the sources that take turns: counted in while it waits, grafting
            # (with the best rate, from its last finds) would leave each of the others the
            # least share, the slow one as much as the fast one.
            # Nor does the sampler while every one of its classes has retired.
            self._warming = any(
                not begun[i] and spent[i] < _WARM_SECONDS
                for i in range(len(sources))
                if kinds[i] in ("partition", "genetic")
            )
            ready = [
                i
                for i in range(len(sources))
                if (
                    kinds[i] == "genetic"
                    or kinds[i] == "graft"
                    and (
                        not complete
                        and self._graft_target() is not None
                        or self._aim_target() is not None
                        or self._chain_target() is not None
                        or self._thin_target() is not None
                    )
                    or kinds[i] == "partition"
                    and not self._sampler.spent
                )
            ] or list(range(len(sources)))
            # The classes take their first turns ahead of the other sources and of copies: a
            # run then has an input of every class before a second of any. A class can take
            # long to yield nothing: once such turns took `_ROUND_LOST` seconds, the sources
            # share the time after one, until the sampler yields again.
            rounding = "partition" in kinds and bool(self._first_round())
            self._rounding = self._sampler.rounding = rounding
            if rounding and (yielding or lost < _ROUND_LOST):
                ready = [kinds.index("partition")]
            total = sum(rates[i] for i in ready)
            shares = [max(_MIN_SHARE, r / total) for r in rates]
            pick = min(ready, key=lambda i: recent_spent[i] / shares[i])
            started = time.monotonic()
            # Seconds the caller takes with this turn's outputs (writing them, running a
            # test on them): no source's time, and the same for a repeat as for a new shape.
            self._waited = 0.0
            # Fandango's algorithm raises the global repetition limit as it adapts; each
            # source keeps its own, so the sampler's draws do not grow with it.
            nodes.MAX_REPETITIONS = limits[pick]
            try:
                tree = next(sources[pick])
            except StopIteration:
                del sources[pick], spent[pick], gain[pick], limits[pick], directed[pick]
                del (
                    recent_gain[pick],
                    recent_spent[pick],
                    recent_fresh[pick],
                    credit[pick],
                )
                del barren[pick], kinds[pick], begun[pick]
                continue
            finally:
                if pick < len(limits):
                    limits[pick] = nodes.MAX_REPETITIONS
                nodes.MAX_REPETITIONS = limits[0] if limits else nodes.MAX_REPETITIONS
            own = time.monotonic() - started
            spent[pick] += own
            credit[pick] = min(_CREDIT_MAX, credit[pick] + own)
            if kinds[pick] == "genetic":
                self._genetic_spent += own
                self._genetic_dry += own
            if draws is not None:
                draws -= 1
            if kinds[pick] == "partition":
                yielding = tree is not None
                if rounding and not yielding:
                    lost += own
            if tree is None:
                # A turn without an output still takes its time from the source's share.
                taken = time.monotonic() - started
                decay = math.exp(-taken / _HORIZON)
                recent_gain[:] = [g * decay for g in recent_gain]
                recent_fresh[:] = [f * decay for f in recent_fresh]
                recent_spent[:] = [t * decay for t in recent_spent]
                recent_spent[pick] += taken
                barren[pick] += taken
                fresh_seconds = fresh_seconds * decay + taken
                fresh_made *= decay
                source_seconds = source_seconds * decay + taken
                source_found *= decay
                source_goals *= decay
                sources_dry += taken
                continue
            begun[pick] = True
            known(self._sampler_args[0], tree)
            edges, shape = _profile(tree)
            fresh = shape not in shapes
            shapes.add(shape)
            # An output of Fandango's algorithm that repeats a shape is a repeat like any
            # other: while repeats are not worth their place it is kept back, and only its
            # copies with new shapes go out.
            stands = directed[pick] and (kinds[pick] != "partition" or self._stands)
            brought = self._taken_by(tree)
            if kinds[pick] == "genetic" and (fresh or not brought <= reached):
                self._genetic_dry = 0.0
            if fresh or stands or self._repeats_welcome(made=True):
                outputs = [(edges, fresh, "output", brought, tree)]
                self.made_by = f"source {pick}"
                self._keep_seed(tree, edges)
                handed = time.monotonic()
                self._put += 1
                if fresh:
                    self._fresh_at = self._ran
                yield tree
                self._waited += time.monotonic() - handed
            else:
                outputs = []
                self.held += 1
            # Copies may take as long as their source's outputs did, so they never more than
            # halve the rate of new outputs, and fill the run where checking is cheap.
            budget = time.monotonic() - started - self._waited
            copying = time.monotonic() - self._waited
            self._fill_spent = 0.0
            source_seconds += budget
            source_found += self._find(len(brought - reached), fresh)
            self._original_cost = (
                source_seconds / source_found if source_found > 0 else math.inf
            )
            taken_new = len(brought - reached)
            source_goals += taken_new
            sources_dry = 0.0 if taken_new else sources_dry + budget
            # Sources that have run `b` seconds without one find one per `b` seconds at
            # most now, whatever they found before.
            self._goal_cost = max(
                source_seconds / source_goals if source_goals > 0 else math.inf,
                sources_dry,
            )
            for variant, edges, _shape, fresh in (
                () if rounding else self._variants(tree, copying + credit[pick])
            ):
                if draws is not None:
                    if draws <= 0:
                        return
                    draws -= 1
                outputs.append((edges, fresh, "copy", self._taken_by(variant), variant))
                handed = time.monotonic()
                self._put += 1
                if fresh:
                    self._fresh_at = self._ran
                yield variant
                self._waited += time.monotonic() - handed
            copied = time.monotonic() - self._waited - copying
            spent[pick] += copied
            credit[pick] = max(0.0, credit[pick] - copied)
            self.yields[pick] = self.yields.get(pick, 0) + len(outputs)
            if _TRACE:
                import sys

                print(
                    f"tablao-portfolio yields={self.yields} spent={[round(t) for t in spent]}"
                    f" gain={gain} complete={complete} rejected={self.rejected} restarts={self.genetic_restarts} renewals={self.renewals} errors={self.genetic_errors} held={self.held} grafts={self.grafts} aims={self.aims} links={self.links} thickened={self.thickened} thin={len(self._keepers)} chains_left={len(self._chains_left)}/{self._chain_count} reached={len(self._reached)}/{len(self._goals.all)} steered={(self._guide.steered, self._guide.led, self._guide.turns) if self._guide else None} kinds={kinds} barren={[round(b) for b in barren]} mb={_footprint_mb()} grown={len(self._sampler._grown)}",
                    file=sys.stderr,
                )
            # Directed growth: every `_GROW_EVERY` seconds, classes aimed at unused edges.
            if self._grow and "partition" in kinds and time.monotonic() >= next_growth:
                growing = time.monotonic()
                # The classes it adds are judged by what the grammar derives by itself.
                with (
                    self._guide.paused()
                    if self._guide is not None
                    else contextlib.nullcontext()
                ):
                    self._sampler.grow_toward(seen)
                # Building classes is the sampler's work: it counts toward its share.
                at = kinds.index("partition")
                spent[at] += time.monotonic() - growing
                recent_spent[at] += time.monotonic() - growing
                if _TRACE:
                    import sys

                    print(
                        f"tablao-grow {time.monotonic() - growing:.1f}s",
                        file=sys.stderr,
                    )
                next_growth = time.monotonic() + _GROW_EVERY
            # What a turn found: the options and iteration counts no output had taken. A
            # new grammar edge is one of them or comes with one (a child that an output is
            # the first to hold stands in an option or an iteration no output had taken).
            found = 0
            for edges, fresh, kind, goals, made in outputs:
                self._made_count += 1
                if self._chains_left:
                    self._note_nesting(made)
                for goal in goals:
                    number = holders[goal] = holders.get(goal, 0) + 1
                    if number <= _THIN:
                        keepers[goal] = made
                    elif number == _THIN + 1:
                        keepers.pop(goal, None)
                new = len(goals - reached)
                if new:
                    found += new
                    reached |= goals
                    if kinds[pick] in ("partition", "genetic"):
                        self._natural.append(self._made_count)
                seen |= edges
                tally = self.shape_tally.setdefault((pick, kind), [0, 0])
                tally[0] += 1
                tally[1] += fresh
            if _TRACE:
                import sys

                print(
                    f"tablao-shapes {self.shape_tally} distinct={len(shapes)} moves={self._moves}"
                    f" fresh_cost={self._fresh_cost:.4f} original_cost={self._original_cost:.4f} goal_cost={self._goal_cost:.4f}"
                    f" value_cost={self._move_cost('values'):.4f} taking_cost={self._taking_cost:.4f}"
                    f" recounted={sorted(self._recounted.items(), key=lambda kv: -kv[1][1])[:6]}",
                    file=sys.stderr,
                )

            gain[pick] += found
            # Recent progress counts most: both tallies decay with the time that passed.
            taken = time.monotonic() - started - self._waited
            decay = math.exp(-taken / _HORIZON)
            recent_gain[:] = [g * decay for g in recent_gain]
            recent_spent[:] = [t * decay for t in recent_spent]
            recent_fresh[:] = [f * decay for f in recent_fresh]
            taking = taking * decay + self._waited + ticked
            taken_by = taken_by * decay + len(outputs)
            self._taking_cost = taking / taken_by if taken_by > 0 else 0.0
            recent_gain[pick] += found
            recent_fresh[pick] += sum(output[1] for output in outputs)
            recent_spent[pick] += taken
            barren[pick] = 0.0 if found else barren[pick] + taken
            if found and not complete:
                complete = self._all_edges <= seen
            source_seconds *= decay
            source_found *= decay
            source_goals *= decay
            fresh_seconds = fresh_seconds * decay + taken - self._fill_spent
            fresh_made = fresh_made * decay + sum(output[1] for output in outputs)
            self._fresh_cost = (
                fresh_seconds / fresh_made if fresh_made > 0 else math.inf
            )
            # Fandango's algorithm can grow without bound on a large specification (computed
            # counts it draws at random); past the memory budget the sampler goes on alone.
            # Asking the system for the footprint at every round took 1% of a ZLIB run.
            if "genetic" not in kinds or time.monotonic() < next_weighing:
                continue
            next_weighing = time.monotonic() + _WEIGH_EVERY
            if _footprint_mb() > _MEMORY_MB:
                from fandango.logger import LOGGER

                LOGGER.warning("Tablao: memory budget reached, genetic source stopped")
                at = kinds.index("genetic")
                cast(Any, sources[at]).close()
                del sources[at], spent[at], gain[at], limits[at], directed[at]
                del recent_gain[at], recent_spent[at], recent_fresh[at], credit[at]
                del barren[at], kinds[at], begun[at]
                import gc

                gc.collect()

    def _first_round(self) -> list[_Class]:
        """The classes inferred that wait for a turn of the first rounds
        (`PartitionSampler.waits`), which come before copies and the other sources; none
        without `round`, or where classes are drawn by weight and take no turns.

        Copies and grafts find options and iteration counts, not classes. From the first
        output on, a class's output was followed by up to nine copies of itself: with the
        same seed and 60 seconds the first 10 outputs came from 4 classes on TGA and 7 on
        WAVE, and from 10 on both once neither was made.
        """
        if not self._rounds or self._sampler._weights is not None:
            return []
        # The rounds after the first have `_ROUNDS_SECONDS`: where an output takes seconds,
        # copies cannot wait for them.
        self._sampler.rounds = self._rounds if self._ran < _ROUNDS_SECONDS else 0
        return [
            class_ for class_ in self._sampler._classes if self._sampler.waits(class_)
        ]

    def _plain_outputs(self, max_generations: int | None) -> Iterator[DerivationTree]:
        """The outputs of the partition sampler alone, in the order it makes them (`plain`):
        no other source, no copies, no classes added during the run and no output kept back as
        a repeat. A class whose first turns gave nothing has further ones, up to
        `_ROUND_MISSES`, before any class has a second output."""
        draws = (
            None if max_generations is None else max_generations * self._population_size
        )
        sampler = self._sampler
        sampler.rounds = 0  # one output of each class
        sampler.rounding = sampler._weights is None
        outputs = self._partition_outputs()
        while (draws is None or draws > 0) and not self._time_is_up():
            sampler.rounding = sampler.rounding and any(
                map(sampler.waits, sampler._classes)
            )
            tree = next(outputs)
            if draws is not None:
                draws -= 1
            if tree is not None:
                known(self._sampler_args[0], tree)
                yield tree

    def _partition_outputs(self) -> Iterator[DerivationTree | None]:
        """The partition sampler's outputs that meet every hard constraint (None otherwise)."""
        from fandango.evolution.algorithm.tablao.resolvers import local

        cap = _STEP_CAP
        while True:
            started = time.monotonic()
            if self._portfolio:
                least = _ROUND_LEAST if self._rounding else _STEP_LEAST
                local.DEADLINE[0] = started + min(
                    cap, max(least, _STEP_SHARE * self._ran)
                )
            try:
                tree = self._sampler.step()
            except (FandangoGeneratorError, RecursionError):
                # A generator's output that its own rule does not parse (WOFF2's brotli
                # streams), or a derivation nested deeper than the interpreter's stack
                # (Fandango derives recursively): this draw is lost, not the run.
                self.rejected += 1
                yield None
                continue
            finally:
                local.DEADLINE[0] = None
            if self._sampler.inference.count_groups:
                _ungroup(tree, self._sampler_args[0])
            if not (
                all(_meets(c, tree) for c in self._hard) and self._leaves_match(tree)
            ):
                self.rejected += 1
                yield None
                continue
            # Keep room for the slowest successful steps seen so far.
            taken = time.monotonic() - started
            cap = min(_STEP_CAP_MAX, max(cap, 3 * taken))
            # The first output of a class stands for it; a later one is one more member.
            self._stands = self._sampler.last_class not in self._classes_out
            self._classes_out.add(self._sampler.last_class)
            yield tree

    def _genetic_outputs(self) -> Iterator[DerivationTree | None]:
        """Fandango's genetic algorithm's novel solutions, gated like the sampler's.

        With `renew`, a new population takes the place of the present one once the
        outputs of this source have brought no new shape and no option or iteration count
        that no output had taken (`goals.py`) for as many seconds of its own as the present
        population took to its first output, and `_RENEW_LEAST` at least
        (`_renew_due`). A new population then costs about as much again as was lost.
        """
        import gc

        from fandango.evolution.algorithm.simple import SimpleGeneticAlgorithm

        grammar, constraints = self._sampler_args[:2]
        # Its own copy of the constraints, so its population does not evict the sampler's
        # entries from the constraints' fitness caches.
        try:
            constraints = copy.deepcopy(constraints)
        except Exception:
            pass  # some hold what cannot be copied: share them
        shrink_caches(constraints)

        def population(seeds: list[DerivationTree] | None) -> tuple[Any, float]:
            genetic = SimpleGeneticAlgorithm(
                grammar,
                constraints,
                initial_population=cast(Any, seeds or None),
                **self._ga_args,
            )
            # Over nine specifications and three seeds, Tablao with Fandango 1.3.2's rule
            # (grow the repetitions and nodes only when no new solution came) covered about
            # 2 points less at 80 s than with the earlier rule, and the same at 300 s.
            genetic.grow_only_when_stuck = False
            # Its fitness cache keeps 10,000 entries with their failing subtrees, which keep
            # whole candidates alive (several GB on PDF); a few populations' worth suffices,
            # and no more nodes than a million (`caches.py`).
            genetic.evaluator._fitness_cache = FitnessCache(
                entries=4 * self._ga_args["population_size"], nodes=_EVALUATOR_NODES
            )
            # The constraints it made for itself (the repetition bounds) as well.
            shrink_caches(vars(genetic.evaluator))
            self._genetic_built, self._genetic_dry = None, 0.0
            return genetic, self._genetic_spent

        try:
            self._genetic_spent = 0.0
            genetic, born = population(None)
            emitted = self._sampler._emitted
            barren = 0
            while True:
                try:
                    run = genetic.generate()
                    for tree in run:
                        barren = 0
                        key = str(tree)
                        # Fandango's algorithm can copy a part without renumbering its
                        # repetition instances; a computed count then checks both parts as
                        # one and passes on an output its grammar does not parse. Checked
                        # with instances kept apart.
                        tree = _separate_instances(tree)
                        if key in emitted or not self._passes(tree):
                            yield None
                        else:
                            if self._genetic_built is None:
                                self._genetic_built = self._genetic_spent - born
                            emitted.add(key)
                            yield _unlocked(tree, grammar)
                        if self._renew_due():
                            break
                    else:
                        return
                    # Its outputs have brought nothing for as long as this population took
                    # to its first output: a new one costs about that much again.
                    run.close()
                    seeds = self._renewal_seeds() if self._renew == "seeded" else None
                    del run
                    genetic = None
                    gc.collect()
                    try:
                        genetic, born = population(seeds)
                    except Exception:
                        if not seeds:
                            raise
                        genetic, born = population(None)
                    self.renewals += 1
                    yield None
                except Exception as error:
                    # A generator's output that its own rule does not parse (WOFF2's brotli
                    # streams) ends a run of Fandango's algorithm, and so does any other
                    # error inside it. Here it goes on from the population it has, unless
                    # that keeps failing. `genetic_errors` counts the errors by where
                    # they were raised.
                    place = error.__traceback__
                    while place is not None and place.tb_next is not None:
                        place = place.tb_next
                    where = (
                        ""
                        if place is None
                        else (
                            f" at {os.path.basename(place.tb_frame.f_code.co_filename)}"
                            f":{place.tb_lineno}"
                        )
                    )
                    key = type(error).__name__ + where
                    self.genetic_errors[key] = self.genetic_errors.get(key, 0) + 1
                    barren += 1
                    if barren > _GENETIC_RESTARTS:
                        raise
                    self.genetic_restarts += 1
                    genetic.evaluation = []
                    yield None
        except Exception as error:  # the sampler goes on alone
            from fandango.logger import LOGGER

            LOGGER.warning(
                f"Tablao: genetic source stopped: {error!r} (errors: {self.genetic_errors})"
            )

    def _renew_due(self) -> bool:
        """Whether Fandango's algorithm is due for a new population (`_genetic_outputs`)."""
        return (
            bool(self._renew)
            and self._genetic_built is not None
            and (self._genetic_dry >= max(_RENEW_LEAST, self._genetic_built))
        )

    def _renewal_seeds(self) -> list[DerivationTree]:
        """Copies of outputs of the run for half of a new population: those that hold an
        option or iteration count that `_THIN` outputs at most hold, then the latest that
        brought a new grammar edge, then the latest outputs."""
        room = max(1, self._population_size // 2)
        picked: dict[int, DerivationTree] = {}
        for tree in [
            *self._keepers.values(),
            *(seed.tree for seed in reversed(self._rare)),
            *(seed.tree for seed in reversed(self._seeds)),
        ]:
            if len(picked) >= room:
                break
            picked.setdefault(id(tree), tree)
        return [tree.deepcopy(copy_parent=False) for tree in picked.values()]

    def _passes(self, tree: DerivationTree) -> bool:
        """Whether `tree` meets every constraint of the gate.

        A computed count whose repetition has no element in the tree holds as far as
        Fandango's check goes (a repetition without elements is `_EmptyCounts`' part), and
        that check walks the whole tree to find none: such counts are passed over, after
        one walk for all of them.
        """
        return self._gate_holds(tree)

    def _gate_holds(self, tree: DerivationTree) -> bool:
        present = repetitions_present(tree)
        for constraint in self._gate:
            counted = self._counted.get(id(constraint))
            if counted is not None and counted not in present:
                continue
            if not _meets(constraint, tree):
                return False
        return self._leaves_match(tree)

    def _taken_by(self, tree: DerivationTree) -> set[Goal]:
        """What an output brings: the options and iteration counts it takes (`goals.py`)."""
        return self._goals.of(tree)

    def _leaves_match(self, tree: DerivationTree) -> bool:
        """Whether every leaf drawn from a regular expression with a lookaround matches it.

        No constraint says so, and Fandango's check passes a tree whose leaf misses its
        own terminal: the output then has no derivation (`ladder.lookarounds`; one PHP
        output in about 10,000 holds a reserved word for an identifier). Free where no
        rule has a lookaround.
        """
        if not self._lookarounds:
            return True
        pending = [tree]
        while pending:
            node = pending.pop()
            symbol = node.symbol
            if not isinstance(symbol, NonTerminal):
                continue
            check = self._lookarounds.get(symbol)
            children = node.children
            if (
                check is not None
                and len(children) == 1
                and children[0].symbol.is_terminal
            ):
                value = children[0].symbol._value
                word = value.to_bytes() if check[0] is bytes else value.to_string()
                if not check[1](word):
                    return False
            pending.extend(children)
        return True

    def _graft_outputs(self) -> Iterator[DerivationTree | None]:
        """Outputs that use a grammar edge no output has used, made by grafting.

        For an unused edge from A to B, a part A of a valid output is derived anew through
        an alternative that holds B, and the tree is mended (`Producer.mend`): its computed
        counts, lengths and checksums are settled and the constraints the new part misses
        are repaired, while the rest of the output, which already holds, stays. A class the
        partition names is reached from a member of a neighbouring class, where building an
        input of it from nothing takes a search over every field (JPEG, whose constraints
        are all written as opaque helper calls: no such search ends).
        """
        mender = self._sampler.mender
        emitted = self._sampler._emitted
        while mender is not None:
            target = self._graft_target()
            # Grafts, aims and links take turns while each has something due: the one
            # with the fewest tries so far goes.
            ways = [(self.grafts[0], 0)] if target is not None else []
            if self._aim_target() is not None:
                ways.append((self.aims[0], 1))
            if self._chain_target() is not None:
                ways.append((self.links[0], 2))
            # What they leave of the source's time goes to the goals few outputs hold.
            way = min(ways)[1] if ways else 3
            if way:
                yield (
                    self._aim(mender)
                    if way == 1
                    else self._link()
                    if way == 2
                    else self._thicken()
                )
                continue
            assert target is not None  # way 0 is a graft's
            edge, seed = target
            self.grafts[0] += 1
            began = time.monotonic()
            self._taken_out = False
            try:
                tree = self._grafted(seed.tree, edge, mender)
            except Exception:
                tree = None
            if tree is None:
                fails = self._graft_fails[edge] = self._graft_fails.get(edge, 0) + 1
                part = edge[1]
                took = self._graft_took[part] = (
                    self._graft_took.get(part, 0.0) + time.monotonic() - began
                )
                # A repair that made the tree valid by taking the new part out again says
                # more against the part than a constraint missed: it counts for several.
                tried = self._graft_tried[part] = self._graft_tried.get(part, 0) + (
                    _GRAFT_OUT_TRIES if self._taken_out else 1
                )
                wait = _GRAFT_WAIT**fails
                if took < _GRAFT_SECONDS and tried < _GRAFT_TRIES:
                    wait = min(wait, _GRAFT_WAIT)
                self._graft_due[edge] = self._seeded + wait
                yield None
                continue
            self.grafts[1] += 1
            emitted.add(str(tree))
            yield tree

    def _keep_seed(self, tree: DerivationTree, edges: set[tuple[str, str]]) -> None:
        """Keep an output for grafts to start from.

        A graft starts from one of the latest outputs, from one of the latest that brought
        a new edge, or from the latest that holds the parent of the edge it aims at. The
        last is what keeps a rare part of the grammar within reach: the one palette image
        of a PNG run that held a chunk list had left the latest outputs before the grafts
        of that list's chunks had their turns, and two chunks that graft into such an image
        58 times in 60 stayed unused for the 9,800 outputs that followed.
        """
        seed = _Seed(tree, edges)
        self._seeds.append(seed)
        self._seeded += 1
        if not edges <= self._seen_edges:
            self._rare.append(seed)
        for name in seed.names & self._open:
            self._holder[name] = seed
        if self._hidden_open:
            self._hidden_open -= _source_edges(tree)

    def _graft_target(self) -> tuple[tuple[str, str], _Seed] | None:
        """An unused grammar edge that is due for a graft, and an output holding its parent.

        A failed graft is tried again `_GRAFT_WAIT` outputs later while the failed grafts
        of its new part have taken less than `_GRAFT_SECONDS` in fewer than `_GRAFT_TRIES`
        tries: a part that holds in one graft of thirty (an ICC colour table between its
        curves, which an opaque check of the whole profile admits or not) is reached within
        that, where the handful of tries it got before reached it in one run of four. Past
        that, an edge whose graft failed n times waits for `_GRAFT_WAIT ** n` more outputs,
        so an edge that no input can use (the constraints rule it out) costs a few seconds
        and then next to nothing.
        """
        key = (self.grafts[0], len(self._seen_edges))
        if self._graft_key == key and (
            self._graft_choice is not None or time.monotonic() < self._graft_idle
        ):
            return self._graft_choice
        choice = None
        unused = self._all_edges - self._seen_edges
        # Only the parents of unused edges and the rules of goals not taken need an output
        # kept for them.
        self._open = {parent for parent, _ in unused} | {
            goal[1]
            for goal in self._goals.all - self._reached
            if self._aim_due.get(goal, 0) != math.inf
        }
        for name in [name for name in self._holder if name not in self._open]:
            del self._holder[name]
        seeds = [*self._rare, *self._seeds]
        if seeds or self._holder:
            names = set(self._holder).union(*(seed.names for seed in seeds))
            due = [
                edge
                for edge in unused
                if edge[0] in names and self._graft_due.get(edge, 0) <= self._seeded
            ]
            if due:
                least = min(self._graft_fails.get(edge, 0) for edge in due)
                edge = random.choice(
                    sorted(e for e in due if self._graft_fails.get(e, 0) == least)
                )
                holders = [seed for seed in seeds if edge[0] in seed.names]
                kept = self._holder.get(edge[0])
                if kept is not None and all(kept is not seed for seed in holders):
                    holders.append(kept)
                choice = (edge, random.choice(holders))
        self._graft_key, self._graft_choice = key, choice
        self._graft_idle = time.monotonic() + _GRAFT_POLL
        return choice

    def _grafted(
        self, tree: DerivationTree, edge: tuple[str, str], mender: Producer
    ) -> DerivationTree | None:
        """A valid copy of `tree` in which one node of the edge's parent holds its child,
        or None."""
        from fandango.evolution.algorithm.tablao.resolvers import local

        grammar = self._sampler_args[0]
        parent, child = edge
        symbol = NonTerminal(parent)
        found = []
        pending = list(tree.children)
        while pending:
            node = pending.pop()
            # A generator's output is derived from its sources, not part by part.
            if not node.symbol.is_non_terminal or node.read_only or node.sources:
                continue
            if node.symbol == symbol:
                found.append(node)
            pending.extend(node.children)
        if not found:
            return None
        node = random.choice(found)
        rule = grammar.rules[symbol]
        alternatives = getattr(rule, "alternatives", None)
        holding = (
            [a for a in alternatives if child in _direct_nonterminals(a)]
            if (alternatives and len(alternatives) > 1)
            else [rule]
        )
        # A try in four of an edge takes the smallest of the draws, not the first that
        # keeps the node's parts: a rule that bounds the new part by what the output holds
        # is an opaque call as often as not, and no repair sees it. A PNG transparency
        # chunk may have no more entries than the palette, and a drawn one seldom has (16
        # grafts in 60 held); the smallest of the draws has none or one. While there is a
        # further unused edge below the new part, a try in four aims its draws at one. And a
        # try in four draws its fields low (`_low_values`).
        smallest, aimed, low = self._graft_way(edge)
        with _low_values(low):
            occurrence, least = None, (0, 0)
            for _ in range(_GRAFT_DRAWS):
                # Where the child stands in an optional part, draws until it is there.
                taken = random.choice(holding)
                drawn = DerivationTree(symbol)
                taken.fuzz(drawn, aimed or grammar, fuzz_budget(minimal_size(taken)))
                if not any(
                    isinstance(c.symbol, NonTerminal) and c.symbol.name() == child
                    for c in drawn.children
                ):
                    continue
                anew = self._keep_parts(node, drawn, child)
                size = (anew, drawn.size() if smallest else 0)
                if occurrence is None or size < least:
                    occurrence, least = drawn, size
                if not anew and not smallest:
                    break
            if occurrence is None:
                return None
            if aimed is None:
                # What a draw takes by itself needs no aim.
                self._graft_came.setdefault(edge, set()).update(
                    _profile(occurrence)[0] | _source_edges(occurrence)
                )
            steps = []
            at = node
            while at is not tree and at.parent is not None:
                steps.append(
                    next(i for i, c in enumerate(at.parent.children) if c is at)
                )
                at = at.parent
            variant = tree.replace_multiple(grammar, [(node, occurrence)])
            placed = variant
            for step in reversed(steps):
                placed = placed.children[step]
            _keep_sources(placed, occurrence)
            variant = _separate_instances(variant)
            local.DEADLINE[0] = time.monotonic() + _GRAFT_CAP
            try:
                # What the repair adds (the elements of a count) is drawn the same way.
                variant = _separate_instances(mender.mend(variant))
            finally:
                local.DEADLINE[0] = None
        if str(variant) in self._sampler._emitted or not self._passes(variant):
            return None
        # The repair may have taken the new part out again.
        if edge in _profile(variant)[0]:
            return variant
        self._taken_out = True
        return None

    def _graft_way(self, edge: tuple[str, str]) -> tuple[bool, Grammar | None, bool]:
        """How the next graft of `edge` draws its new part: whether it takes the smallest
        of its draws, the grammar that aims them, if any, and whether their fields are
        drawn low (`_low_values`). The tries take turns: as drawn, aimed while there is an
        aim (`_aims`) and the smallest otherwise, as drawn or the smallest, low."""
        fails = self._graft_fails.get(edge, 0)
        aims = self._aims(edge) if fails else []
        turn = fails % 4
        if aims and turn == 1:
            key, aimed = aims[0]
            taken = self._graft_aimed.setdefault(edge, {})
            taken[key] = taken.get(key, 0) + 1
            return False, aimed, False
        return turn == (2 if aims else 1), None, turn == 3

    def _aims(self, edge: tuple[str, str]) -> list[tuple[frozenset[Any], Grammar]]:
        """Grammars that draw the new part of `edge` with a further unused edge in it.

        A part may hold only together with another one below it that a draw seldom
        takes. A WOFF2 collection file holds only if the table block inside its compressed
        data, the source of a generator, is a collection's, which one draw in 128 is: no
        graft of the collection file held, and a sixth of the grammar stayed unused. For
        each unused edge below the new part that the failed draws did not hold, sources
        of generators included, the aim is the choices on the way from the new part to
        that edge; its grammar takes each of them. The aim a draw is least likely to take
        by itself comes first, and each is taken `_AIM_TRIES` times at most.
        """
        parent, child = edge
        ways = self._below.get(child)
        if ways is None:
            # Shortest ways from the child: name -> (the name before it, the choice there).
            ways = self._below[child] = {child: (None, -1)}
            frontier = [child]
            while frontier:
                following = []
                for name in frontier:
                    for index, targets in self._deep.get(name, ()):
                        for target in sorted(targets):
                            if target not in ways:
                                ways[target] = (name, index)
                                following.append(target)
                frontier = following
        unused = (self._all_edges - self._seen_edges) | self._hidden_open
        unused -= self._graft_came.get(edge, set())
        taken = self._graft_aimed.setdefault(edge, {})
        odds: dict[frozenset[Any], float] = {}
        for a, b in unused:
            if a not in ways or (a, b) == edge:
                continue
            choices: dict[str, int] = {}
            for index, targets in self._deep.get(a, ()):
                if index >= 0 and b in targets:
                    choices[a] = index
                    break
            before, via = ways[a]
            while before is not None:
                if via >= 0:
                    choices.setdefault(before, via)
                before, via = ways[before]
            key = frozenset(choices.items())
            if key and taken.get(key, 0) < _AIM_TRIES:
                odds[key] = math.prod(
                    1 / sum(index >= 0 for index, _ in self._deep[name])
                    for name in choices
                )
        aims = []
        for key in sorted(odds, key=lambda key: (odds[key], sorted(key))):
            aimed = self._aimed(key)
            if aimed is not None:
                aims.append((key, aimed))
                break
            taken[key] = _AIM_TRIES
        return aims

    def _aimed(self, key: frozenset[Any]) -> Grammar | None:
        """The grammar that takes each choice of `key` (name, alternative), or None if a
        fixed symbol has no derivation that ends in it."""
        if key not in self._aim_grammars:
            from fandango.evolution.algorithm.tablao.inference import _copy, ending
            from fandango.language.grammar.nodes.alternative import Alternative

            grammar = self._sampler_args[0]
            aimed = None
            try:
                rules = copied_rules(grammar.rules)
                for name, index in key:
                    rule = rules[NonTerminal(name)]
                    assert isinstance(rule, Alternative)
                    rules[NonTerminal(name)] = rule.alternatives[index]
                aimed = _copy(grammar, rules)
                ends = ending(aimed)
                if any(NonTerminal(name) not in ends for name, _ in key):
                    aimed = None
            except Exception:
                aimed = None
            if len(self._aim_grammars) >= _AIM_GRAMMARS:
                self._aim_grammars.clear()
            self._aim_grammars[key] = aimed
        return self._aim_grammars[key]

    def _aim(self, mender: Producer) -> DerivationTree | None:
        """An output that takes an option or an iteration count no output has taken, or None.

        A graft reaches a part of the grammar no output holds. An aim reaches a use of a
        rule that outputs hold: the option of an alternative that is a literal or the same
        nonterminals in another order, a list with no element, with one, with several. One
        node of the rule in a valid output is derived anew so that it takes the goal
        (`_drawn_through`), keeps the parts it had, and the tree is mended as after a graft.
        """
        target = self._aim_target()
        if target is None:
            return None
        goal, seed = target
        self.aims[0] += 1
        try:
            tree = self._aimed_at(seed.tree, goal, mender)
        except Exception:
            tree = None
        if tree is None:
            # A goal that never reads as itself is not one a later output will hold: it
            # gets no further try. Any other waits three times longer after each failure
            # and is given up after `_AIM_FAILS`, where an aim that the repair undid
            # counts for two: the tries of a goal the constraints rule out are spread over
            # outputs that differ, and then cost nothing.
            fails = self._aim_fails[goal] = self._aim_fails.get(goal, 0) + (
                _AIM_FAILS
                if self._aim_miss == "unread"
                else 2
                if self._aim_miss == "undone"
                else 1
            )
            self._aim_due[goal] = (
                math.inf
                if fails >= _AIM_FAILS
                else (self._seeded + _AIM_WAIT * _GRAFT_WAIT ** (fails - 1))
            )
            return None
        self.aims[1] += 1
        self._sampler._emitted.add(str(tree))
        return tree

    def _stalled(self) -> bool:
        """Whether the partition sampler and Fandango's algorithm have stopped finding new
        options and iteration counts by themselves: fewer than `_GAIN_NEED` finds in the
        last `_GAIN_WINDOW` outputs."""
        return self._made_count >= _GAIN_WINDOW and not (
            len(self._natural) == _GAIN_NEED
            and self._made_count - self._natural[0] < _GAIN_WINDOW
        )

    def _thin_target(self) -> tuple[Goal, DerivationTree] | None:
        """An option or an iteration count that at most `_THIN` outputs hold and that is
        due for a try, with the latest output that holds it; the least held first."""
        if not self._keepers or not self._stalled():
            return None
        holders, wait, seeded = self._holders, self._thin_due, self._seeded
        least, choice = _THIN + 1, None
        for goal, tree in self._keepers.items():
            if holders[goal] < least and wait.get(goal, 0) <= seeded:
                least, choice = holders[goal], (goal, tree)
        return choice

    def _thicken(self) -> DerivationTree | None:
        """A variant of an output that holds what few outputs hold, or None.

        An option or an iteration count that one output holds is tested once. Once the
        sources find nothing new by themselves (`_stalled`), the output that holds such a
        goal gets a further variant with a new shape that keeps it, and that variant its
        copies as any output: the beat falls on what is rare. A goal whose output yields
        no such variant waits and is given up as an aim is.
        """
        target = self._thin_target()
        if target is None:
            return None
        goal, tree = target
        self.thickened[0] += 1
        deadline = time.monotonic() - self._waited + _GRAFT_CAP
        try:
            for variant, _edges, shape, fresh in self._variants(tree, deadline):
                if not fresh:
                    break
                if goal in self._taken_by(variant):
                    # It goes out as an output of its own: its shape is new then.
                    self._shapes.discard(shape)
                    self.thickened[1] += 1
                    return variant
        except Exception:
            pass  # a variant that cannot be built counts as a failed try
        fails = self._thin_fails[goal] = self._thin_fails.get(goal, 0) + 1
        self._thin_due[goal] = (
            math.inf
            if fails >= _AIM_FAILS
            else (self._seeded + _AIM_WAIT * _GRAFT_WAIT ** (fails - 1))
        )
        return None

    def _note_nesting(self, tree: DerivationTree) -> None:
        """Take the chains `tree` holds off those left, and keep `tree` and its parts for
        the links of the chains that start or end with an edge it has."""
        left, trees, parts = self._chains_left, self._edge_tree, self._edge_part
        pending: list[tuple[DerivationTree, DerivationTree | None, str, str]] = [
            (tree, None, "", "")
        ]
        while pending:
            node, above, parent, higher = pending.pop()
            symbol = node.symbol
            if not isinstance(symbol, NonTerminal):
                continue
            name = symbol.name()
            if above is not None:
                edge = (parent, name)
                trees[edge] = tree
                # A generator's output is derived from its sources, not part by part.
                if not above.read_only and not above.sources:
                    parts[edge] = above
                if higher:
                    left.discard((higher, parent, name))
            pending.extend((child, node, name, parent) for child in node.children)

    def _link(self) -> DerivationTree | None:
        """An output that holds a chain of three nested nonterminals no output has held,
        or None.

        Outputs hold a part B under A, and other outputs hold C under B, and none holds C
        under B under A: a rule is used, but not there. The B of an output that has it
        under A is replaced by a B that has C from another output, and the tree is mended
        and checked. Links wait for the other sources as aims do (`_stalled`), and a chain
        whose link failed waits and is given up as a goal is (`_aim`).
        """
        target = self._chain_target()
        if target is None:
            return None
        chain, tree, donor = target
        self.links[0] += 1
        try:
            linked = self._linked(tree, chain, donor)
        except Exception:
            linked = None
        if linked is None:
            fails = self._chain_fails[chain] = self._chain_fails.get(chain, 0) + 1
            self._chain_due[chain] = (
                math.inf
                if fails >= _AIM_FAILS
                else (self._seeded + _AIM_WAIT * _GRAFT_WAIT ** (fails - 1))
            )
            return None
        self.links[1] += 1
        self._sampler._emitted.add(str(linked))
        return linked

    def _chain_target(self) -> tuple[Any, ...] | None:
        """A chain no output holds that is due for a try, an output that holds its first
        two nonterminals nested, and a part that holds its last two."""
        if not self._chains_left or not self._stalled():
            return None
        key = (self.links[0], len(self._chains_left), self._seeded)
        if self._chain_key == key and (
            self._chain_choice is not None or time.monotonic() < self._chain_idle
        ):
            return self._chain_choice
        choice = None
        trees, parts, wait = self._edge_tree, self._edge_part, self._chain_due
        due = [
            chain
            for chain in self._chains_left
            if chain[:2] in trees
            and chain[1:] in parts
            and wait.get(chain, 0) <= self._seeded
        ]
        if due:
            least = min(self._chain_fails.get(chain, 0) for chain in due)
            chain = random.choice(
                sorted(c for c in due if self._chain_fails.get(c, 0) == least)
            )
            choice = (chain, trees[chain[:2]], parts[chain[1:]])
        self._chain_key, self._chain_choice = key, choice
        self._chain_idle = time.monotonic() + _GRAFT_POLL
        return choice

    def _linked(
        self, tree: DerivationTree, chain: tuple[str, str, str], donor: DerivationTree
    ) -> DerivationTree | None:
        """A valid copy of `tree` in which a part named `chain[1]` under one named
        `chain[0]` is a copy of `donor`, which has a part named `chain[2]`; or None."""
        first, second = NonTerminal(chain[0]), NonTerminal(chain[1])
        found: list[DerivationTree] = []
        pending = [tree]
        while pending:
            node = pending.pop()
            if not node.symbol.is_non_terminal or node.read_only or node.sources:
                continue
            if node.symbol == first:
                found.extend(
                    child
                    for child in node.children
                    if child.symbol == second
                    and not child.read_only
                    and not child.sources
                )
            pending.extend(node.children)
        if not found:
            return None
        old = random.choice(found)
        new = _fresh_copies([donor])[0]
        # The new part stands where the old one stood, in the same repetition.
        new.origin_repetitions = list(old.origin_repetitions)
        variant = self._mended(
            tree.replace_multiple(self._sampler_args[0], [(old, new)])
        )
        if variant is None or str(variant) in self._sampler._emitted:
            return None
        # The repair may have changed the part again.
        if chain in self._chains_left and chain not in _nesting(variant):
            return None
        return variant if self._passes(variant) else None

    def _aim_target(self) -> tuple[Goal, _Seed] | None:
        """An option or an iteration count that no output has taken and that is due for a
        try, and an output that holds its rule.

        Aims wait until the partition sampler and Fandango's algorithm have stopped
        finding such goals by themselves (fewer than `_GAIN_NEED` finds in the last
        `_GAIN_WINDOW` outputs). Early in a run every output takes something new, and an
        aim only takes their time; its turn is for what they leave.

        A goal whose aim failed waits (`_aim`), and is given up after a few tries: what
        the constraints rule out, or the specification's own generators (a length drawn
        between 250 and 500 never gives two blocks of 256 bytes), costs those tries and
        then nothing.
        """
        if not self._stalled():
            return None
        key = (self.aims[0], len(self._reached), self._seeded)
        if self._aim_key == key and (
            self._aim_choice is not None or time.monotonic() < self._aim_idle
        ):
            return self._aim_choice
        choice = None
        seeds = [*self._rare, *self._seeds]
        if seeds or self._holder:
            names = set(self._holder).union(*(seed.names for seed in seeds))
            due = [
                goal
                for goal in self._goals.all - self._reached
                if goal[1] in names and self._aim_due.get(goal, 0) <= self._seeded
            ]
            if due:
                least = min(self._aim_fails.get(goal, 0) for goal in due)
                goal = random.choice(
                    sorted(g for g in due if self._aim_fails.get(g, 0) == least)
                )
                holders = [seed for seed in seeds if goal[1] in seed.names]
                kept = self._holder.get(goal[1])
                if kept is not None and all(kept is not seed for seed in holders):
                    holders.append(kept)
                choice = (goal, random.choice(holders))
        self._aim_key, self._aim_choice = key, choice
        self._aim_idle = time.monotonic() + _GRAFT_POLL
        return choice

    def _aimed_at(
        self, tree: DerivationTree, goal: Goal, mender: Producer
    ) -> DerivationTree | None:
        """A valid copy of `tree` in which one node of the goal's rule takes the goal, or
        None."""
        from fandango.evolution.algorithm.tablao.resolvers import local
        from fandango.language.grammar.nodes.alternative import Alternative
        from fandango.language.grammar.nodes.repetition import Repetition

        grammar = self._sampler_args[0]
        kind, name, place, value = goal
        symbol = NonTerminal(name)
        rule = grammar.rules[symbol]
        nodes = rule_nodes(rule)
        target: Any = nodes[place] if place < len(nodes) else None
        if not isinstance(target, Alternative if kind == "a" else Repetition):
            return None  # the rule is no longer the one the goal was read from
        self._aim_miss = "invalid"
        if kind == "r" and cast(Repetition, target).bounds_constraint is not None:
            return self._aimed_through_field(tree, goal, target, mender)
        found = []
        pending = [tree]
        while pending:
            node = pending.pop()
            # A generator's output is derived from its sources, not part by part.
            if not node.symbol.is_non_terminal or node.read_only or node.sources:
                continue
            if node.symbol == symbol:
                found.append(node)
            pending.extend(node.children)
        self._aim_miss = "invalid"
        if not found:
            return None
        node = random.choice(found)
        occurrence = None
        for _ in range(_AIM_DRAWS):
            drawn = DerivationTree(symbol)
            marks: list[DerivationTree] = []
            _drawn_through(
                rule,
                drawn,
                grammar,
                fuzz_budget(minimal_size(rule)),
                target,
                value,
                marks,
            )
            # An iteration count keeps the elements the node had, as far as they go; a new
            # option stays as drawn.
            self._keep_parts(
                node,
                drawn,
                None,
                spare=target.id if kind == "r" else None,
                protect=frozenset(id(part) for part in marks)
                if kind == "a"
                else frozenset(),
            )
            # Where two options derive the same children, the first is the one read.
            if goal in self._goals.at(drawn):
                occurrence = drawn
                break
        if occurrence is None:
            self._aim_miss = "unread"
            return None
        steps = []
        at = node
        while at is not tree and at.parent is not None:
            steps.append(next(i for i, c in enumerate(at.parent.children) if c is at))
            at = at.parent
        variant = tree.replace_multiple(grammar, [(node, occurrence)])
        placed = variant
        for step in reversed(steps):
            placed = placed.children[step]
        _keep_sources(placed, occurrence)
        variant = _separate_instances(variant)
        local.DEADLINE[0] = time.monotonic() + _GRAFT_CAP
        try:
            variant = _separate_instances(mender.mend(variant))
        finally:
            local.DEADLINE[0] = None
        # The repair may have changed the node again.
        if goal not in self._goals.of(variant):
            self._aim_miss = "undone"
            return None
        if str(variant) in self._sampler._emitted or not self._passes(variant):
            return None
        return variant

    def _aimed_through_field(
        self, tree: DerivationTree, goal: Goal, target: Any, mender: Producer
    ) -> DerivationTree | None:
        """A valid copy of `tree` in which a repetition with a computed count takes the
        goal's number of iterations, or None.

        The count is read from a field (`<entry>{n(<count>)}`), and the repair of a tree
        fits the repetition to the field: elements drawn to the number wanted are taken
        out again. So the field is given a value for which the count is none, one or
        several, and the repair adds or takes out the elements. A field that a generator
        makes is left alone: the specification decides its values.
        """
        from fandango.evolution.algorithm.tablao.producer import _count_with
        from fandango.evolution.algorithm.tablao.repetition import (
            empty_slots,
            slot_bound,
        )
        from fandango.evolution.algorithm.tablao.resolvers import local

        grammar = self._sampler_args[0]
        value = goal[3]
        constraint = target.bounds_constraint
        # The field each instance of the repetition reads its count from.
        fields: list[DerivationTree] = []
        try:
            groups = constraint.group_by_repetition_id(tree.find_by_origin(target.id))
        except Exception:
            groups = {}
        for rounds in groups.values():
            try:
                fields.append(
                    constraint.min(rounds[min(rounds)][0], context_includes_end=False)[
                        1
                    ]
                )
            except Exception:
                continue
        for holder, at, item in empty_slots(tree, mender._count_slots):
            if item.id == target.id and at <= len(holder.children):
                try:
                    fields.append(cast(Any, slot_bound(holder, at, item)[1]))
                except Exception:
                    continue
        fields = [
            field
            for field in fields
            if field is not None
            and isinstance(field.symbol, NonTerminal)
            and not field.read_only
            and not field.sources
            and not grammar.is_use_generator(field)
        ]
        if not fields:
            return None
        field = random.choice(fields)
        symbol = field.symbol
        assert isinstance(symbol, NonTerminal)
        as_bytes = field.contains_bytes()
        width = len(bytes(field) if as_bytes else str(field))
        fitting = []
        for number in _COUNT_VALUES:
            words: list[bytes | str]
            if as_bytes:
                if number >= 256**width:
                    continue
                words = [
                    number.to_bytes(width, "big"),
                    number.to_bytes(width, "little"),
                ]
            else:
                words = [str(number).zfill(width), str(number)]
            for word in dict.fromkeys(words):
                try:
                    fresh = grammar.parse(word, symbol)
                    if fresh is None:
                        continue
                    least = _count_with(constraint, constraint.expr_data_min, fresh)
                    most = _count_with(constraint, constraint.expr_data_max, fresh)
                except Exception:
                    continue
                if least == most and (
                    least == value if value < 2 else 2 <= least <= _COUNT_MOST
                ):
                    fitting.append((least, fresh))
        if not fitting:
            # No value of the field gives the count: nor will it in another output.
            self._aim_miss = "unread"
            return None
        fewest = min(count for count, _fresh in fitting)
        fresh = random.choice([fresh for count, fresh in fitting if count == fewest])
        variant = _separate_instances(tree.replace_multiple(grammar, [(field, fresh)]))
        local.DEADLINE[0] = time.monotonic() + _GRAFT_CAP
        try:
            variant = _separate_instances(mender.mend(variant))
        finally:
            local.DEADLINE[0] = None
        if goal not in self._goals.of(variant):
            self._aim_miss = "undone"
            return None
        if str(variant) in self._sampler._emitted or not self._passes(variant):
            return None
        return variant

    def _keep_parts(
        self,
        old: DerivationTree,
        drawn: DerivationTree,
        child: str | None,
        spare: str | None = None,
        protect: frozenset[int] = frozenset(),
    ) -> int:
        """Give `drawn`, a new derivation of the node `old`, the parts of `old`.

        A graft is after one new part, the first of `drawn` named `child`. Every other part
        of `drawn` becomes a copy of the next part of `old` with its symbol, which held in
        the output `old` comes from, and a part of `drawn` that `old` has no counterpart for
        goes where its repetition can do with an element fewer. The graft of a chunk into a
        PNG image is then that image with one chunk more, where a new derivation of the
        whole image seldom meets the constraints again. Returns the number of other parts
        that stay as drawn.
        """
        available: dict[str, collections.deque[DerivationTree]] = {}
        for part in old.children:
            if isinstance(part.symbol, NonTerminal):
                available.setdefault(part.symbol.name(), collections.deque()).append(
                    part
                )
        parts: list[DerivationTree] = []
        anew: set[int] = set()
        aimed = None
        for part in drawn.children:
            if not isinstance(part.symbol, NonTerminal):
                parts.append(part)
                continue
            name = part.symbol.name()
            if aimed is None and name == child:
                aimed = part
            elif id(part) in protect:
                pass  # what an aim is after: it stays as drawn
            elif available.get(name):
                copy_ = _fresh_copies([available[name].popleft()])[0]
                copy_.origin_repetitions = list(part.origin_repetitions)
                part = copy_
            else:
                anew.add(id(part))
            parts.append(part)
        rounds: dict[tuple[str, int], dict[int, list[DerivationTree]]] = {}
        for part in parts:
            for identifier, iteration, index in part.origin_repetitions:
                rounds.setdefault((identifier, iteration), {}).setdefault(
                    index, []
                ).append(part)
        gone: set[int] = set()
        for (identifier, iteration), by_index in rounds.items():
            repetition = self._repetitions.get(identifier)
            if repetition is None or identifier == spare:
                continue  # a fixed or a computed number of elements, or the one aimed at
            count = sum(
                any(id(p) not in gone for p in group) for group in by_index.values()
            )
            for index in sorted(by_index, reverse=True):
                group = [p for p in by_index[index] if id(p) not in gone]
                if not group or count <= repetition.min:
                    continue
                if not all(id(p) in anew for p in group if p.symbol.is_non_terminal):
                    continue
                gone.update(id(p) for p in group)
                count -= 1
                for later in by_index.values():
                    for part in later:
                        part.origin_repetitions = [
                            (i, it, r - 1)
                            if (i, it) == (identifier, iteration) and r > index
                            else (i, it, r)
                            for i, it, r in part.origin_repetitions
                        ]
        drawn.set_children([part for part in parts if id(part) not in gone])
        return len(anew - gone)

    def _variants(
        self, tree: DerivationTree, deadline: float
    ) -> Iterator[tuple[DerivationTree, set[tuple[str, str]], int, bool]]:
        """Copies of a valid output, each with its grammar edges, its shape and whether that
        shape is new.

        The expensive residual search ran once for `tree`; a copy costs one move and one
        check of every constraint, and is kept only if it meets them all. Copies with a
        shape no output had come first, made by one of three moves:

        - redraw: free fields whose derivation can vary are drawn anew. A field is free
          when no constraint and no computed count names a symbol in its subtree and it is
          not produced by a generator.
        - splice: a part is replaced by a part with the same symbol from an earlier valid
          output (or from elsewhere in this one), so parts the constraints tie together
          move as a whole.
        - resize: a repetition with fixed bounds gains an element taken from an earlier
          output, or loses one.

        Each move also comes with a repair after it (`_mended`), as a move of its own: the
        copy's lengths, offsets, checksums and counts are settled again, at the price of a
        pass over the tree.

        Each move keeps count of the time it took and of what its valid copies found: the
        options and iteration counts no output had taken, and their new shapes, each worth
        a share of one as when the sources share the time (`_find`). A move is tried while
        a find costs less through it than through a new output of a source, and is chosen
        in proportion to its finds per second. Copies are cheap and nearly always have a
        new shape, but early in a run a new output of a source finds options a copy does
        not: counted in shapes, copies were 850 of the 990 outputs a PHP run made for 200
        asked, and outputs asked for without copies covered 7 points more of the
        alternatives after 200 and 4 more of the repetitions (nine specifications).

        With `relay`, a move is tried while an option or iteration count no output had
        taken costs less through it than through a new output of a source, new shapes
        aside, and a source that has run `b` seconds without one is taken to find one per
        `b` seconds: copies wait while the sources find options and take over once they
        stop. Given equal time, a run without copies covered 4 points more of the
        alternatives after 40 seconds than one with them, and 2 points fewer of the
        repetitions after 300 (nine specifications, three seeds).

        A valid copy that repeats a shape
        is set aside; such copies, then copies with fresh values in free fields, fill what
        is left of the `variants` copies while a repeat is cheap enough (`_REPEAT_WORTH`).
        Each phase ends after `_VARIANT_MISSES` failed or repeated copies in a row, or at
        `deadline`.
        """
        quota = self._variants_per_output
        if quota <= 0:
            return
        self._free_cache = {}  # ids are reused across trees
        free = [node for node in _subtrees(tree) if self._free(node)]
        emitted = self._sampler._emitted
        shapes = self._shapes
        own = _Parts(tree, self._shapely, self._repetitions)
        self._donors.append(own)
        # What the outputs made so far and the copies of this one took.
        reached: set[Any] = getattr(self, "_reached", set())
        got = set(self._taken_by(tree))
        moves: dict[str, Callable[[], DerivationTree | None]] = {}
        varying = [node for node in free if node.nonterminal.name() in self._shapely]
        if varying:
            moves["redraw"] = lambda: self._redraw(tree, varying)
        if own.nodes:
            moves["splice"] = lambda: self._splice(tree, own)
        if own.lists:
            moves["resize"] = lambda: self._resize(tree, own)
        if self._sampler.mender is not None:
            # Each move again, followed by a repair: where a length, an offset or a
            # checksum covers the part that changed (ICC, Ogg, zlib), no copy holds
            # without one.
            for name, first in list(moves.items()):
                moves[name + " mended"] = cast(
                    Any, lambda move=first: self._mended(move())
                )
            if self._recounting:
                counted = [node for node in _subtrees(tree) if self._settable(node)]
                if counted:
                    moves["recount mended"] = lambda: self._mended(
                        self._recount(tree, counted)
                    )
            if self._counting:
                due = self._counts_due(tree, reached)
                if due:
                    moves["count"] = lambda: self._counted_copy(
                        tree, [goal for goal in due if goal not in got]
                    )
        spares: list[tuple[DerivationTree, set[tuple[str, str]], int, bool]] = []
        spare_moves: list[str] = []
        made = 0
        misses = 0
        while (
            made < quota
            and misses < _VARIANT_MISSES
            and time.monotonic() - self._waited < deadline
        ):
            # A move is worth trying while a new shape costs less through it than through a
            # new output; now and then every move gets a try, so a move can come back.
            trying = random.random() < _MOVE_RETRY
            names = [
                n
                for n in moves
                if trying
                or (
                    self._move_goal_cost(n) <= self._goal_cost
                    if self._relay
                    else self._move_cost(n) <= self._original_cost
                )
            ]
            if not names:
                break
            move = random.choices(
                names, [1.0 / (self._move_cost(n) + 1e-6) for n in names]
            )[0]
            tally = self._moves[move]
            began = time.monotonic()
            try:
                variant = moves[move]()
                key = None if variant is None else str(variant)
                kept = (
                    variant is not None and key not in emitted and self._passes(variant)
                )
            except Exception:
                kept = False
            if kept:
                assert variant is not None and key is not None  # `kept`
                emitted.add(key)
                edges, shape = _profile(variant)
            tally[1] += 1
            tally[2] += time.monotonic() - began
            if tally[1] >= _MOVE_MEMORY:
                tally[:] = [value / 2 for value in tally]
            if not kept:
                misses += 1
                continue
            assert variant is not None  # `kept`
            if shape in shapes:
                spares.append((variant, edges, shape, False))
                spare_moves.append(move)
                misses += 1
                continue
            shapes.add(shape)
            new = {
                goal for goal in self._taken_by(variant) if goal not in reached
            } - got
            got |= new
            tally[0] += self._find(len(new), True)
            tally[3] += len(new)
            if move == "recount mended":
                self._recounted[self._recount_last][1] += self._find(len(new), True)
            misses = 0
            made += 1
            self.made_by = move
            yield variant, edges, shape, True
        # A repeated shape is worth `_REPEAT_WORTH` of a new one: copies that repeat one are
        # put out while one costs less than that share of what a new shape costs now. Now
        # and then one is made all the same, so that its cost stays known.
        keep = True
        if not self._repeats_welcome():
            if not free or random.random() >= _MOVE_RETRY:
                return
            quota = made + 1
            spares = []
            # Made for its cost alone, it takes no place that a new shape could have.
            keep = self._place_to_spare()
        for spare, move in zip(spares[: quota - made], spare_moves, strict=False):
            made += 1
            self.made_by = f"{move} repeat"
            yield spare
        misses = 0
        tally = self._moves["values"]
        while (
            free
            and made < quota
            and misses < _VARIANT_MISSES
            and time.monotonic() - self._waited < deadline
        ):
            began = time.monotonic()
            try:
                variant = self._redraw(tree, free)
                key = str(variant)
                kept = key not in emitted and self._passes(variant)
            except Exception:
                kept = False
            if kept:
                assert variant is not None and key is not None  # `kept`
                emitted.add(key)
                edges, shape = _profile(variant)
            taken = time.monotonic() - began
            self._fill_spent += taken
            tally[1] += 1
            tally[2] += taken
            if tally[1] >= _MOVE_MEMORY:
                tally[:] = [value / 2 for value in tally]
            if not kept:
                misses += 1
                continue
            assert variant is not None  # `kept`
            tally[0] += 1
            fresh = shape not in shapes
            shapes.add(shape)
            misses = 0
            made += 1
            if not (keep or fresh):
                continue
            self.made_by = "values"
            yield variant, edges, shape, fresh

    def _repeats_welcome(self, made: bool = False) -> bool:
        """Whether an output that repeats a shape is worth its time and its place.

        Its time: it costs at most `_REPEAT_WORTH` of what a new shape costs now, both with
        the time the caller takes with an output. A repeat still to be made costs a copy
        with fresh values; one that is `made` already (an output of Fandango's algorithm)
        costs nothing more. Its place: see `_place_to_spare`.
        """
        taking = self._taking_cost
        cost = 0.0 if made else self._move_cost("values")
        return (
            cost + taking <= _REPEAT_WORTH * (self._fresh_cost + taking)
            and self._place_to_spare()
        )

    def _place_to_spare(self) -> bool:
        """Whether a repeat takes no place that a new shape could have.

        A caller who asks for a number of outputs gets as many new shapes among them as the
        run can make: a repeat goes out only when that number is out of reach (at the
        present cost of a new shape, the outputs still asked for would take more than
        `1 / _REPEAT_WORTH` times as long as the run has taken), or when new shapes have
        stopped coming (none for `_REPEAT_WORTH` of the run). Without a number asked for,
        a repeat costs only its time.
        """
        wanted = getattr(self, "desired_solutions", None)
        if wanted is None:
            return True
        left = max(0, wanted - self._put)
        return (
            left * self._fresh_cost * _REPEAT_WORTH > self._ran
            or self._ran - self._fresh_at > _REPEAT_WORTH * self._ran
        )

    def _mended(self, variant: DerivationTree | None) -> DerivationTree | None:
        """`variant` after a repair of what the move that made it left invalid
        (`Producer.mend`), or None."""
        mender = self._sampler.mender
        if variant is None or mender is None:
            return None
        _local.DEADLINE[0] = time.monotonic() + _GRAFT_CAP
        try:
            return _separate_instances(mender.mend(_separate_instances(variant)))
        finally:
            _local.DEADLINE[0] = None

    def _move_cost(self, name: str) -> float:
        """Seconds a find costs through the move `name`, so far (`_find`); for the copies
        with fresh values, seconds a valid copy costs. A move that has found nothing yet
        counts half a new shape; one after options and counts (`_counted_copy`,
        `_recount`), half a count."""
        found, _, seconds = self._moves[name][:3]
        return seconds / max(
            found,
            0.5
            if name in ("values", "count", "recount mended")
            else self._find(0, True) / 2,
        )

    def _move_goal_cost(self, name: str) -> float:
        """Seconds an option or iteration count no output had taken costs through the move
        `name`, so far. A move that has found none counts half of one."""
        _, _, seconds, goals = self._moves[name]
        return seconds / max(goals, 0.5)

    def _find(self, new: int, fresh: bool) -> float:
        """What an output found: `new` options and iteration counts no output had taken,
        and its shape if it is `fresh`, worth `1 / _worth` of one, as when the sources
        share the time."""
        return new + fresh / self._worth

    def _redraw(
        self, tree: DerivationTree, pool: list[DerivationTree]
    ) -> DerivationTree:
        """A copy of `tree` with one to three of the fields in `pool` drawn anew."""
        grammar = self._sampler_args[0]
        picks = random.sample(pool, min(len(pool), random.randint(1, 3)))
        picks = [
            n for n in picks if not any(o is not n and _below(n, o) for o in picks)
        ]
        replacements = [
            (node, grammar.fuzz(node.nonterminal, max_nodes=max(50, 2 * _count(node))))
            for node in picks
        ]
        return tree.replace_multiple(grammar, replacements)

    def _splice(self, tree: DerivationTree, own: "_Parts") -> DerivationTree | None:
        """A copy of `tree` with one part replaced by a same-symbol part of an earlier output."""
        node = random.choice(own.nodes)
        name = node.nonterminal.name()
        donors = [d for d in self._donors if name in d.by_name]
        donor = random.choice(random.choice(donors).by_name[name])
        if donor is node:
            return None
        return tree.replace_multiple(
            self._sampler_args[0], [(node, _fresh_copies([donor])[0])]
        )

    def _resize(self, tree: DerivationTree, own: "_Parts") -> DerivationTree | None:
        """A copy of `tree` in which one repetition has one element more or one fewer."""
        parent, identifier, iteration, rounds = random.choice(own.lists)
        repetition = self._repetitions[identifier]
        children = parent.children
        last = max(rounds)
        changed = parent.deepcopy(
            copy_children=True, copy_parent=False, copy_params=False
        )
        kept = changed.children
        grow = random.random() < 0.5
        if grow and len(rounds) < repetition.max:
            groups = [g for d in self._donors for g in d.groups.get(identifier, ())]
            anchor = rounds[last][-1]
            at = next(
                i
                for i, o in enumerate(anchor.origin_repetitions)
                if o[:2] == (identifier, iteration)
            )
            prefix = anchor.origin_repetitions[:at] + [
                (identifier, iteration, last + 1)
            ]
            group = random.choice(groups)
            copies = _fresh_copies(group)
            for copy_, original in zip(copies, group, strict=False):
                inner = next(
                    i
                    for i, o in enumerate(original.origin_repetitions)
                    if o[0] == identifier
                )
                copy_.origin_repetitions = (
                    prefix + copy_.origin_repetitions[inner + 1 :]
                )
            position = next(i for i, c in enumerate(children) if c is anchor) + 1
            changed.set_children(kept[:position] + copies + kept[position:])
        elif not grow and len(rounds) > repetition.min:
            gone = random.choice(list(rounds))
            drop = {id(c) for c in rounds[gone]}
            remaining = []
            for original, copy_ in zip(children, kept, strict=False):
                if id(original) in drop:
                    continue
                copy_.origin_repetitions = [
                    (i, it, r - 1)
                    if (i, it) == (identifier, iteration) and r > gone
                    else (i, it, r)
                    for i, it, r in copy_.origin_repetitions
                ]
                remaining.append(copy_)
            changed.set_children(remaining)
        else:
            return None
        return tree.replace_multiple(self._sampler_args[0], [(parent, changed)])

    def _counts_due(self, tree: DerivationTree, reached: set[Any]) -> list[Any]:
        """The computed counts that no output has taken, in the rules `tree` holds, that
        have not failed `_AIM_FAILS` times; with `counts` "all", every option and iteration
        count of those rules that no output has taken."""
        if self._count_goals is None and self._counting_all:
            self._count_goals = sorted(self._goals.all)
        if self._count_goals is None:
            from fandango.language.grammar.nodes.repetition import Repetition

            grammar = self._sampler_args[0]
            places = {
                (symbol.name(), place)
                for symbol, rule in grammar.rules.items()
                for place, node in enumerate(rule_nodes(rule))
                if isinstance(node, Repetition) and node.bounds_constraint is not None
            }
            self._count_goals = sorted(
                g for g in self._goals.all if g[0] == "r" and (g[1], g[2]) in places
            )
        if not self._count_goals:
            return []
        names = {
            node.nonterminal.name()
            for node in _subtrees(tree)
            if node.symbol.is_non_terminal
        }
        fails = self._count_fails
        return [
            goal
            for goal in self._count_goals
            if goal[1] in names
            and goal not in reached
            and fails.get(goal, 0) < _AIM_FAILS
        ]

    def _counted_copy(
        self, tree: DerivationTree, due: list[Any]
    ) -> DerivationTree | None:
        """A copy of `tree` aimed at one of the computed counts `due` (`_aimed_at`), the one
        that has failed least, or None.

        An aim waits until the sources stop finding options and counts by themselves
        (`_aim_target`), and in a run of a few minutes they may never stop: an ICC run
        aimed at nothing in 160 seconds. A computed count, though, is one no draw of a
        source chooses, since the count is read from a field. As a move of the copies it is
        tried while its finds cost no more than those of the sources.
        """
        mender = self._sampler.mender
        if mender is None or not due:
            return None
        fails = self._count_fails
        least = min(fails.get(goal, 0) for goal in due)
        goal = random.choice([goal for goal in due if fails.get(goal, 0) == least])
        try:
            variant = self._aimed_at(tree, goal, mender)
        except Exception:
            variant = None
        if variant is None:
            # As after an aim (`_aim`): a count that no value of the field gives is given up.
            fails[goal] = fails.get(goal, 0) + (
                _AIM_FAILS
                if self._aim_miss == "unread"
                else 2
                if self._aim_miss == "undone"
                else 1
            )
        return variant

    def _settable(self, node: DerivationTree) -> bool:
        """Whether `node` is a field that a constraint or a computed count names, short
        enough to set (`_recount`), and not a generator's. A field of bits (PCAP, zlib)
        has no bytes of its own: its width is its bits in bytes."""
        if not (
            node.parent is not None
            and node.symbol.is_non_terminal
            and node.nonterminal.name() in self._named
            and not node.read_only
            and not node.sources
        ):
            return False
        try:
            width = (
                -(-len(_field_text(node)) // 8)
                if node.contains_bits()
                else len(node.to_bytes())
            )
        except Exception:
            return False
        return width <= _RECOUNT_WIDTH

    def _recount(
        self, tree: DerivationTree, pool: list[DerivationTree]
    ) -> DerivationTree | None:
        """A copy of `tree` in which one field of `pool`, named by a constraint or a
        computed count, takes a new value, or None.

        The repair after the move (`_mended`) then settles what the field decides: the
        counts read from it, and the fields a constraint works out from it. No other move
        changes such a field: it is not free, so a redraw leaves it, and a repair keeps the
        value it has while its constraints hold. In ICC a tag's size is worked out from the
        size it states (`fix_size`: the header and 0 to 16 elements, by that size modulo
        17), and the element counts of the arrays are read from it; in 160 seconds the
        outputs took 51% of the iteration counts.

        Half the time a field of bytes becomes a number with few set places
        (`_count_value`); otherwise, and where the field's rule takes none of those or the
        field holds bits, it is drawn from its rule. A field the repair puts back as it was (a checksum, an offset)
        finds nothing, and fields are chosen by their finds per try.
        """
        grammar = self._sampler_args[0]
        names: dict[str, list[DerivationTree]] = {}
        for node in pool:
            names.setdefault(node.nonterminal.name(), []).append(node)
        tallies = [self._recounted.setdefault(name, [0.0, 0.0]) for name in names]
        name = random.choices(
            list(names), [(found + 1) / (tries + 2) for tries, found in tallies]
        )[0]
        self._recount_last = name
        self._recounted[name][0] += 1
        node = random.choice(names[name])
        if node.contains_bytes() and not node.contains_bits() and random.random() < 0.5:
            old = node.to_bytes()
            for _ in range(_RECOUNT_DRAWS):
                value = _count_value(old)
                new = (
                    None
                    if value == old
                    else grammar.parse(value, start=node.nonterminal)
                )
                if new is not None:
                    return tree.replace_multiple(grammar, [(node, new)])
        new = grammar.fuzz(node.nonterminal, max_nodes=max(50, 2 * _count(node)))
        if _field_text(new) == _field_text(node):
            return None
        return tree.replace_multiple(grammar, [(node, new)])

    def _free(self, node: DerivationTree) -> bool:
        if node.parent is None or not node.symbol.is_non_terminal:
            return False
        known = self._free_cache.get(id(node))
        if known is not None:
            return known
        free = True
        for inner in _subtrees(node):
            if not inner.symbol.is_non_terminal:
                continue
            if (
                inner.read_only
                or inner.sources
                or inner.nonterminal.name() in self._named
            ):
                free = False
                break
        self._free_cache[id(node)] = free
        return free


_TRACE = bool(__import__("os").environ.get("TABLAO_TRACE"))
# In a portfolio, a sampler step's searches stop after this many seconds, or three times the
# slowest successful step so far (up to the maximum), so the genetic algorithm takes its turns
# in between.
_STEP_CAP = 30.0
_STEP_CAP_MAX = 90.0
# Nor after this share of the seconds the sources have run so far, or `_STEP_LEAST` seconds
# where that is more: a step that tried four classes without a member took 30 of the first
# 73 seconds of a JPEG run, in which the other sources put out ten outputs a second.
_STEP_SHARE = 0.25
_STEP_LEAST = 2.0
# The same while the classes take their first turns (`_first_round`): a class that misses its
# turn comes after a second input of the others.
_ROUND_LEAST = 4.0
# Inputs each class gives before copies and the other sources, and the seconds of the run after
# which one is enough. The second input of a class takes other values where the class leaves
# them free, a copy of the first mostly does not: with one round the first 60 inputs held 29
# of the classes a labeler found on TGA and 39 on BMP, with two 37 and 44, and a third added none.
# CBOR's first 100 cover 86% of the alternatives with two rounds and 94% with one.
_ROUNDS = 2
_ROUNDS_SECONDS = 30.0
# Turns a class can miss in the first rounds and still be owed one (`PartitionSampler.waits`),
# and the seconds all such turns may take before the other sources have turns between them.
_ROUND_MISSES = 3
_ROUND_LOST = 20.0
# Classes `PartitionSampler.grow` may add, and the alternatives each may fix.
_MAX_GROWN = 64
_GROWN_CHOICES = 4
# Seconds between rounds of directed growth (`PartitionSampler.grow_toward`).
_GROW_EVERY = 60.0


def _direct_nonterminals(node: Any) -> set[str]:
    """Names of the nonterminals a grammar node reaches without passing another nonterminal."""
    found: set[str] = set()
    pending = [node]
    while pending:
        current = pending.pop()
        symbol = getattr(current, "symbol", None)
        if symbol is not None and getattr(symbol, "is_non_terminal", False):
            found.add(symbol.name())
            continue
        pending.extend(
            current.children()
            if callable(getattr(current, "children", None))
            else getattr(current, "children", None) or ()
        )
        inner = getattr(current, "node", None)
        if inner is not None:
            pending.append(inner)
    return found


def _choice_graph(grammar: Grammar) -> dict[str, list[tuple[int, set[str]]]]:
    """For each nonterminal, the nonterminals each of its alternatives reaches directly, as
    (alternative index, names); index -1 for a rule without alternatives."""
    graph: dict[str, list[tuple[int, set[str]]]] = {}
    for symbol, rule in grammar.rules.items():
        alternatives = getattr(rule, "alternatives", None)
        if alternatives and len(alternatives) > 1:
            graph[symbol.name()] = [
                (i, _direct_nonterminals(a)) for i, a in enumerate(alternatives)
            ]
        else:
            graph[symbol.name()] = [(-1, _direct_nonterminals(rule))]
    return graph


def _reachable_edges(grammar: Grammar, start_symbol: str) -> set[tuple[str, str]]:
    """Every pair of a nonterminal reachable from the start symbol and a nonterminal that
    one of its alternatives holds."""
    graph = _choice_graph(grammar)
    edges: set[tuple[str, str]] = set()
    reached = set()
    pending = [start_symbol]
    while pending:
        name = pending.pop()
        if name in reached or name not in graph:
            continue
        reached.add(name)
        for _, names in graph[name]:
            edges.update((name, child) for child in names)
            pending.extend(names)
    return {(parent, child) for parent, child in edges if child in graph}


def _deep_graph(
    grammar: Grammar, start_symbol: str
) -> tuple[dict[str, list[tuple[int, set[str]]]], set[tuple[str, str]]]:
    """`_choice_graph` with the sources of generators as parts, and the edges below them.

    A nonterminal whose value a generator computes from other nonterminals (WOFF2's
    compressed data, from a table block) is derived with those: they are drawn from the
    grammar and kept as its sources, outside the output's own tree. For each such
    nonterminal an output can hold, the graph has its sources under the index -2; the
    edges returned are those to the sources and all below them.
    """
    graph = {
        name: list(alternatives)
        for name, alternatives in _choice_graph(grammar).items()
    }
    held = {start_symbol} | {
        child for _, child in _reachable_edges(grammar, start_symbol)
    }
    hidden: set[tuple[str, str]] = set()
    pending: list[str] = []
    for symbol, generator in grammar.generators.items():
        name = symbol.name()
        sources = {
            node.symbol.name() for node in generator.nonterminals.values()
        } & set(graph)
        if name in held and name in graph and sources:
            graph[name].append((-2, sources))
            hidden.update((name, source) for source in sources)
            pending.extend(sources)
    reached: set[str] = set()
    while pending:
        name = pending.pop()
        if name in reached or name not in graph:
            continue
        reached.add(name)
        for index, names in graph[name]:
            # A source's own generator reads the nonterminal it is the source of.
            if index != -2:
                hidden.update((name, child) for child in names if child in graph)
                pending.extend(names)
    return graph, hidden


def _nesting(tree: DerivationTree) -> set[tuple[str, str, str]]:
    """The chains of three nested nonterminals that `tree` holds."""
    chains = set()
    pending = [(tree, "", "")]
    while pending:
        node, parent, higher = pending.pop()
        symbol = node.symbol
        if not isinstance(symbol, NonTerminal):
            continue
        name = symbol.name()
        if higher:
            chains.add((higher, parent, name))
        pending.extend((child, name, parent) for child in node.children)
    return chains


def _drawn_through(
    node: Any,
    parent: DerivationTree,
    grammar: Grammar,
    budget: int,
    target: Any,
    value: int,
    marks: list[DerivationTree],
) -> None:
    """Derive the grammar node `node` into `parent` as Fandango's fuzzer does, except that
    `target`, an alternative or a repetition at or below `node`, takes `value`: that
    option, or no, one or several iterations. The parts `target` derives go to `marks`."""
    from fandango.language.grammar.nodes.alternative import Alternative
    from fandango.language.grammar.nodes.concatenation import Concatenation
    from fandango.language.grammar.nodes.repetition import Repetition

    def holds(inner: Any) -> bool:
        return any(below is target for below in rule_nodes(inner))

    before = len(parent.children)
    if node is target:
        if isinstance(node, Alternative):
            node.alternatives[value].fuzz(parent, grammar, budget)
        else:
            count = value if value < 2 else random.randint(2, max(2, min(4, node.max)))
            node.fuzz(parent, grammar, budget, override_iterations_to_perform=count)
        marks.extend(parent.children[before:])
    elif isinstance(node, Concatenation):
        for item in node.nodes:
            if holds(item):
                _drawn_through(item, parent, grammar, budget, target, value, marks)
            else:
                item.fuzz(parent, grammar, budget)
    elif isinstance(node, Alternative):
        option = random.choice(
            [option for option in node.alternatives if holds(option)]
        )
        _drawn_through(option, parent, grammar, budget, target, value, marks)
    elif isinstance(node, Repetition):
        # The target stands in one iteration of a repetition around it.
        node.iteration += 1
        iteration = node.iteration
        low = max(1, node.min)
        rounds = random.randint(low, max(low, min(3, node.max)))
        chosen = random.randrange(rounds)
        for index in range(rounds):
            start = len(parent.children)
            if index == chosen:
                _drawn_through(node.node, parent, grammar, budget, target, value, marks)
            else:
                node.node.fuzz(parent, grammar, budget)
            for child in parent.children[start:]:
                child.origin_repetitions.insert(0, (node.id, iteration, index))
    else:
        node.fuzz(parent, grammar, budget)


def _keep_sources(placed: DerivationTree, drawn: DerivationTree) -> None:
    """Give `placed`, the copy of `drawn` that stands in a tree, the sources of `drawn`.

    Fandango derives the sources of a part it puts into a tree again, from the part's
    value through the generator that decodes it. Where that generator reads other parts of
    the tree as well (a WOFF2 table block is cut out of the decompressed data by the table
    directory, which the new tree has not settled yet), the value decodes to something
    else than it was made from: the collection table block a draw was aimed at came back
    as the specification's stand-in, a lone head table. The sources a part was drawn with
    are the ones its value encodes.
    """
    pending = [(placed, drawn)]
    while pending:
        new, old = pending.pop()
        if new.symbol != old.symbol or len(new.children) != len(old.children):
            continue
        if old.sources:
            new.sources = [source.deepcopy(copy_parent=False) for source in old.sources]
        pending.extend(zip(new.children, old.children, strict=True))


def _unlocked(tree: DerivationTree, grammar: Grammar) -> DerivationTree:
    """`tree`, or a copy without the read-only marks of Fandango's count repair.

    Where that repair deletes every element of a repetition with a computed count, it marks
    the repetition's node and the part the count is read from read-only, so that its own
    mutations do not grow the elements again. An output of Fandango's algorithm keeps the
    marks, and nothing built from it here could change those parts: a JPEG scan header
    (the number of restart markers is read from it) was no place for a graft (of 20 grafts
    of a three-component header none was tried, and 3 hold without the marks), and no
    repair could set its component selectors after a graft into the frame header (missed
    by 15 to 20 of 20 such grafts, by 0 to 3 without the marks). What a generator made
    stays read-only: it is derived from its sources, not part by part.
    """

    def open_nodes(root: DerivationTree) -> Iterator[DerivationTree]:
        pending = [root]
        while pending:
            node = pending.pop()
            yield node
            if node.symbol.is_non_terminal and not grammar.is_use_generator(node):
                pending.extend(node.children)

    if not any(node.read_only for node in open_nodes(tree)):
        return tree
    tree = tree.deepcopy(copy_parent=False)
    for node in open_nodes(tree):
        node.read_only = False
    return tree


# Of the low draws of a character class, the share that takes its first character, and how
# many of the characters after it the others choose from.
_LOW_FIRST = 0.75
_LOW_NEXT = 3


@contextlib.contextmanager
def _low_values(on: bool = True) -> Iterator[None]:
    """While open (and `on`), a regular-expression terminal is drawn low: each character
    is the first of its class three times in four and one of the next three otherwise,
    and a repeat takes its least count.

    A rule over the values of a new part is as often as not a call no repair sees into,
    and some hold only near the least values, which a uniform draw never is: the code
    lengths of a JPEG Huffman table, sixteen counts of a byte each, must stay within a
    Kraft sum that leaves the first count one at most, the second three, and so on.
    """
    if not on:
        yield
        return

    def choice(options: Any) -> Any:
        if len(options) < 2 or random.random() < _LOW_FIRST:
            return options[0]
        return options[random.randint(1, min(_LOW_NEXT, len(options) - 1))]

    def randint(low: int, high: int) -> int:
        return low

    drawing: Any = regex_sampler
    kept = drawing.choice, drawing.randint
    drawing.choice, drawing.randint = choice, randint
    try:
        yield
    finally:
        drawing.choice, drawing.randint = kept


def _source_edges(tree: DerivationTree) -> set[tuple[str, str]]:
    """The grammar edges to and inside the sources of the generators of `tree`."""
    edges = set()
    pending: list[tuple[DerivationTree, str | None, bool]] = [(tree, None, False)]
    while pending:
        node, parent, inside = pending.pop()
        if not isinstance(node.symbol, NonTerminal):
            continue
        name = node.symbol.name()
        if inside and parent is not None:
            edges.add((parent, name))
        for child in node.children:
            pending.append((child, name, inside))
        for source in node.sources:
            pending.append((source, name, True))
    return edges


# Earlier outputs whose parts a copy may take.
_DONORS = 16
# Outputs a graft may start from: the latest, and as many of the latest that brought a new
# grammar edge.
_SEEDS = 24
# Draws of a part until it holds the child a graft aims at, seconds and search steps the
# repair of one graft may take, the base of the wait after a failed graft (in outputs), and
# seconds between looks for an edge to aim at while there is none.
_GRAFT_DRAWS = 16
# Derivations of a rule's node drawn for an aim until one reads as the goal; the outputs a
# goal waits after its first failed aim (three times longer after each further one), and
# the failed aims after which it is given up.
_AIM_DRAWS = 4
_AIM_WAIT = 10
_AIM_FAILS = 5
# The values tried for the field a computed count is read from, as a number of the field's
# width in either byte order or in digits, and the most iterations "several" may mean.
_COUNT_VALUES = (
    0,
    1,
    2,
    3,
    4,
    5,
    6,
    8,
    12,
    16,
    17,
    24,
    32,
    48,
    64,
    100,
    128,
    255,
    256,
    257,
    300,
    511,
    512,
    600,
    768,
    1000,
    1024,
    4096,
)
_COUNT_MOST = 8
# An option or an iteration count that at most this many outputs hold gets further
# variants of an output that holds it (`_thicken`).
_THIN = 3
_GRAFT_CAP = 3.0
_GRAFT_SEARCH_STEPS = 64
_GRAFT_WAIT = 3
_GRAFT_POLL = 0.25
# Seconds and tries the failed grafts of one new part may take before they wait longer each
# time, the tries a graft counts for whose repair took the new part out, the tries one aim
# gets, and the grammars kept for aimed draws.
_GRAFT_SECONDS = 8.0
_GRAFT_TRIES = 64
_GRAFT_OUT_TRIES = 4
_AIM_TRIES = 3
_AIM_GRAMMARS = 8
# Numbers for the repetition instances of copied parts: a computed count groups the
# elements it counts by instance, so two parts of one output must not share one.
_INSTANCES = itertools.count(1 << 40)


class _Seed:
    """A valid output a graft may start from, and the names of its nonterminals."""

    def __init__(self, tree: DerivationTree, edges: set[tuple[str, str]]) -> None:
        self.tree = tree
        self.names = {tree.nonterminal.name()} | {
            name for edge in edges for name in edge
        }


class _Parts:
    """The parts of a valid output that copies may move.

    `nodes`: its nonterminal nodes that are not generated and whose derivation can vary
    (`by_name`: by symbol). `lists`: (parent, repetition, instance, elements by index) for
    each resizable repetition among a node's children; `groups`: those elements by
    repetition.
    """

    def __init__(
        self, tree: DerivationTree, shapely: set[str], repetitions: dict[Any, Any]
    ) -> None:
        self.nodes: list[DerivationTree] = []
        self.by_name: dict[str, list[DerivationTree]] = {}
        self.lists: list[
            tuple[DerivationTree, str, int, dict[int, list[DerivationTree]]]
        ] = []
        self.groups: dict[str, list[list[DerivationTree]]] = {}
        pending = [tree]
        while pending:
            node = pending.pop()
            if not node.symbol.is_non_terminal or node.read_only or node.sources:
                continue
            if node is not tree and node.nonterminal.name() in shapely:
                self.nodes.append(node)
                self.by_name.setdefault(node.nonterminal.name(), []).append(node)
            found: dict[tuple[str, int], dict[int, list[DerivationTree]]] = {}
            for child in node.children:
                pending.append(child)
                for identifier, iteration, index in child.origin_repetitions:
                    if identifier in repetitions:
                        found.setdefault((identifier, iteration), {}).setdefault(
                            index, []
                        ).append(child)
            for (identifier, iteration), rounds in found.items():
                if any(c.read_only for group in rounds.values() for c in group):
                    continue
                self.lists.append((node, identifier, iteration, rounds))
                self.groups.setdefault(identifier, []).extend(rounds.values())


def _ungroup(tree: DerivationTree, grammar: Grammar) -> None:
    """Take the helpers of `count_groups` out of `tree`, in place: their children stand where
    they stood. With `<array1_counted>` below it, an array of CBOR was no derivation of the
    rule as written, so neither the options and counts it takes (`goals.py`) nor a copy's
    moves were found in it."""
    pending = [tree]
    while pending:
        node = pending.pop()
        children = node.children
        while any(
            c.symbol.is_non_terminal and c.symbol not in grammar.rules for c in children
        ):
            children = [
                part
                for c in children
                for part in (
                    c.children
                    if c.symbol.is_non_terminal and c.symbol not in grammar.rules
                    else [c]
                )
            ]
        if len(children) != len(node.children) or any(
            new is not old for new, old in zip(children, node.children, strict=True)
        ):
            node.set_children(children)
        pending.extend(node.children)


def _fresh_copies(nodes: list[DerivationTree]) -> list[DerivationTree]:
    """Copies of sibling subtrees whose repetition instances are numbered anew."""
    renumbered: dict[tuple[str, int], int] = {}
    copies = [node.deepcopy(copy_parent=False) for node in nodes]
    for copy_ in copies:
        for node in _subtrees(copy_):
            if node.origin_repetitions:
                node.origin_repetitions = [
                    (i, renumbered.setdefault((i, it), next(_INSTANCES)), r)
                    for i, it, r in node.origin_repetitions
                ]
    return copies


def _separate_instances(tree: DerivationTree) -> DerivationTree:
    """`tree`, or a copy in which every node's children have repetition instances of their
    own if two nodes shared one."""
    owners: dict[tuple[str, int], int] = {}
    shared = False
    pending = [tree]
    while pending and not shared:
        node = pending.pop()
        for child in node.children:
            if not child.symbol.is_non_terminal:
                continue
            pending.append(child)
            for identifier, iteration, _ in child.origin_repetitions:
                if owners.setdefault((identifier, iteration), id(node)) != id(node):
                    shared = True
    if not shared:
        return tree
    tree = tree.deepcopy(copy_parent=False)
    pending = [tree]
    while pending:
        node = pending.pop()
        renumbered: dict[tuple[str, int], int] = {}
        for child in node.children:
            pending.append(child)
            if child.origin_repetitions:
                child.origin_repetitions = [
                    (i, renumbered.setdefault((i, it), next(_INSTANCES)), r)
                    for i, it, r in child.origin_repetitions
                ]
    return tree


def _resizable(grammar: Grammar) -> dict[Any, Any]:
    """The repetitions with fixed bounds that allow more than one length, by identifier."""
    from fandango.language.grammar.nodes.repetition import Repetition

    found = {}
    for rule in grammar.rules.values():
        pending = [rule]
        while pending:
            current = pending.pop()
            if (
                isinstance(current, Repetition)
                and current.bounds_constraint is None
                and current.internal_max != current.min
            ):
                found[current.id] = current
            below = getattr(current, "children", None)
            pending.extend(below() if callable(below) else below or ())
            node = getattr(current, "node", None)
            if node is not None and not callable(below):
                pending.append(node)
    return found


def _shapely(grammar: Grammar) -> set[str]:
    """The nonterminals whose derivations take more than one shape: a choice, an optional
    part or a repetition of varying length is reachable from them."""
    from fandango.language.grammar.nodes.repetition import Repetition

    varies: set[str] = set()
    children: dict[str, set[str]] = {}
    for symbol, rule in grammar.rules.items():
        name = symbol.name()
        found = children[name] = set()
        pending = [rule]
        while pending:
            current = pending.pop()
            inner = getattr(current, "symbol", None)
            if inner is not None and getattr(inner, "is_non_terminal", False):
                found.add(inner.name())
                continue
            alternatives = getattr(current, "alternatives", None)
            if alternatives and len(alternatives) > 1:
                varies.add(name)
            if isinstance(current, Repetition) and current.internal_max != current.min:
                varies.add(name)
            below = getattr(current, "children", None)
            pending.extend(below() if callable(below) else below or ())
            node = getattr(current, "node", None)
            if node is not None and not callable(below):
                pending.append(node)
    changed = True
    while changed:
        changed = False
        for name, found in children.items():
            if name not in varies and found & varies:
                varies.add(name)
                changed = True
    return varies


def _profile(tree: DerivationTree) -> tuple[set[tuple[str, str]], int]:
    """An output's grammar edges and its shape: the derivation with terminal values removed."""
    edges: set[tuple[str, str]] = set()
    parts = []
    pending: list[Any] = [(tree, None)]
    while pending:
        node, parent = pending.pop()
        if node is None:
            parts.append(")")
            continue
        if not node.symbol.is_non_terminal:
            parts.append("t")
            continue
        name = node.nonterminal.name()
        if parent is not None:
            edges.add((parent, name))
        parts.append("(" + name)
        pending.append((None, None))
        for child in reversed(node.children):
            pending.append((child, name))
    return edges, hash("".join(parts))


# Memory (MB) past which a portfolio drops Fandango's algorithm.
_MEMORY_MB = int(os.environ.get("TABLAO_MEMORY_MB", 6000))
# Seconds between two readings of the footprint.
_WEIGH_EVERY = 1.0


def _footprint_mb() -> int:
    """This process's memory footprint in MB: on macOS the kernel's own measure, compressed
    pages included (resident size leaves them out), else the resident size."""
    import sys

    try:
        if sys.platform == "darwin":
            import ctypes
            import ctypes.util

            lib = _footprint_mb.__dict__.get("lib")
            if lib is None:
                lib = ctypes.CDLL(ctypes.util.find_library("System"))
                lib.mach_task_self.restype = ctypes.c_uint
                _footprint_mb.lib = lib  # type: ignore[attr-defined]
            info = (ctypes.c_uint64 * 64)()
            count = ctypes.c_uint(128)
            if lib.task_info(lib.mach_task_self(), 22, info, ctypes.byref(count)) == 0:
                return int(info[18] >> 20)  # task_vm_info.phys_footprint
        with open("/proc/self/statm") as statm:
            page = cast(int, cast(Any, os).sysconf("SC_PAGE_SIZE"))  # not on Windows
            return int(statm.read().split()[1]) * page >> 20
    except Exception:
        return 0


# Least share of the time each source of a portfolio gets.
_MIN_SHARE = 0.1
# Exponent on each source's rate of new edges (higher favours the faster source more), and the
# time over which past progress fades, in seconds.
_SHARPNESS = 3.0
_HORIZON = 300.0
# Settings passed on to Fandango's genetic algorithm in a portfolio.
_GA_KEYS = {
    "max_nodes",
    "max_repetitions",
    "max_repetition_rate",
    "max_nodes_rate",
    "elitism_rate",
    "crossover_rate",
    "mutation_rate",
    "tournament_size",
    "destruction_rate",
    "diversity_k",
    "diversity_weight",
    "best_effort",
}

# The most time (seconds) a source's copies may have saved up.
_CREDIT_MAX = 60.0
# Runs of Fandango's algorithm that may end in a row, each on an error (an unparsable
# generator output) and without an output of its own, before it is given up.
_GENETIC_RESTARTS = 20
# Seconds of its own that Fandango's algorithm runs without its outputs bringing anything
# before a new population takes its place (`renew`), at least.
_RENEW_LEAST = 10.0
# What an output that repeats a shape is worth, as a share of one with a new shape. Where a
# new shape takes seconds (ICC, zlib, WOFF2) a copy with fresh values is hundreds of times
# cheaper and repeats flow; where it takes milliseconds the ratio stays above this and the
# outputs asked for are left to new shapes.
_REPEAT_WORTH = 0.02
# With a number of outputs asked for, an output that brings no new option or iteration
# count waits for those that do to go first, never more than these seconds.
_WAIT_MOST = 20.0
# With the outputs asked for made, the run goes on while this many of the last
# `_GAIN_WINDOW` outputs made brought something new, until it has made this many times
# the outputs that filled the number asked for (and `_WAIT_MOST` seconds at most).
_GAIN_NEED = 2
_GAIN_WINDOW = 100
_MADE_TIMES = 5
# A source that has put out nothing is waited for by a small request (`_ordered`) while it
# has run less than this many seconds: one that never puts out anything holds nothing up.
_WARM_SECONDS = 60.0
# How often a copy tries every move, whatever it has cost; tries after which a move's
# tally is halved, so that it follows the recent past.
_MOVE_RETRY = 0.05
_MOVE_MEMORY = 400
# New shapes that count as much as one new grammar edge when sources share the time.
_EDGE_WORTH = 1000.0
# New edges a source is taken to find, at most, in as long as it has run without one.
_BARREN_EDGES = 1.0

# Tree nodes the fitness cache of Fandango's algorithm may keep in a portfolio.
_EVALUATOR_NODES = 1_000_000
# Copies drawn from each valid output, and failed copies in a row before moving on.
_VARIANTS = 9
_VARIANT_MISSES = 5
# The longest field, in bytes, that `_recount` sets; the bytes it sets in a longer one or at
# random, the small numbers it sets them to, and the place values a new number adds up.
_RECOUNT_WIDTH = 24
_RECOUNT_DRAWS = 6
_RECOUNT_BYTES = 3
_SMALL_NUMBERS = (0, 1, 2, 3, 4, 5, 8, 16, 17, 32, 64, 128, 255)
_PLACE_VALUES = (1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, 4096)


def _field_text(node: DerivationTree) -> bytes | str:
    """What a field holds: its bits where it holds any (a field of four bits has no bytes
    of its own), else its bytes."""
    return node.to_bits() if node.contains_bits() else node.to_bytes()


def _count_value(old: bytes) -> bytes:
    """New bytes for a field a computed count is read from, as long as `old`.

    Counts are read from sizes, often split into the counts of blocks of 256, 16, 4 and 1
    bytes, and from products of small fields (a thumbnail's width times its height). Each
    count is wanted at none, one and several, so the field becomes a number with few set
    places: none, one to three, or one to three powers of two added up, divided by 1, 2 or
    3 for sizes read as a multiple of the field; in the byte order in which `old` is the
    smaller number. Otherwise one to `_RECOUNT_BYTES` of its bytes become small numbers.
    """
    width = len(old)
    pick = random.random()
    if width == 0:
        return old
    if pick < 0.4 or width > 8:
        out = bytearray(old)
        for at in random.sample(
            range(width), random.randint(1, min(width, _RECOUNT_BYTES))
        ):
            out[at] = random.choice(_SMALL_NUMBERS)
        return bytes(out)
    order = (
        "big"
        if int.from_bytes(old, "big") <= int.from_bytes(old, "little")
        else "little"
    )
    if pick < 0.5:
        number = 0
    elif pick < 0.6:
        number = random.randint(1, 3)
    else:
        number = sum(
            random.sample(_PLACE_VALUES, random.randint(1, 3))
        ) // random.choice((1, 1, 2, 3))
    return cast(bytes, min(number, 256**width - 1).to_bytes(width, order))


def _quiet_evaluation_errors() -> None:
    """Report each distinct constraint evaluation error once.

    Tablao evaluates constraints on trees whose fields are still being set, where a
    specification's helper fails routinely (an index past a chunk not yet drawn). Fandango
    prints every failure with its notes, which took most of the sampling time on PNG.
    """
    from fandango import logger
    from fandango.constraints import comparison, expression, soft

    original = logger.print_exception
    if getattr(original, "tablao_quiet", False):
        return
    reported: set[Any] = set()

    def once(error: Exception, exception_note: str | None = None) -> None:
        key = (type(error).__name__, str(error), exception_note)
        if key in reported:
            if logger.raise_on_logged_exceptions():
                raise error
            return
        reported.add(key)
        original(error, exception_note)

    once.tablao_quiet = True  # type: ignore[attr-defined]
    for module in (comparison, expression, soft):
        cast(Any, module).print_exception = once


class _EmptyCounts:
    """The computed counts of repetitions that have no element in a tree.

    Fandango finds a repetition in a tree through its elements, so its check of a computed
    count passes where the repetition has none, whatever the count says: a record that
    announces three octets and holds none meets every constraint and does not parse. This
    check covers the rules that are one sequence with such a repetition in it
    (`repetition.count_slots`). In every node of such a rule where the repetition has no
    element, its count must allow none.
    """

    def __init__(self, grammar: Grammar) -> None:
        self.cache: dict[Any, Any] = {}
        self.slots = count_slots(grammar)

    def format_as_spec(self) -> str:
        return ""

    def check(self, tree: DerivationTree) -> bool:
        for node, at, item in empty_slots(tree, self.slots):
            if at > len(node.children):
                return False
            least, _ = slot_bound(node, at, item)
            if least > 0:
                return False
        return True


def _subtrees(tree: DerivationTree) -> Iterator[DerivationTree]:
    stack = [tree]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(node.children)


def _count(tree: DerivationTree) -> int:
    return sum(1 for _ in _subtrees(tree))


def _below(node: DerivationTree, other: DerivationTree) -> bool:
    parent = node.parent
    while parent is not None:
        if parent is other:
            return True
        parent = parent.parent
    return False


def _meets(constraint: Constraint | _EmptyCounts, tree: DerivationTree) -> bool:
    # Trees are changed in place while they are built, so a fitness cached under a tree's
    # hash may belong to an earlier state of it: the final check does not use the cache.
    getattr(constraint, "clear_cache", constraint.cache.clear)()
    try:
        return bool(constraint.check(tree)) and _holds_in_place(constraint, tree)
    except Exception:
        return False


# Functions whose result depends on their arguments' values alone.
_PURE_CALLS = frozenset(
    {
        "abs",
        "all",
        "any",
        "bin",
        "bool",
        "bytearray",
        "bytes",
        "chr",
        "dict",
        "divmod",
        "enumerate",
        "filter",
        "float",
        "frozenset",
        "hex",
        "int",
        "isinstance",
        "len",
        "list",
        "map",
        "max",
        "min",
        "oct",
        "ord",
        "pow",
        "range",
        "repr",
        "reversed",
        "round",
        "set",
        "sorted",
        "str",
        "sum",
        "tuple",
        "zip",
    }
)
# Attributes through which a statement reads where a node stands.
_PLACE_ATTRIBUTES = frozenset({"parent", "children", "sources", "get_root", "get_path"})
_READS_PLACE: dict[int, bool] = {}


def _reads_place(constraint: ForallConstraint) -> bool:
    """Whether the statement of a quantified constraint can depend on where the bound node
    stands: it calls a function of the specification (which may read the node's parent or
    siblings), reads such an attribute itself, or cannot be read here."""
    known = _READS_PLACE.get(id(constraint))
    if known is None:
        import ast

        try:
            text = re.sub(r"<[^<>\s]+>", "x", constraint.statement.format_as_spec())
            known = any(
                (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id not in _PURE_CALLS
                )
                or (isinstance(node, ast.Attribute) and node.attr in _PLACE_ATTRIBUTES)
                for node in ast.walk(ast.parse(text.strip(), mode="eval"))
            )
        except Exception:
            known = True
        _READS_PLACE[id(constraint)] = known
    return known


def _holds_in_place(
    constraint: Constraint | _EmptyCounts, tree: DerivationTree
) -> bool:
    """Whether a quantified constraint that passed Fandango's check holds for every node
    it ranges over, each in its own place.

    Fandango caches a statement's result under the content of the bound node. Two equal
    fields in different places then share one result, and a function that reads a field's
    surroundings (the length of the segment it is in, its position among its siblings) is
    evaluated for the first of them only: a wrong length passes when a segment elsewhere
    has that length. Here every node whose content repeats an earlier one's is evaluated
    again, with empty caches.
    """
    if not isinstance(constraint, ForallConstraint) or not _reads_place(constraint):
        return True
    seen: set[int] = set()
    for container in constraint.search.quantify(tree, {}):
        instance = container.evaluate()
        try:
            content = hash(instance)
        except TypeError:
            content = None
        if content is not None and content not in seen:
            seen.add(content)  # the check evaluated this one itself
            continue
        constraint.clear_cache()
        if not constraint.fitness_over(tree, [instance], {}, {}).success:
            return False
    return True
