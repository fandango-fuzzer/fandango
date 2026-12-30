"""
Execute a class's GenerationPlan to emit inputs.

For each output the producer fuzzes a skeleton tree from the class's grammar, then walks the
plan's fields in dependency order and lets each field's resolver fill it. Derived and
reference fields read already-resolved upstream values, so the result is valid by construction
except for residual constraints, which a search satisfies afterwards. Collection shapes
(uniqueness, per-element derivations) use `CollectionResolver.apply`, which changes several
occurrences of a field at once.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable
from typing import Any, cast

from fandango.constraints.constraint import Constraint
from fandango.constraints.repetition_bounds import RepetitionBoundsConstraint
from fandango.evolution.algorithm.tablao.caches import shrink_caches
from fandango.evolution.algorithm.tablao.classifier import FieldClass, FieldKind
from fandango.evolution.algorithm.tablao.generators import (
    generator_symbols,
    refresh_generators,
)
from fandango.evolution.algorithm.tablao.lift import with_helpers
from fandango.evolution.algorithm.tablao.plan import GenerationPlan
from fandango.evolution.algorithm.tablao.repairs import Repair, is_value, repair_of
from fandango.evolution.algorithm.tablao.repetition import (
    count_slots,
    empty_slots,
    repetitions_present,
    slot_bound,
)
from fandango.evolution.algorithm.tablao.reread import reread
from fandango.evolution.algorithm.tablao.resolvers.base import (
    CollectionResolver,
    GenerationContext,
    Resolver,
)
from fandango.evolution.algorithm.tablao.resolvers.cardinality import LengthResolver
from fandango.evolution.algorithm.tablao.resolvers.construct import Constructor, Tally
from fandango.evolution.algorithm.tablao.resolvers.derived import DerivedResolver
from fandango.evolution.algorithm.tablao.resolvers.domain import DomainResolver
from fandango.evolution.algorithm.tablao.resolvers.local import (
    LocalSearchSolver,
    _expired,
)
from fandango.evolution.algorithm.tablao.resolvers.residual import ResidualSolver
from fandango.evolution.algorithm.tablao.resolvers.select import resolver_for
from fandango.language.grammar import nodes
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.node import Node
from fandango.language.grammar.nodes.repetition import Repetition
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.tree import DerivationTree

# Node budget for `grammar.fuzz`. The library default (50) is small enough that a grammar with
# nested repetitions always collapses to its minimal structure (`Repetition.fuzz` stops at the
# minimum count once the element's distance to completion exceeds the remaining budget), so the
# producer fuzzes with a larger budget, varied per output so that skeletons span sizes.
_FUZZ_MIN_NODES = 64
_FUZZ_MAX_NODES = 400
# The budget also grows with the size of the smallest derivation: a fixed budget below it (a
# PAX archive takes 341 nodes at least) leaves no node for any choice, so every choice after the first structure takes its cheapest alternative (a PAX
# member's USTAR member is always a directory or FIFO). Between these multiples of the smallest
# size, each later choice still has room for its larger alternatives.
_FUZZ_MIN_SCALE = 1.5
_FUZZ_MAX_SCALE = 4.0


def fuzz_budget(minimum: float = 0.0) -> int:
    """A per-output `max_nodes` budget for `grammar.fuzz` of a derivation whose smallest tree
    takes `minimum` nodes (`minimal_size`)."""
    budget = random.randint(_FUZZ_MIN_NODES, _FUZZ_MAX_NODES)
    if minimum > 0 and math.isfinite(minimum):
        budget += int(minimum * random.uniform(_FUZZ_MIN_SCALE, _FUZZ_MAX_SCALE))
    return budget


def minimal_size(node: Node | None) -> float:
    """The nodes of the smallest derivation of a grammar node (its distance to completion), or
    0 if the grammar does not know it."""
    size = getattr(node, "distance_to_completion", 0.0)
    return size if isinstance(size, (int, float)) and math.isfinite(size) else 0.0


def turn_values(turn: int, sizes: list[int], offset: int = 0) -> list[int]:
    """The value each enumeration of `sizes` values takes at a class's `turn`
    (`Producer.value_turns`). Each takes each of its k values once in every k turns, and every
    enumeration after the first shifts its order by one whenever those before it have taken all
    their joint values, so that the joint values come in turn as well: with one counter for all,
    two enumerations of two values each move in step and never take two of their four joint
    values.

    The enumerations after the first count from `offset`, the class's rank in a round, so the
    classes of one round take different values of them: without it every class's first input
    took the first value of each (a flag was off in every input of the first round). The first counts from 0 in every class, so each class's first inputs still take its
    values in order (WAVE's channel count)."""
    if offset and len(sizes) > 1:
        return turn_values(turn, sizes[:1]) + turn_values(turn + offset, sizes)[1:]
    values: list[int] = []
    period = 0  # the turns in which the enumerations so far take all their joint values
    for size in sizes:
        if not period:
            values.append(turn % size)
            period = size
            continue
        block = math.lcm(size, period)
        values.append((turn + turn // block) % size)
        period = block * size
    return values


class Producer:
    """Executes one class's GenerationPlan to emit derivation trees: fuzz a skeleton, then
    resolve the plan's fields in order. The resolvers do the per-field work."""

    def __init__(
        self,
        grammar: Grammar,
        plan: GenerationPlan,
        *,
        start_symbol: str = "<start>",
        local_search: bool = False,
        count_weights: bool = False,
        requirement: Callable[[DerivationTree], bool] | None = None,
        search_steps: int | None = None,
        whole: Grammar | None = None,
    ) -> None:
        """Initialize the producer.

        Args:
            grammar: The spec grammar.
            plan: The class's compiled generation plan.
            start_symbol: The grammar start symbol.
            local_search: Satisfy residual constraints by local search (`resolvers/local.py`)
                instead of `ResidualSolver`'s re-fuzzing, and recompute the derived and
                reference fields after it.
            count_weights: Build a field of constrained length from an alternative chosen in
                proportion to the strings of that length it derives (`counting.py`) instead
                of uniformly.
            requirement: Whether a tree is a member of the class beyond its grammar and mode
                (a class of a repeated choice, `inference.repeated_symbols`); a tree that is not
                is drawn again, at most `_REQUIREMENT_TRIES` times. Its `first`, if any, lists
                the repeated choices whose first occurrence the skeleton is given, each with
                the index of the class's alternative, and its `within` the tests of that
                occurrence's optional parts; its `presences` are the presence categories whose
                level is grafted into the skeleton (`inference.Presence`).
            whole: The specification's grammar, where `grammar` is one class's: a draw that a
                repair constraint moves to another class is given up at once (`_repair`).
        """
        # Inference writes a choice between helpers of one literal each as a choice between
        # the literals; a tree is drawn, and a value parsed, with the helpers in their place.
        grammar = with_helpers(grammar)
        self._count_weights = count_weights
        self._requirement = requirement
        # Enumerations that take their values in turn (`value_turns`), the turn, and the class's
        # rank in a round (`turn_values`).
        self.value_turns: tuple[NonTerminal, ...] = ()
        self.turn = 0
        self.turn_offset = 0
        # Blocked categories that take turns after the class's own draw (`base_turns`), those
        # the latest draw applied, and per category the outputs whose turn missed a constraint.
        self.base_turns: tuple[tuple[Any, ...], ...] = ()
        self._applied: list[tuple[Any, ...]] = []
        self._missed: dict[tuple[Any, ...], int] = {}
        self.fruitless = 0
        # Per field drawn by rejection: rounds without a value in a row, rounds with one.
        self._rejections: dict[str, list[int]] = {}
        # What changes the fields that state a length no value has (`_make_room`).
        self._rooms: dict[str, tuple[Constructor, Tally]] = {}
        self._grammar = grammar
        self._plan = plan
        self._start = NonTerminal(start_symbol)
        self._repetition_bounds = repetition_bounds(grammar)
        # The constraints of a plan are inference's own (folded, lifted): each comes with
        # Fandango's cache of 10,000 fitnesses, every failed one keeping a candidate alive.
        shrink_caches(
            [
                plan.constraints,
                self._repetition_bounds,
                [
                    field_class.constraints
                    for field_class in plan.field_classes.values()
                ],
            ]
        )
        # Where a computed count's elements stand when the repetition has none, and the
        # counts whose field no draw could make fit (`_fit_counts`).
        self._count_slots = count_slots(grammar)
        self._unfit: dict[int, int] = {}
        self._minimum = minimal_size(grammar.rules.get(self._start))
        # Generator (`:=`) outputs are refreshed from their resolved sources after the field
        # pass; the DERIVED/REFERENCE fields reading them (length/CRC) are then recomputed.
        self._generator_symbols = generator_symbols(grammar)
        # The per-element derivations are recomputed too: a checksum of each repeated chunk
        # over a generator's output (PNG's compressed text) is otherwise computed before the
        # output is refreshed.
        recomputed = (FieldKind.DERIVED, FieldKind.REFERENCE, FieldKind.ELEMENT_DERIVE)
        self._post_generator_fields = tuple(
            f for f in plan.order if plan.field_classes[f].kind in recomputed
        )
        self._whole = whole
        # The fields a function repairs (`repairs.py`).
        self._repairs: dict[str, Repair] = {}
        for name in plan.order:
            field_class = plan.field_classes[name]
            if field_class.kind is FieldKind.DERIVED:
                repair = repair_of(field_class.constraints[0])
                if repair is not None and not repair.quantified:
                    self._repairs[name] = repair
        self._has_residual = bool(plan.residual_fields)
        if self._has_residual:
            residual_constraints: list[Constraint] = []
            seen: set[int] = set()
            for fc in plan.field_classes.values():
                if fc.kind is FieldKind.RESIDUAL:
                    for c in fc.constraints:
                        if id(c) not in seen:
                            seen.add(id(c))
                            residual_constraints.append(c)
            if local_search:
                # `search_steps` caps the search (inference probes classes with a short one).
                self._residual_solver: ResidualSolver | None = LocalSearchSolver(
                    grammar,
                    plan,
                    tuple(residual_constraints),
                    **({} if search_steps is None else {"max_steps": search_steps}),
                )
                if self._repetition_bounds:
                    self._residual_solver.after_restart = self._settle_counts
            else:
                self._residual_solver = ResidualSolver(
                    grammar,
                    plan.residual_fields,
                    tuple(residual_constraints),
                    **({} if search_steps is None else {"max_steps": search_steps}),
                )
        else:
            self._residual_solver = None
        self._local_search = local_search
        # With local search, the domain constraints are checked again on the finished
        # tree: a field resolved early (a whole message whose map keys must differ) can be
        # changed by the fields resolved after it, and rejection sampling may find no value.
        # So are the length bounds: a bound that a free field decides can admit no length the
        # field's grammar derives (a compressed stream of at least one byte, where the
        # attributes drawn say directory, bound 0).
        self._domain_constraints: tuple[Constraint, ...] = (
            tuple(
                c
                for f in plan.order
                if plan.field_classes[f].kind
                in (FieldKind.DOMAIN, FieldKind.CARDINALITY)
                for c in plan.field_classes[f].constraints
            )
            if local_search
            else ()
        )

    def produce_one(self) -> DerivationTree:
        """Produce one derivation tree with the plan's fields resolved. Under a requirement,
        the first tree that meets it, or the last one drawn, marked `unsolved`.

        A blocked category whose turns gave `_BLOCKED_PATIENCE` trees that miss a constraint
        leaves the class's turns (`base_turns`): its value then stays to chance, as without the
        turns, instead of costing every later turn a failed search (XML's attribute and
        tag-end choices, which its well-formedness constraints tie together)."""
        tree = self._produce_required()
        solver = self._residual_solver
        if isinstance(solver, LocalSearchSolver) and not solver.moves:
            # Fresh draws in the place of the search's moves (`LocalSearchSolver.moves`):
            # each is repaired as a first draw is, and the first that holds is taken.
            draws = 1
            while (
                getattr(tree, "unsolved", False) and draws < _REDRAWS and not _expired()
            ):
                tree = self._produce_required()
                draws += 1
            solver.note(not getattr(tree, "unsolved", False))
            # Draws in a row that all missed a constraint (`_Class.exhausted`).
            self.fruitless = (
                self.fruitless + draws if getattr(tree, "unsolved", False) else 0
            )
        if self._applied and getattr(tree, "unsolved", False):
            for turn in self._applied:
                self._missed[turn] = self._missed.get(turn, 0) + 1
            self.base_turns = tuple(
                turn
                for turn in self.base_turns
                if self._missed.get(turn, 0) < _BLOCKED_PATIENCE
            )
        return tree

    def _produce_required(self) -> DerivationTree:
        if self._requirement is None:
            return self._produce()
        for _ in range(_REQUIREMENT_TRIES):
            tree = self._produce()
            if self._requirement(tree):
                return tree
        cast(Any, tree).unsolved = True
        return tree

    def _mix(
        self, skeleton: DerivationTree, mixture: tuple[Any, ...]
    ) -> DerivationTree:
        """The mixed class of a family category (`inference._requirement`): in a skeleton
        whose members present all take one alternative, one of them, chosen at random, is
        drawn again with another alternative."""
        from fandango.evolution.algorithm.tablao.inference import _alternative_index

        found = [
            (NonTerminal(name), alternatives, node)
            for name, alternatives in mixture
            for node in skeleton.find_all_nodes(
                NonTerminal(name), exclude_read_only=False
            )
        ]
        kinds = {
            _alternative_index(alternatives, node) for _s, alternatives, node in found
        }
        if len(found) < 2 or len(kinds) != 1 or None in kinds:
            return skeleton
        symbol, alternatives, node = random.choice(found)
        index = random.choice([i for i in range(len(alternatives)) if i not in kinds])
        rule = cast(Alternative, self._grammar.rules[symbol])
        alternative = rule.alternatives[index]
        occurrence = DerivationTree(symbol)
        alternative.fuzz(
            occurrence, self._grammar, fuzz_budget(minimal_size(alternative))
        )
        return skeleton.replace(self._grammar, node, occurrence)

    def _produce(self) -> DerivationTree:
        skeleton = self._grammar.fuzz(self._start, max_nodes=fuzz_budget(self._minimum))
        presences = getattr(self._requirement, "presences", ())
        for presence in presences:
            # The class of a presence category: a skeleton without its level gets one grafted.
            skeleton = presence.graft(skeleton, self._grammar)
        for symbol, index in getattr(self._requirement, "first", ()):
            # The class of a repeated choice: its first occurrence takes the class's alternative,
            # fuzzed with the whole grammar, so that occurrences nested in it (a recursive
            # choice) can still end.
            nodes = skeleton.find_all_nodes(symbol, exclude_read_only=False)
            if nodes:
                # The class's optional parts of the occurrence (absent or present) are drawn
                # again until they hold.
                checks = getattr(self._requirement, "within", {}).get(symbol, ())
                rule = cast(Alternative, self._grammar.rules[symbol])
                alternative = rule.alternatives[index]
                for _ in range(_PART_TRIES):
                    occurrence = DerivationTree(symbol)
                    alternative.fuzz(
                        occurrence,
                        self._grammar,
                        fuzz_budget(minimal_size(alternative)),
                    )
                    if all(check(occurrence) for check in checks):
                        break
                skeleton = skeleton.replace(self._grammar, nodes[0], occurrence)
                for presence in presences:
                    skeleton = presence.graft(skeleton, self._grammar)
        sizes = [
            len(cast(Alternative, self._grammar.rules[symbol]).alternatives)
            for symbol in self.value_turns
        ]
        values = turn_values(self.turn, sizes, self.turn_offset)
        for symbol, value in zip(self.value_turns, values, strict=False):
            # An enumeration the class leaves free takes its next value (`value_turns`).
            nodes = skeleton.find_all_nodes(symbol, exclude_read_only=False)
            if nodes:
                occurrence = DerivationTree(symbol)
                rule = cast(Alternative, self._grammar.rules[symbol])
                rule.alternatives[value].fuzz(occurrence, self._grammar, fuzz_budget())
                skeleton = skeleton.replace(self._grammar, nodes[0], occurrence)
        # The blocked categories count after the enumerations on the same counter, without the
        # round's offset, so that their joint values come in turn and every class's first input
        # is its own draw (value 0).
        blocked = turn_values(self.turn, sizes + [turn[3] for turn in self.base_turns])
        self._applied = []
        for turn, value in zip(self.base_turns, blocked[len(sizes) :], strict=False):
            # A blocked category takes its turn (`base_turns`).
            kind, members, base, _size = turn
            if value == 0:
                continue
            nodes = [
                node
                for member in members
                for node in skeleton.find_all_nodes(member, exclude_read_only=False)
            ]
            if not nodes:
                continue
            self._applied.append(turn)
            picks = (
                [(nodes[0], value - 1)]
                if kind == "once"
                else [(n, base) for n in nodes]
            )
            replacements = []
            for node, index in picks:
                occurrence = DerivationTree(node.symbol)
                rule = cast(Alternative, self._grammar.rules[node.nonterminal])
                rule.alternatives[index].fuzz(occurrence, self._grammar, fuzz_budget())
                replacements.append((node, occurrence))
            skeleton = skeleton.replace_multiple(self._grammar, replacements)
        for mixture in getattr(self._requirement, "mixtures", ()):
            # After the value turns, which may give a family's members one alternative again.
            skeleton = self._mix(skeleton, mixture)
        return self._complete(skeleton)

    def mend(self, tree: DerivationTree) -> DerivationTree:
        """Bring `tree` back to validity after one of its parts was replaced (a graft, see
        `TablaoAlgorithm`), changing it in place where it can.

        The tree met every constraint before the replacement, so a field whose constraints
        still hold keeps its value; the others are resolved as in a new draw, then counts,
        generator outputs and derived fields are settled and the residual search repairs
        what is left. The result is marked `unsolved` like a draw that misses a constraint.
        """
        return self._complete(tree, keep=True)

    def _complete(self, skeleton: DerivationTree, keep: bool = False) -> DerivationTree:
        """Resolve the plan's fields on `skeleton`; with `keep`, only those whose
        constraints do not hold on it already."""
        ctx = GenerationContext(
            self._grammar,
            skeleton,
            live_sources=self._plan.live_sources,
        )
        failed = aligned = False
        for field in self._plan.order:
            field_class = self._plan.field_classes[field]
            if (
                keep
                and field_class.kind is not FieldKind.RESIDUAL
                and (
                    all(_holds(c, ctx.tree) for c in field_class.constraints)
                    or self._too_large_to_draw(ctx, field, field_class)
                )
            ):
                current = ctx.value_of(field)
                if current is not None:
                    ctx.record(field, current)
                continue
            if field in self._repairs:
                repaired = self._repair(ctx, field)
                if repaired is None:
                    cast(Any, ctx.tree).unsolved = True
                    cast(Any, ctx.tree).moved = True
                    return ctx.tree
                failed = failed or not repaired
                continue
            resolver = self._resolver_for(field_class)
            if isinstance(resolver, (DerivedResolver, LengthResolver)):
                aligned = resolver.align(ctx, field) or aligned
            if isinstance(resolver, CollectionResolver):
                resolver.apply(ctx, field)
                if isinstance(resolver, LengthResolver) and resolver.unfit:
                    aligned = self._make_room(ctx, field_class) or aligned
                continue
            try:
                value = resolver.value(ctx, field)
            except ArithmeticError:
                # The specification computes the field by dividing by a value this tree makes
                # zero (a widened WAVE's bit depth of 0): the tree misses that constraint, as
                # after a failed search, instead of ending the run.
                value, failed = None, True
            if value is None:
                current = ctx.value_of(field)
                if current is not None:
                    ctx.record(field, current)
            else:
                try:
                    ctx.set_field(field, value)
                except ValueError:
                    # The computed value does not fit the field yet (a checksum helper that
                    # returns b'' while the stream it reads is still invalid): the tree misses
                    # that constraint, and the residual search may still repair it.
                    failed = True
        if aligned:
            # The fields computed from the sources that changed.
            self._resolve_post_generator(ctx)
        refresh_generators(
            self._grammar,
            ctx,
            self._generator_symbols,
            lambda: self._resolve_post_generator(ctx),
        )
        self._settle_counts(ctx)
        solved = True
        if self._residual_solver is not None:
            solved = self._residual_solver.solve(ctx)
            if self._local_search:
                self._after_search(ctx)
            # A count repaired now can be one a residual field is computed with: the header
            # of an Ogg page states how many lacing values follow it, so the header the
            # search has just set changes that count, the repair adds or drops values, and
            # the header's checksum is stale. The field's own suggestion sets it again and
            # the counts are settled again, in turn until both hold.
            for round_ in range(_RESTORE_ROUNDS + 1):
                if not self._settle_counts(ctx) or not solved:
                    break
                if round_ == _RESTORE_ROUNDS:
                    solved = self._residual_solver.holds(ctx.tree)
                    break
                solved = self._residual_solver.restore(ctx)
                if self._local_search:
                    self._after_search(ctx)
        # A field whose value did not fit before the counts were settled (a checksum of a
        # stream that was not yet valid) has been computed again since.
        if failed and all(_holds(c, ctx.tree) for c in self._plan.constraints):
            failed = False
        # A tree whose residual search failed, or that misses a domain constraint, carries
        # the mark, so that a candidate selection can prefer the others.
        if failed or (
            self._local_search
            and not (
                solved and all(_holds(c, ctx.tree) for c in self._domain_constraints)
            )
        ):
            cast(Any, ctx.tree).unsolved = True
        return ctx.tree

    def _make_room(self, ctx: GenerationContext, field_class: FieldClass) -> bool:
        """Change the fields that state the length of a field which cannot have it (one byte
        states 200, and the data takes 30 bytes at most); True if one was changed."""
        field = field_class.field
        classes = self._plan.field_classes
        sources = {
            source
            for bound in field_class.length_bounds
            for source in bound.sources
            if source in classes
            and classes[source].kind in (FieldKind.FREE, FieldKind.DOMAIN)
        }
        if not sources:
            return False
        room = self._rooms.get(field)
        if room is None:
            constraints = tuple(
                {
                    id(c): c
                    for c in (
                        *(bound.constraint for bound in field_class.length_bounds),
                        *(c for s in sorted(sources) for c in classes[s].constraints),
                    )
                }.values()
            )
            room = self._rooms[field] = (
                Constructor(
                    constraints,
                    lambda name: name == field or name in sources,
                    lambda _name: constraints,
                ),
                {},
            )
        constructor, tally = room
        before = ctx.tree
        constructor.construct(ctx, _expired, tally)
        if ctx.tree is before:
            return False
        for source in sources:
            ctx.forget(source)
            value = ctx.value_of(source)
            if value is not None:
                ctx.record(source, value)
        return True

    def _repair(
        self, ctx: GenerationContext, field: str, moves: bool = True
    ) -> bool | None:
        """Apply the function of a repair constraint to `field` until it returns the field as
        it is. Returns whether it did, or (with `moves`) None if the repaired field is one of
        another class: the function overrules a choice of this class, and more work on the
        draw is lost."""
        repair = self._repairs[field]
        for _ in range(_REPAIR_ROUNDS):
            nodes = ctx.nodes_of(field)
            if not nodes:
                return True
            try:
                value = repair.apply(nodes[0])
                if all(is_value(node, value) for node in nodes):
                    current = ctx.value_of(field)
                    if current is not None:
                        ctx.record(field, current)
                    return True
            except Exception:
                return False
            tree, certain = reread(self._grammar, nodes[0], value)
            if tree is None and certain:
                if not moves or self._whole is None:
                    return False
                elsewhere, certain = reread(self._whole, nodes[0], value)
                if elsewhere is not None:
                    return None
                if certain:
                    return False
            try:
                ctx.set_field(field, value if tree is None else tree)
            except ValueError:
                if (
                    moves
                    and self._whole is not None
                    and self._whole.parse(value, start=field) is not None
                ):
                    return None
                return False
        return False

    def _settle_counts(self, ctx: GenerationContext, rounds: int = 4) -> bool:
        """Repair the computed counts and update the fields derived from them, in turn: a
        count may itself be derived (a block count from a captured length), so each can
        undo the other until both hold. Returns whether a count was repaired."""
        changed = False
        for _ in range(rounds):
            if not self._repetition_bounds or not self._repair_counts(ctx):
                break
            changed = True
            # Lengths, offsets and checksums read the repetitions whose counts changed.
            self._after_search(ctx)
        return changed

    def _repair_counts(self, ctx: GenerationContext, rounds: int = 4) -> bool:
        """Meet the computed repetition counts (`<blk>{f(<n>)}`) of a draw whose fields are
        resolved, by the insertions and deletions each count constraint suggests (as
        Fandango's own population repair does). These constraints read no field a resolver
        could set, so no plan covers them. Returns whether the tree changed."""
        changed = False
        for _ in range(rounds):
            progressed = False
            # Which repetitions have elements in the tree and where one has none, for all
            # the counts in one pass; read again after a repair, which changes the tree.
            index = None
            for constraint in self._repetition_bounds:
                if index is None:
                    empties: dict[int, list[Any]] = {}
                    for slot in empty_slots(ctx.tree, self._count_slots):
                        empties.setdefault(id(slot[2].bounds_constraint), []).append(
                            slot
                        )
                    index = (repetitions_present(ctx.tree), empties)
                unfilled = index[1].get(id(constraint))
                has_elements = constraint.repetition_id in index[0]
                if not unfilled and not has_elements:
                    continue  # no element and no place for one: nothing to count
                # The draw changed trees in place, so a fitness cached under a tree's hash
                # may belong to an earlier state of it.
                constraint.cache.clear()
                # Fandango sees a repetition through its elements: one without any is
                # filled here.
                if unfilled and self._fit_counts(
                    ctx, constraint, empty=True, slots=unfilled
                ):
                    progressed = changed = has_elements = True
                    index = None
                if not has_elements:
                    continue
                try:
                    fitness = constraint.fitness(ctx.tree)
                    if fitness.success or fitness.suggestion is None:
                        continue
                    # The field holding the count is already set, so a count of 0 deletes
                    # every element (Fandango allows it once the other constraints hold).
                    fitness.suggestion.rec_set_allow_repetition_full_delete(True)
                    replacements = fitness.suggestion.get_replacements(
                        ctx.tree, self._grammar
                    )
                except Exception:
                    continue
                # A count read from a random field can ask for millions of elements; on PDF
                # one such repair took the process from 5 to 9 GB. The draw then fails.
                if (
                    replacements
                    and sum(r.size() for _t, r in replacements) > _MAX_REPAIR_NODES
                ):
                    continue
                if replacements:
                    for _target, replacement in replacements:
                        self._writable(replacement)
                    ctx.tree = ctx.tree.replace_multiple(self._grammar, replacements)
                    progressed = changed = True
                    index = None
                elif self._fit_counts(ctx, constraint, empty=False):
                    # Fandango's repair refused: the counts ask for more than a tree holds.
                    progressed = changed = True
                    index = None
            if not progressed:
                break
        return changed

    def _fit_counts(
        self,
        ctx: GenerationContext,
        constraint: RepetitionBoundsConstraint,
        empty: bool,
        slots: list[Any] | None = None,
    ) -> bool:
        """Meet the computed counts that Fandango's repair leaves as they are.

        Fandango draws a few elements for a repetition with a computed count (`<byte>{f(<len>)}`)
        and then inserts or deletes elements until the count holds. That leaves two cases.
        A repetition drawn with no element is not found in the tree, so it is neither checked
        nor repaired: with `empty`, it is filled here to its count. And a count that asks for
        more elements than a tree may hold (`nodes.MAX_SAFE_NODES`; a count read from two
        random bytes asks for 32,768 on average) is refused: the field the count is read from
        is then drawn again, if no constraint decides it, until its count fits the nodes the
        tree has left. Without `empty` only the second case is looked at, for the repetitions
        that have elements. `slots` are the places without an element where the caller has
        found them already (`empty_slots`). Returns whether the tree changed.
        """
        tree = ctx.tree
        room = float(nodes.MAX_SAFE_NODES - tree.size())
        per = max(1.0, float(constraint.repetition_node.node.distance_to_completion))
        fills: list[tuple[DerivationTree, int, Repetition, int, int]] = []
        # Counts that do not fit: (field read, elements present, node below which it must not lie).
        large: list[tuple[DerivationTree | None, int, DerivationTree]] = []
        if empty:
            found: Any = (
                slots if slots is not None else empty_slots(tree, self._count_slots)
            )
            for holder, at, item in found:
                if item.bounds_constraint is not constraint or at > len(
                    holder.children
                ):
                    continue
                if holder.read_only:
                    continue
                try:
                    least, source = slot_bound(holder, at, item)
                    most, other = slot_bound(holder, at, item, upper=True)
                except Exception:
                    continue
                if least <= 0:
                    continue
                if least * per <= room:
                    fills.append((holder, at, item, least, most))
                    room -= least * per
                elif source is None or other is None or source is other:
                    large.append((source if source is not None else other, 0, holder))
        else:
            try:
                groups = constraint.group_by_repetition_id(
                    tree.find_by_origin(constraint.repetition_id)
                )
            except Exception:
                groups = {}
            for rounds in groups.values():
                first = rounds[min(rounds)][0]
                if first.parent is None or first.parent.read_only:
                    continue
                try:
                    least, source = constraint.min(first, context_includes_end=False)
                    _most, other = constraint.max(first, context_includes_end=False)
                except Exception:
                    continue
                missing = least - len(rounds)
                if missing <= 0:
                    continue
                if missing * per <= room:
                    room -= missing * per  # Fandango's repair inserts them
                elif source is None or other is None or source is other:
                    large.append(
                        (
                            source if source is not None else other,
                            len(rounds),
                            first.parent,
                        )
                    )
        replacements: list[tuple[DerivationTree, DerivationTree]] = []
        for holder, at, item, least, most in fills:
            goal = random.randint(least, max(least, min(most, least + int(room / per))))
            room -= (goal - least) * per
            filled = holder.deepcopy(
                copy_children=True, copy_parent=False, copy_params=False
            )
            elements = DerivationTree(holder.symbol)
            try:
                item.fuzz(elements, self._grammar, override_iterations_to_perform=goal)
            except Exception:
                continue
            filled.set_children(
                filled.children[:at] + elements.children + filled.children[at:]
            )
            replacements.append((holder, filled))
        if large and self._unfit.get(id(constraint), 0) < _SOURCE_PATIENCE:
            share = max(0.0, room) / len(large)
            found = False
            for source, present, holder in large[:_SOURCE_FIELDS]:
                if source is None:
                    continue
                fresh = self._redrawn(constraint, source, present, holder, per, share)
                if fresh is not None and not any(
                    _within(source, target) or _within(target, source)
                    for target, _new in replacements
                ):
                    replacements.append((source, fresh))
                    found = True
            # A count that no draw of its field makes fit is left alone after a few tries.
            self._unfit[id(constraint)] = (
                0 if found else self._unfit.get(id(constraint), 0) + 1
            )
        if not replacements:
            return False
        ctx.tree = ctx.tree.replace_multiple(self._grammar, replacements)
        return True

    def _redrawn(
        self,
        constraint: RepetitionBoundsConstraint,
        source: DerivationTree,
        present: int,
        holder: DerivationTree,
        per: float,
        share: float,
    ) -> DerivationTree | None:
        """A new draw of `source`, the field a computed count is read from, with which the
        count needs at most `share` more nodes than the `present` elements take; None if the
        field is not free to draw or no draw fits."""
        symbol = source.symbol
        if (
            source.read_only
            or not isinstance(symbol, NonTerminal)
            or _within(holder, source)
        ):
            return None  # a count read from the repetition's own node is not a field's value
        stack = [source]
        while stack:
            node = stack.pop()
            if isinstance(node.symbol, NonTerminal):
                if self._plan.kind_of(
                    node.symbol.name()
                ) is not FieldKind.FREE or self._grammar.is_use_generator(node):
                    return None
                stack.extend(node.children)
        for _ in range(_SOURCE_DRAWS):
            try:
                fresh = self._grammar.fuzz(symbol, max_nodes=fuzz_budget())
                least = _count_with(constraint, constraint.expr_data_min, fresh)
                most = _count_with(constraint, constraint.expr_data_max, fresh)
            except Exception:
                return None
            if 0 <= least <= most and (least - present) * per <= share:
                return fresh
        return None

    def _too_large_to_draw(
        self, ctx: GenerationContext, field: str, field_class: FieldClass
    ) -> bool:
        """Whether a repair leaves a field that is drawn at random until its constraints
        hold (`DomainResolver`) as it is: one that spans much of the tree. Drawing all of an
        ICC profile again until its sizes agree finds nothing, and took a third of a
        repair; its constraint reads counts and offsets that are settled after the fields."""
        if field_class.kind not in (FieldKind.DOMAIN, FieldKind.CARDINALITY):
            return False
        node = ctx.node_of(field)
        return node is not None and node.size() > _MEND_NODES

    def _writable(self, tree: DerivationTree) -> None:
        """Undo the read-only marks a count repair puts on the path to a fully deleted
        repetition (they keep Fandango's mutations from regrowing it); left in place, they
        keep the other counts of the same record from being repaired. A generator's output
        stays read-only."""
        stack = [tree]
        while stack:
            node = stack.pop()
            node.read_only = False
            if not self._grammar.is_use_generator(node):
                stack.extend(node.children)

    def _after_search(self, ctx: GenerationContext) -> None:
        """Bring the recorded values and the derived fields up to date after a local search.

        The search changes residual fields and the fields nested in them in place, so values
        recorded before it are stale, and so are the generator outputs encoding them and the
        lengths, offsets and checksums computed from them.
        """
        for field in list(ctx.resolved):
            current = ctx.value_of(field)
            if current is not None:
                ctx.record(field, current)
            else:
                # The field left the tree (a repaired count dropped the element holding
                # it): its recorded value would stand in for a node that is not there.
                ctx.forget(field)
        try:
            refresh_generators(self._grammar, ctx, self._generator_symbols)
        except Exception:
            return
        self._resolve_post_generator(ctx)

    def _resolve_post_generator(self, ctx: GenerationContext) -> None:
        """Recompute the DERIVED, REFERENCE and ELEMENT_DERIVE fields after a generator output
        was refreshed.

        A recomputed field can lie in a generator's source (a field inside the data that a
        generator compresses): setting it regenerates the output, and a field computed from
        that output earlier in the pass (its length or checksum) is stale. The pass then repeats,
        at most `_POST_GENERATOR_ROUNDS` times, until every recomputed field's constraints hold,
        each time from the generators' current outputs.
        """
        for round_ in range(_POST_GENERATOR_ROUNDS):
            if round_:
                for symbol in self._generator_symbols:
                    current = ctx.value_of(symbol.name())
                    if current is not None:
                        ctx.record(symbol.name(), current)
            for field in self._post_generator_fields:
                if field in self._repairs:
                    if not self._repair(ctx, field, moves=False):
                        return  # the function fails on this tree, and would again
                    continue
                resolver = self._resolver_for(self._plan.field_classes[field])
                try:
                    if isinstance(resolver, CollectionResolver):
                        resolver.apply(ctx, field)
                        continue
                    value = resolver.value(ctx, field)
                    if value is not None:
                        ctx.set_field(field, value)
                except Exception:
                    # One field that cannot be computed on this tree (its helper raises,
                    # or the value does not fit) keeps its value; the fields after it,
                    # such as the length of the whole input, are still brought up to date.
                    continue
            if all(
                _holds(c, ctx.tree)
                for field in self._post_generator_fields
                for c in self._plan.field_classes[field].constraints
            ):
                return

    def _resolver_for(self, field_class: FieldClass) -> Resolver:
        """The resolver for a classified field (`resolvers/select.py`)."""
        resolver = resolver_for(field_class, weighted=self._count_weights)
        if isinstance(resolver, DomainResolver):
            resolver.tally = self._rejections.setdefault(field_class.field, [0, 0])
        return resolver


# Nodes of a field above which a repair does not draw the field again (`Producer.mend`).
_MEND_NODES = 64
# Fresh draws that stand in for one search by moves (`Producer.produce_one`).
_REDRAWS = 64
# Passes over the fields recomputed after a generator output changed (`_resolve_post_generator`).
_POST_GENERATOR_ROUNDS = 3
# Runs of a repair's function on one field until it returns the field as it is (`_repair`).
_REPAIR_ROUNDS = 5
# Rounds of settling the counts and setting the residual fields they made stale again.
_RESTORE_ROUNDS = 3
# Draws for a tree that meets the class's requirement (`Producer.produce_one`).
_REQUIREMENT_TRIES = 4
# Draws of a first occurrence until its optional parts are as the class requires.
_PART_TRIES = 8
# Trees missing a constraint after which a blocked category leaves a class's turns.
_BLOCKED_PATIENCE = 2


def _holds(constraint: Constraint, tree: DerivationTree) -> bool:
    """Whether `constraint` holds on `tree`; a check that raises counts as failed."""
    try:
        return bool(constraint.check(tree))
    except Exception:
        return False


_MAX_REPAIR_NODES = 50_000
# Draws of the field a computed count is read from for a count that fits the tree
# (`Producer._fit_counts`), the fields drawn again in one pass, and the passes in a row
# without a fitting draw after which a count is left to Fandango's repair alone.
_SOURCE_DRAWS = 256
_SOURCE_FIELDS = 8
_SOURCE_PATIENCE = 4


def _within(node: DerivationTree, other: DerivationTree) -> bool:
    """Whether `node` is `other` or lies below it."""
    current: DerivationTree | None = node
    while current is not None:
        if current is other:
            return True
        current = current.parent
    return False


def _count_with(
    constraint: RepetitionBoundsConstraint,
    expr_data: tuple[Any, ...],
    field: DerivationTree,
) -> Any:
    """The count `constraint` computes by `expr_data` when the field it reads is `field`."""
    expr, _, searches = expr_data
    local = constraint.local_variables.copy()
    for name in searches:
        local[name] = field
    return constraint.eval(expr, constraint.global_variables, local)


def repetition_bounds(grammar: Grammar) -> tuple[RepetitionBoundsConstraint, ...]:
    """The constraints of the grammar's computed repetition counts, in rule order."""
    from fandango.language.grammar.nodes.repetition import Repetition

    found: dict[int, RepetitionBoundsConstraint] = {}
    for rule in grammar.rules.values():
        stack = [rule]
        while stack:
            node = stack.pop()
            bounds = (
                getattr(node, "bounds_constraint", None)
                if isinstance(node, Repetition)
                else None
            )
            if bounds is not None:
                found.setdefault(id(bounds), bounds)
            stack.extend(node.children())
    return tuple(found.values())
