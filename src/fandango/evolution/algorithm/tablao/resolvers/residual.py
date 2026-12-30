"""
The universal fallback: guided reduced-space solving.

When a field cannot be filled constructively (opaque multi-field coupling, cycles, shapes
outside the invertibility whitelist), it is classified RESIDUAL. The ResidualSolver makes
the spec's full flexibility available without shrinking it: it satisfies the residual
constraints by search, but ONLY over the residual fields, with every constructively-resolved
field held fixed. That is dramatically smaller than the whole-tree GA search, and it is
warm-started from the current values and guided by the constraints' own distance-aware
fitness.

Two stages:
  1. Suggestion repair (cheap, constructive): apply each constraint's own suggestion
     (`replace_multiple`), which fixes `==`-shaped residuals outright.
  2. Distance-guided hill-climb: repeatedly re-fuzz one residual field (or restart all),
     accept moves that do not worsen the aggregate fitness, stop on satisfaction.

This is the generality guarantor: anything not provably constructive routes
here, and the worst case is a reduced, guided search rather than failure. With local search
(`use_local_search`, on by default), `LocalSearchSolver` (`local.py`) keeps stage 1 and
replaces the hill-climb of stage 2 by a local search on the residual subtrees.
"""

from __future__ import annotations

import random

from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.classifier import FieldClass, FieldKind
from fandango.evolution.algorithm.tablao.resolvers.base import GenerationContext
from fandango.evolution.algorithm.tablao.resolvers.domain import DomainResolver
from fandango.language.grammar.grammar import Grammar
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.tree import DerivationTree


