"""
How far a tree is from satisfying a constraint.

Fandango's own fitness for a comparison is distance-aware only for numbers, and it saturates:
`2 * sigmoid(|a - b|) - 1` is 1.0 in floating point beyond a difference of about 37, and any
other pair of values (two lists, two byte strings, a value and None) scores 0 unless equal. A
constraint over an opaque helper function, `rle_line_widths(...) == [<width>] * <height>`, is
therefore flat for a search: every miss scores the same.

This module computes a branch distance in the sense of search-based test data generation
(Korel 1990; Tracey 1998): zero exactly when the constraint holds, and otherwise a positive
number that shrinks as the tree comes closer to satisfying it.

  * A comparison evaluates both sides on each combination of the fields it reads and measures
    their difference: `|a - b|` for numbers, element by element for byte strings, strings,
    lists and tuples, the distance to the nearest element for `in`, and the shortfall for an
    ordering (`a < b` misses by `a - b + 1`).
  * A Python expression constraint is split along its syntax: `and` adds the distances of its
    operands, `or` takes the smallest, a conditional expression takes the distance of the
    branch its test selects, and a comparison inside it is measured as above. Any other
    expression scores 0 when true and 1 when false.
  * Conjunctions add, disjunctions take the minimum, an implication counts only when its
    antecedent holds. Other constraint kinds fall back to Fandango's fitness.

Every distance of a failed comparison is at least `_MISS`, so a violated constraint never
scores zero. Evaluation errors are treated as Fandango's own fitness treats them: a comparison
skips the combination, an expression constraint counts a miss of 1.

Key entry points:
    constraint_distance(constraint, tree) -> float
    value_distance(a, b)                  -> float
    squash(d)                             -> d / (1 + d), in [0, 1)
"""

from __future__ import annotations

import ast
import math
from collections.abc import Iterator
from operator import eq
from typing import Any

from fandango.constraints.comparison import ComparisonConstraint
from fandango.constraints.conjunction import ConjunctionConstraint
from fandango.constraints.constraint import Constraint
from fandango.constraints.disjunct import DisjunctionConstraint
from fandango.constraints.expression import ExpressionConstraint
from fandango.constraints.failing_tree import Comparison
from fandango.constraints.implication import ImplicationConstraint
from fandango.language.tree import DerivationTree

# The smallest distance of a constraint that does not hold.
_MISS = 1e-3
# Distance between values of unrelated types.
_UNRELATED = 1.0

# Parsed expression constraints and compiled subexpressions, per expression text.
_PARSED: dict[str, ast.expr | None] = {}
_COMPILED: dict[int, Any] = {}


def squash(distance: float | int) -> float:
    """Map a distance in [0, inf] to [0, 1), preserving order."""
    if distance == math.inf:
        return 1.0
    return float(distance) / (1.0 + distance)


def _number_distance(a: Any, b: Any) -> float:
    try:
        difference = abs(a - b)
    except (OverflowError, TypeError):
        return math.inf
    try:
        return float(difference)
    except OverflowError:
        return math.inf


