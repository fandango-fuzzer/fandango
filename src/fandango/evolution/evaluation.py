import random
from collections import Counter
from collections.abc import Callable, Generator, Sequence
from typing import Optional

from cachetools import LRUCache

from fandango.constraints.constraint import Constraint
from fandango.constraints.failing_tree import (
    ApplyAllSuggestions,
    FailingTree,
    NopSuggestion,
    PrioritizedSuggestion,
    Suggestion,
)
from fandango.constraints.repetition_bounds import RepetitionBoundsConstraint
from fandango.constraints.soft import SoftValue
from fandango.evolution import GeneratorWithReturn
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.k_paths import GrammarKPaths
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.tree import DerivationTree
from fandango.logger import LOGGER, print_exception
from fandango.utils import cache_size


class Evaluator:
    def __init__(
        self,
        grammar: Grammar,
        k_paths: GrammarKPaths,
        constraints: list[Constraint | SoftValue],
        expected_fitness: float,
        diversity_k: int,
        diversity_weight: float,
        stop_criterion: Optional[Callable[[DerivationTree], bool]] = None,
        use_fcc: bool = False,
        put: Optional[str] = None,
        put_args: Optional[list[str]] = None,
    ):
        self._grammar = grammar
        self._k_paths = k_paths
        self._soft_constraints: list[SoftValue] = []
        self._hard_constraints: list[Constraint] = []
        self._repetition_bounds_constraints: list[RepetitionBoundsConstraint] = []
        self._expected_fitness = expected_fitness
        self._diversity_k = diversity_k
        self._diversity_weight = diversity_weight
        self._fitness_cache: LRUCache[
            int, tuple[float, list[FailingTree], Suggestion]
        ] = LRUCache(maxsize=cache_size())
        self._solution_set: set[int] = set()
        self._checks_made = 0
        self._stop_criterion = stop_criterion
        self._stop_criterion_met = False
        self.fcc = None
        if use_fcc:
            # dynamic import to only emit the experimental warning when it is actually needed
            from fandango.experimental.execution.fcc import FCC

            self.fcc = FCC(put, put_args)

        self._anchor_map: dict[NonTerminal, list[Constraint]] = {}
        self._always_eval_hard: list[Constraint] = []
        for constraint in constraints:
            if "DynamicAnalysis" in constraint.format_as_spec():
                assert self.fcc is not None, (
                    "FCC is required for DynamicAnalysis constraint"
                )
                constraint.global_variables["DynamicAnalysis"] = (
                    self.fcc.dynamic_analysis.trace_input
                )
            if isinstance(constraint, SoftValue):
                self._soft_constraints.append(constraint)
            elif isinstance(constraint, RepetitionBoundsConstraint):
                self._repetition_bounds_constraints.append(constraint)
            elif isinstance(constraint, Constraint):
                self._hard_constraints.append(constraint)
            else:
                raise ValueError(f"Invalid constraint type: {type(constraint)}")
        self._build_hard_constraint_index()

    def _get_anchor_symbol(self, constraint: Constraint) -> Optional[NonTerminal]:
        from fandango.constraints.comparison import ComparisonConstraint
        from fandango.constraints.conjunction import ConjunctionConstraint
        from fandango.constraints.expression import ExpressionConstraint
        from fandango.constraints.forall import ForallConstraint
        from fandango.language.search import StarSearch

        if isinstance(constraint, (ComparisonConstraint, ExpressionConstraint)):
            if any(isinstance(s, StarSearch) for s in constraint.searches.values()):
                return None
            aps = constraint.get_access_points(include_base=True)
            return aps[0] if aps else None
        if isinstance(constraint, ForallConstraint):
            if isinstance(constraint.search, StarSearch):
                return None
            aps = constraint.search.get_access_points(include_base=True)
            return aps[0] if aps else None
        if isinstance(constraint, ConjunctionConstraint) and constraint.constraints:
            anchors = [self._get_anchor_symbol(c) for c in constraint.constraints]
            if anchors[0] is not None and all(a == anchors[0] for a in anchors):
                return anchors[0]
        return None

    def _build_hard_constraint_index(self) -> None:
        self._anchor_map = {}
        self._always_eval_hard = []
        for c in self._hard_constraints:
            anchor = self._get_anchor_symbol(c)
            if anchor is not None:
                self._anchor_map.setdefault(anchor, []).append(c)
            else:
                self._always_eval_hard.append(c)

    @property
    def stop_criterion_met(self) -> bool:
        return self._stop_criterion_met

    @property
    def expected_fitness(self) -> float:
        return self._expected_fitness

    @property
    def uses_diversity_bonus(self) -> bool:
        return self._diversity_k > 0 and self._diversity_weight > 0

    def get_solution_count(self) -> int:
        """
        :return: The number of distinct solutions found so far.
        """
        return len(self._solution_set)

    def get_fitness_check_count(self) -> int:
        """
        :return: The number of fitness checks made so far.
        """
        return self._checks_made

    def compute_mutation_pool(
        self, population: list[DerivationTree]
    ) -> list[DerivationTree]:
        """
        Computes the mutation pool for the given population.

        The mutation pool is computed by sampling the population with replacement, where the probability of sampling an individual is proportional to its fitness.

        :param population: The population to compute the mutation pool for.
        :return: The mutation pool.
        """
        weights = []
        for ind in population:
            gen = GeneratorWithReturn(self.evaluate_individual(ind))
            gen.collect()
            weights.append(gen.return_value[0])
        if not all(w == 0 for w in weights):
            return random.choices(population, weights=weights, k=len(population))
        else:
            return population

    def reset(self) -> None:
        self._solution_set.clear()
        self._fitness_cache.clear()

    def flush_fitness_cache(self) -> None:
        """
        For soft constraints, the normalized fitness may change over time as we observe more inputs, this method flushes the fitness cache if the grammar contains any soft constraints.
        """
        if len(self._soft_constraints) > 0:
            self._fitness_cache.clear()

    def clear_constraint_caches(self) -> None:
        """Empty every (nested) constraint and soft-value fitness cache to free
        memory; the evaluator's own fitness cache is cleared as well."""
        self._fitness_cache.clear()
        for constraint in self._hard_constraints:
            constraint.clear_cache()
        for constraint in self._repetition_bounds_constraints:
            constraint.clear_cache()
        for soft in self._soft_constraints:
            soft.clear_cache()

    def compute_diversity_bonus(
        self,
        individuals: list[DerivationTree],
        fill_up: Optional[list[DerivationTree]] = None,
    ) -> list[float]:
        if fill_up is None:
            fill_up = []
        ind_kpaths = [
            self._k_paths.extract_from_tree(ind, self._diversity_k)
            for ind in individuals
        ]
        fill_up_kpaths = [
            self._k_paths.extract_from_tree(ind, self._diversity_k) for ind in fill_up
        ]
        frequencies = Counter(
            path for paths in ind_kpaths + fill_up_kpaths for path in paths
        )

        bonus = [
            (
                sum(1.0 / frequencies[path] for path in paths) / len(paths)
                if paths
                else 0.0
            )
            for paths in ind_kpaths
        ]
        return bonus

    def evaluate_hard_constraints(
        self, individual: DerivationTree
    ) -> tuple[float, list[FailingTree], Suggestion]:
        total = len(self._hard_constraints)
        if total == 0:
            return 1.0, [], NopSuggestion()
        if individual._subtree_index is None:
            next(individual.find_subtrees(individual.nonterminal), None)
        present = individual._subtree_index
        assert present is not None
        active: list[Constraint] = list(self._always_eval_hard)
        for sym in present:
            bucket = self._anchor_map.get(sym)
            if bucket is not None:
                active.extend(bucket)
        skipped = total - len(active)
        if not active:
            return 1.0, [], NopSuggestion()
        sub_fit, failing_trees, suggestion = self._evaluate_constraints(
            individual, active
        )
        fitness = (sub_fit * len(active) + skipped) / total
        return fitness, failing_trees, suggestion

    def evaluate_repetition_bounds_constraints(
        self,
        individual: DerivationTree,
    ) -> tuple[float, list[FailingTree], Suggestion]:
        return self._evaluate_constraints(
            individual, self._repetition_bounds_constraints
        )

    def _evaluate_constraints(
        self, individual: DerivationTree, constraints: Sequence[Constraint]
    ) -> tuple[float, list[FailingTree], Suggestion]:
        if len(constraints) == 0:
            return 1.0, [], NopSuggestion()

        fitness = 0.0
        failing_trees: list[FailingTree] = []
        suggestions = []
        for constraint in constraints:
            try:
                result = constraint.fitness(individual)
                fitness += result.fitness()
                failing_trees.extend(result.failing_trees)
                if result.suggestion is not None:
                    suggestions.append(result.suggestion)
                self._checks_made += 1
            except Exception as e:
                LOGGER.error(
                    f"Error evaluating constraint {constraint.format_as_spec()}"
                )
                print_exception(e)

        # normalize to 0 <= fitness <= 1
        fitness /= len(constraints)
        return (
            fitness,
            failing_trees,
            ApplyAllSuggestions(suggestions),
        )

    def evaluate_soft_constraints(
        self, individual: DerivationTree
    ) -> tuple[float, list[FailingTree]]:
        if not self._soft_constraints:
            return 1.0, []

        soft_fitness = 0.0
        failing_trees: list[FailingTree] = []
        for constraint in self._soft_constraints:
            try:
                result = constraint.fitness(individual)

                # failing_trees are required for mutations;
                # with soft constraints, we never know when they are fully optimized.
                failing_trees.extend(result.failing_trees)

                constraint.tdigest.update(result.fitness())
                normalized_fitness = constraint.tdigest.score(result.fitness())

                if constraint.optimization_goal == "max":
                    soft_fitness += normalized_fitness
                else:  # "min"
                    soft_fitness += 1 - normalized_fitness
            except Exception as e:
                LOGGER.error(
                    f"Error evaluating soft constraint {constraint.format_as_spec()}: {e}"
                )
                soft_fitness += 0.0

        soft_fitness /= len(self._soft_constraints)
        return soft_fitness, failing_trees

    def evaluate_individual(
        self,
        individual: DerivationTree,
    ) -> Generator[DerivationTree, None, tuple[float, list[FailingTree], Suggestion]]:
        key = hash((individual.get_root(), individual))
        if key in self._fitness_cache:
            return self._fitness_cache[key]

        total_constraint_count = (
            len(self._hard_constraints)
            + len(self._repetition_bounds_constraints)
            + len(self._soft_constraints)
        )

        hard_fitness, failing_trees, suggestion = self.evaluate_hard_constraints(
            individual
        )

        fully_solved_so_far = hard_fitness == 1.0
        weighted_fitness = hard_fitness * len(self._hard_constraints)

        if len(self._repetition_bounds_constraints) > 0:
            # all hard constraints are satisfied, so we can evaluate the repetition bounds constraints
            rep_fitness, rep_failing_trees, rep_suggestion = (
                self.evaluate_repetition_bounds_constraints(individual)
            )
            rep_suggestion.rec_set_allow_repetition_full_delete(fully_solved_so_far)
            # A repair of the bounds that would swallow a repair of a hard constraint waits for the next round
            suggestion = PrioritizedSuggestion(suggestion, rep_suggestion)
            failing_trees.extend(rep_failing_trees)

            fully_solved_so_far = fully_solved_so_far and rep_fitness == 1.0
            weighted_fitness += rep_fitness * len(self._repetition_bounds_constraints)

        if len(self._soft_constraints) > 0 and fully_solved_so_far:
            # all hard and repetition bounds constraints are satisfied, so we can evaluate the soft constraints
            soft_fitness, soft_failing_trees = self.evaluate_soft_constraints(
                individual
            )

            failing_trees.extend(soft_failing_trees)

            weighted_fitness += soft_fitness * len(self._soft_constraints)

        fitness = (
            weighted_fitness / total_constraint_count
            if total_constraint_count > 0
            else hard_fitness
        )
        if fitness >= self._expected_fitness and key not in self._solution_set:
            if self._stop_criterion:
                self._stop_criterion_met |= self._stop_criterion(individual)
            self._solution_set.add(key)
            yield individual

        self._fitness_cache[key] = (fitness, failing_trees, suggestion)
        return fitness, failing_trees, suggestion

    def evaluate_population(
        self, population: list[DerivationTree]
    ) -> Generator[
        DerivationTree,
        None,
        list[tuple[DerivationTree, float, list[FailingTree], Suggestion]],
    ]:
        evaluation = []
        for ind in population:
            ind_eval = yield from self.evaluate_individual(ind)
            evaluation.append((ind, *ind_eval))

        if self.uses_diversity_bonus:
            bonuses = self.compute_diversity_bonus(population, [])
            evaluation = [
                (ind, fitness + bonus, failing_trees, suggestion)
                for (ind, fitness, failing_trees, suggestion), bonus in zip(
                    evaluation, bonuses, strict=False
                )
            ]
        return evaluation

    @staticmethod
    def select_elites(
        evaluation: list[tuple[DerivationTree, float, list[FailingTree], Suggestion]],
        elitism_rate: float,
        population_size: int,
    ) -> list[DerivationTree]:
        return [
            x[0]
            for x in sorted(evaluation, key=lambda x: x[1], reverse=True)[
                : int(elitism_rate * population_size)
            ]
        ]

    @staticmethod
    def tournament_selection(
        evaluation: list[tuple[DerivationTree, float, list[FailingTree], Suggestion]],
        tournament_size: int,
    ) -> tuple[DerivationTree, DerivationTree]:
        tournament = random.sample(evaluation, k=min(tournament_size, len(evaluation)))
        tournament.sort(key=lambda x: x[1], reverse=True)
        parent1 = tournament[0][0]
        if len(tournament) == 2:
            parent2 = tournament[1][0] if tournament[1][0] != parent1 else parent1
        else:
            parent2 = (
                tournament[1][0] if tournament[1][0] != parent1 else tournament[2][0]
            )
        return parent1, parent2