class ResidualSolver:
    """Satisfies residual constraints by guided search over the residual fields only.

    Responsibility: given a context whose non-residual fields are already valid, drive the
    residual fields to satisfy the residual constraints. Mutates `ctx.tree` in place.

    Example:
        solver = ResidualSolver(grammar, frozenset({"<a>", "<b>"}), (constraint,))
        ok = solver.solve(ctx)   # True if satisfied within budget
    """

    def __init__(
        self,
        grammar: Grammar,
        residual_fields: frozenset[str],
        constraints: tuple[Constraint, ...],
        *,
        suggestion_rounds: int = 4,
        max_steps: int = 400,
        restart_every: int = 40,
    ) -> None:
        """Initialize the solver.

        Args:
            grammar: The spec grammar (for fuzzing residual subtrees).
            residual_fields: Names of the fields to search over.
            constraints: The residual constraints to satisfy.
            suggestion_rounds: Constructive suggestion-repair passes before searching.
            max_steps: Hill-climb step budget.
            restart_every: Re-fuzz all residual fields after this many non-improving steps.
        """
        self._grammar = grammar
        self._fields = tuple(sorted(residual_fields))
        self._constraints = constraints
        # Constraints that read one residual field only (its domain). The search starts with
        # each field inside its domain and never moves a field out of it, so a coupling such
        # as `f(<rle_stream>) == [<width>] * <height>` is never evaluated on a random 32-bit
        # height (a list of up to 2**31 elements).
        self._own: dict[str, tuple[Constraint, ...]] = {
            field: tuple(
                c
                for c in constraints
                if {nt.name() for nt in c.get_access_points()} == {field}
            )
            for field in self._fields
        }
        self._suggestion_rounds = suggestion_rounds
        self._max_steps = max_steps
        self._restart_every = max(1, restart_every)

    def solve(self, ctx: GenerationContext) -> bool:
        """Drive the residual fields to satisfy the constraints; return success.

        Returns:
            True if all residual constraints hold (within budget), else False (ctx.tree is
            left at the best attempt found).
        """
        if not self._constraints:
            return True
        self._enter_domains(ctx)
        if self._satisfied(ctx.tree):
            return True

        self._suggestion_repair(ctx)
        if self._satisfied(ctx.tree):
            return True
        if not self._fields:
            return False

        best = ctx.tree
        best_ok, best_score = self._score(best)
        if best_ok:
            return True

        since_improve = 0
        for _ in range(self._max_steps):
            candidate: DerivationTree | None
            if since_improve and since_improve % self._restart_every == 0:
                candidate = self._refuzz_all(best)
            else:
                candidate = self._refuzz_one(best)
            if candidate is None:
                since_improve += 1
                continue
            ok, score = self._score(candidate)
            if ok:
                ctx.tree = candidate
                return True
            if score >= best_score:
                best, best_score = candidate, score
                since_improve = 0
            else:
                since_improve += 1

        ctx.tree = best
        return self._satisfied(best)

    # --- internals ---------------------------------------------------------------

    def _suggestion_repair(self, ctx: GenerationContext) -> None:
        """Apply each constraint's own suggestion (constructive, fixes `==` shapes)."""
        from fandango.evolution.algorithm.tablao.resolvers.local import _expired

        for _ in range(self._suggestion_rounds):
            if _expired():
                break
            if self._satisfied(ctx.tree):
                return
            progressed = False
            for constraint in self._constraints:
                fitness = constraint.fitness(ctx.tree)
                if fitness.success:
                    continue
                replacements = fitness.suggestion.get_replacements(
                    ctx.tree, self._grammar
                )
                if replacements:
                    ctx.tree = ctx.tree.replace_multiple(self._grammar, replacements)
                    progressed = True
            if not progressed:
                return

    def _enter_domains(self, ctx: GenerationContext) -> None:
        """Move each residual field that violates its own constraints into its domain."""
        for field, own in self._own.items():
            if not own or all(c.check(ctx.tree) for c in own):
                continue
            resolver = DomainResolver(
                FieldClass(field=field, kind=FieldKind.DOMAIN, constraints=own)
            )
            try:
                value = resolver.value(ctx, field)
                if value is not None:
                    ctx.set_field(field, value)
            except Exception:
                continue

    def _in_domain(self, tree: DerivationTree, field: str) -> bool:
        return all(c.check(tree) for c in self._own.get(field, ()))

    def _refuzz_one(self, tree: DerivationTree) -> DerivationTree | None:
        """Re-fuzz a single random residual field; return the new tree or None.

        A move that fails is no move: re-fuzzing or splicing a `:=` generator field runs its
        generator on random data (`zlib.decompress` of random bytes raises `zlib.error`).
        """
        field = random.choice(self._fields)
        node = self._first_node(tree, field)
        if node is None:
            return None
        try:
            replacement = self._grammar.fuzz(NonTerminal(field))
            candidate = tree.replace(self._grammar, node, replacement)
        except Exception:
            return None
        return candidate if self._in_domain(candidate, field) else None

    def _refuzz_all(self, tree: DerivationTree) -> DerivationTree:
        """Re-fuzz every residual field once (a restart move); fields that fail stay."""
        current = tree
        for field in self._fields:
            node = self._first_node(current, field)
            if node is None:
                continue
            try:
                replacement = self._grammar.fuzz(NonTerminal(field))
                candidate = current.replace(self._grammar, node, replacement)
            except Exception:
                continue
            if self._in_domain(candidate, field):
                current = candidate
        return current

    @staticmethod
    def _first_node(tree: DerivationTree, field: str) -> DerivationTree | None:
        nodes = tree.find_all_nodes(NonTerminal(field))
        return nodes[0] if nodes else None

    def _satisfied(self, tree: DerivationTree) -> bool:
        """Whether all residual constraints hold on `tree`."""
        return all(c.check(tree) for c in self._constraints)

    def holds(self, tree: DerivationTree) -> bool:
        """Whether all residual constraints hold on `tree`."""
        return self._satisfied(tree)

    def restore(self, ctx: GenerationContext) -> bool:
        """Set again the residual fields that a change made after the search left stale, by
        the constraints' own suggestions; returns whether all residual constraints hold."""
        if self._satisfied(ctx.tree):
            return True
        self._suggestion_repair(ctx)
        return self._satisfied(ctx.tree)

    def _score(self, tree: DerivationTree) -> tuple[bool, float]:
        """Return (all_satisfied, aggregate fitness fraction in [0, 1]) for `tree`.

        The fraction (solved/total across constraints) is the distance-aware progress
        signal the hill-climb maximizes.
        """
        solved = 0.0
        total = 0.0
        ok = True
        for constraint in self._constraints:
            fitness = constraint.fitness(tree)
            solved += fitness.solved
            total += fitness.total
            if not fitness.success:
                ok = False
        fraction = (solved / total) if total else 1.0
        return ok, fraction