def value_distance(a: Any, b: Any) -> float:
    """A distance between two Python values; zero when they are equal.

    Numbers differ by `|a - b|`. Two byte strings, two strings, or two sequences are compared
    position by position, each position contributing at most 1 (`squash` of its own distance),
    plus 1 for each position only one of them has. None, the usual result of a helper function
    that rejects its input, is infinitely far from any other value, so a search prefers any
    accepted input to a rejected one. Values of unrelated types are `_UNRELATED` apart.
    """
    if isinstance(a, DerivationTree):
        a = a.to_bytes() if a.contains_bytes() else str(a)
    if isinstance(b, DerivationTree):
        b = b.to_bytes() if b.contains_bytes() else str(b)
    try:
        equal = bool(eq(a, b))
    except Exception:
        return _UNRELATED  # a comparison may raise, as that of two NumPy arrays does
    if equal:
        return 0.0
    if a is None or b is None:
        return math.inf
    numbers = (bool, int, float)
    if isinstance(a, numbers) and isinstance(b, numbers):
        return _number_distance(a, b)
    if isinstance(a, (bytes, bytearray)) and isinstance(b, (bytes, bytearray)):
        shared = min(len(a), len(b))
        return float(
            sum(
                squash(abs(x - y)) for x, y in zip(a[:shared], b[:shared], strict=False)
            )
            + abs(len(a) - len(b))
        )
    if isinstance(a, str) and isinstance(b, str):
        shared = min(len(a), len(b))
        return float(
            sum(
                squash(abs(ord(x) - ord(y)))
                for x, y in zip(a[:shared], b[:shared], strict=False)
            )
            + abs(len(a) - len(b))
        )
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        shared = min(len(a), len(b))
        return float(
            sum(
                squash(value_distance(x, y))
                for x, y in zip(a[:shared], b[:shared], strict=False)
            )
            + abs(len(a) - len(b))
        )
    return _UNRELATED


def _ordering(shortfall: Any, strict: bool) -> float:
    """Distance of an ordering `a < b` (strict) or `a <= b` from `a - b`."""
    try:
        if strict:
            return max(
                _MISS, float(shortfall) + (1.0 if isinstance(shortfall, int) else _MISS)
            )
        return max(_MISS, float(shortfall))
    except (OverflowError, TypeError, ValueError):
        return _UNRELATED


def comparison_distance(operator: str, a: Any, b: Any) -> float:
    """Distance of `a <operator> b` from holding; zero if it holds."""
    try:
        tests: dict[Any, Any] = {
            "==": lambda: a == b,
            "!=": lambda: a != b,
            "<": lambda: a < b,
            "<=": lambda: a <= b,
            ">": lambda: a > b,
            ">=": lambda: a >= b,
            "in": lambda: a in b,
            "not in": lambda: a not in b,
            "is": lambda: a is b,
            "is not": lambda: a is not b,
        }
        holds = tests[operator]()
    except Exception:
        return _UNRELATED
    if holds:
        return 0.0
    if operator == "==":
        return max(_MISS, value_distance(a, b))
    numbers = (bool, int, float)
    if operator in ("<", "<=", ">", ">="):
        if isinstance(a, numbers) and isinstance(b, numbers):
            shortfall = a - b if operator in ("<", "<=") else b - a
            return _ordering(shortfall, operator in ("<", ">"))
        return _UNRELATED
    if operator == "in":
        try:
            options = list(b)
        except TypeError:
            return _UNRELATED
        if isinstance(b, (bytes, str)):
            return _UNRELATED
        return max(
            _MISS,
            min((value_distance(a, option) for option in options), default=_UNRELATED),
        )
    return _UNRELATED


_OPERATORS = {
    ast.Eq: "==",
    ast.NotEq: "!=",
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
    ast.In: "in",
    ast.NotIn: "not in",
    ast.Is: "is",
    ast.IsNot: "is not",
}
_COMPARISONS = {
    Comparison.EQUAL: "==",
    Comparison.NOT_EQUAL: "!=",
    Comparison.LESS: "<",
    Comparison.LESS_EQUAL: "<=",
    Comparison.GREATER: ">",
    Comparison.GREATER_EQUAL: ">=",
}


def _parsed(expression: str) -> ast.expr | None:
    if expression not in _PARSED:
        try:
            _PARSED[expression] = ast.parse(expression.strip(), mode="eval").body
        except SyntaxError:
            _PARSED[expression] = None
    return _PARSED[expression]


def _evaluate(
    node: ast.expr, global_variables: dict[Any, Any], local_variables: dict[Any, Any]
) -> Any:
    code = _COMPILED.get(id(node))
    if code is None:
        code = _COMPILED[id(node)] = compile(ast.Expression(node), "<distance>", "eval")
    return eval(code, global_variables, local_variables)


def _expression_distance(
    node: ast.expr, global_variables: dict[Any, Any], local_variables: dict[Any, Any]
) -> float:
    """Branch distance of one Python expression under one assignment of its fields."""
    try:
        if isinstance(node, ast.BoolOp):
            parts = [
                _expression_distance(value, global_variables, local_variables)
                for value in node.values
            ]
            return sum(parts) if isinstance(node.op, ast.And) else min(parts)
        if isinstance(node, ast.IfExp):
            test = _evaluate(node.test, global_variables, local_variables)
            branch = node.body if test else node.orelse
            return _expression_distance(branch, global_variables, local_variables)
        if isinstance(node, ast.Compare):
            total = 0.0
            left = _evaluate(node.left, global_variables, local_variables)
            for operator, comparator in zip(node.ops, node.comparators, strict=False):
                right = _evaluate(comparator, global_variables, local_variables)
                total += comparison_distance(_OPERATORS[type(operator)], left, right)
                left = right
            return total
        return 0.0 if _evaluate(node, global_variables, local_variables) else 1.0
    except Exception:
        return 1.0


def _bindings(
    constraint: Constraint, tree: DerivationTree, scope: dict[Any, Any] | None = None
) -> Iterator[dict[Any, Any]]:
    """Local variables of each combination of the fields a constraint reads."""
    combinations = constraint.combinations(tree, scope)
    if not combinations:
        return
    for combination in combinations:
        local_variables = constraint.local_variables.copy()
        local_variables.update(
            {name: container.evaluate() for name, container in combination}
        )
        yield local_variables


def constraint_distance(
    constraint: Constraint, tree: DerivationTree, scope: dict[Any, Any] | None = None
) -> float:
    """Branch distance of `constraint` on `tree`: zero exactly when it holds.

    Comparisons and expression constraints are evaluated directly, without Fandango's fitness
    cache: a search visits many trees, and the cache keeps each of them alive. `scope` binds
    fields to nodes, as in Fandango's own evaluation; it is used for those two kinds only.
    """
    if isinstance(constraint, (ComparisonConstraint, ExpressionConstraint)):
        return _structured_distance(constraint, tree, scope)
    try:
        if constraint.check(tree):
            return 0.0
    except Exception:
        return 1.0
    return max(_MISS, _structured_distance(constraint, tree))


def _structured_distance(
    constraint: Constraint, tree: DerivationTree, scope: dict[Any, Any] | None = None
) -> float:
    if isinstance(constraint, ComparisonConstraint):
        operator = _COMPARISONS[constraint._operator]
        total = 0.0
        for local_variables in _bindings(constraint, tree, scope):
            try:
                left = constraint.eval(
                    constraint._left, constraint.global_variables, local_variables
                )
                right = constraint.eval(
                    constraint._right, constraint.global_variables, local_variables
                )
            except Exception:
                # Fandango's fitness skips a combination it cannot evaluate.
                continue
            total += comparison_distance(operator, left, right)
        return total
    if isinstance(constraint, ExpressionConstraint):
        node = _parsed(constraint.expression)
        if node is None:
            return 1.0
        return math.fsum(
            _expression_distance(node, constraint.global_variables, local_variables)
            for local_variables in _bindings(constraint, tree, scope)
        )
    if isinstance(constraint, ConjunctionConstraint):
        return math.fsum(
            constraint_distance(inner, tree) for inner in constraint.constraints
        )
    if isinstance(constraint, DisjunctionConstraint):
        return min(
            (constraint_distance(inner, tree) for inner in constraint.constraints),
            default=1.0,
        )
    if isinstance(constraint, ImplicationConstraint):
        try:
            if not constraint.antecedent.check(tree):
                return 0.0
        except Exception:
            return 1.0
        return constraint_distance(constraint.consequent, tree)
    try:
        return 1.0 - float(constraint.fitness(tree).fitness())
    except Exception:
        return 1.0
