"""
Split an opaque conjunction constraint into its conjuncts.

When a disjunction branch is written with parentheses, e.g.

    where (str(<m>) in ["GET"] and int(<c>) == 0) or (str(<m>) in ["POST"] and ...)

Fandango parses each parenthesized branch not as a `ConjunctionConstraint` but as a
single opaque `ExpressionConstraint` whose `.expression` is a Python `... and ...`
string (only TOP-LEVEL `and`/`or` in a `where` clause become the structured
combinator constraints; anything inside parentheses is one Python expression). That
opacity is fatal for construction: the classifier cannot see the individual
fields inside the blob, so EVERY field of the branch is marked RESIDUAL and satisfied
by guided search instead of construction. The "fix what is constructible"
advantage evaporates exactly inside `or`-branches, where the classes of a spec need it.

This module reverses that collapse. Given an `ExpressionConstraint` whose expression
is a top-level boolean `and`, it rebuilds one finer constraint per conjunct:

  - a `==`/`!=`/`<`/`>`/`<=`/`>=` conjunct becomes a `ComparisonConstraint`
    (so the dependency graph / classifier can derive, link, or domain-sample it);
  - anything else (membership `in [...]`, an inner `or`, a bare call, ...) stays an
    `ExpressionConstraint` (kept whole = sound, never split what we cannot read).

Each rebuilt constraint carries only the placeholder `searches` that appear in it,
split into left/right for the comparison case. This mirrors exactly what
`language/parse/convert.py` does when it first builds these constraints
(`visitFormula_comparison` / `visitExpr`), so we reuse the same language primitives and
introduce no language change.

The result feeds `analyzer._disjuncts`, which then treats a decomposable
`ExpressionConstraint` just like a `ConjunctionConstraint` in the DNF reduction.

Example:
    >>> conjuncts = split_conjuncts(branch)   # branch = "A in [...] and X == 0"
    >>> [type(c).__name__ for c in conjuncts]
    ['ExpressionConstraint', 'ComparisonConstraint']
"""

from __future__ import annotations

import ast
from typing import Any

from fandango.constraints.comparison import ComparisonConstraint
from fandango.constraints.constraint import Constraint
from fandango.constraints.expression import ExpressionConstraint
from fandango.constraints.failing_tree import Comparison

# ast comparison node -> Fandango Comparison enum. Membership (`in`/`not in`) and
# identity (`is`/`is not`) are deliberately absent: they are not value comparisons and
# stay inside an ExpressionConstraint (membership is how `x in [...]` is parsed too).
_AST_COMPARE_OPS: dict[type[ast.cmpop], Comparison] = {
    ast.Eq: Comparison.EQUAL,
    ast.NotEq: Comparison.NOT_EQUAL,
    ast.Lt: Comparison.LESS,
    ast.Gt: Comparison.GREATER,
    ast.LtE: Comparison.LESS_EQUAL,
    ast.GtE: Comparison.GREATER_EQUAL,
}


def split_conjuncts(constraint: Constraint) -> list[Constraint] | None:
    """Split an opaque AND-`ExpressionConstraint` into one constraint per conjunct.

    Args:
        constraint: Any constraint. Only an `ExpressionConstraint` whose expression is
            a top-level Python boolean `and` is decomposed; everything else is left
            for the caller to treat as an atom.

    Returns:
        A list with one rebuilt `Constraint` per top-level `and` operand (comparisons
        become `ComparisonConstraint`, the rest stay `ExpressionConstraint`), or
        `None` if `constraint` is not a decomposable AND-expression.

    Notes:
        Sound, not complete: an inner `or` operand (or any non-comparison) is kept
        whole. Nested `and` is flattened by the Python parser, so `A and B and C`
        yields three conjuncts in one call.
    """
    if not isinstance(constraint, ExpressionConstraint):
        return None
    try:
        node = ast.parse(constraint.expression, mode="eval").body
    except SyntaxError:
        return None
    if not (isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And)):
        return None
    return [_build(operand, constraint) for operand in node.values]


# A choice between literal values, in the grammar (`<filter> ::= b'\x00' | ... | b'\x04'`) or
# as a membership set, is an enumeration (one category per value, as in category-partition
# testing) only when it has at most this many values; larger literal choice sets
# (`<digit> ::= "0" | ... | "9"`) are data. One limit for both, so a choice is a category or
# data however it is written.
MAX_ENUMERATION = 8


def split_disjuncts(
    constraint: Constraint, max_members: int = MAX_ENUMERATION, constants: bool = False
) -> list[Constraint] | None:
    """Split an opaque OR-expression or a literal membership set into one constraint per case.

    `(A or B)` inside a `where` clause is parsed as one opaque `ExpressionConstraint`, and
    `f(<x>) in [v1, ..., vk]` names k cases in one atom. For class inference both are
    disjunctions: an `or` yields its operands, a membership over 2..`max_members` literal values
    yields `f(<x>) == vi` per distinct value. With `constants`, a member may also be a global
    name bound to a literal (BMP's `MASKS_565`). Anything else returns None (kept whole).
    """
    if not isinstance(constraint, ExpressionConstraint):
        return None
    try:
        node = ast.parse(constraint.expression, mode="eval").body
    except SyntaxError:
        return None
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return [_build(operand, constraint) for operand in node.values]
    if (
        constants
        and isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and isinstance(node.comparators[0], (ast.List, ast.Tuple, ast.Set))
    ):
        node.comparators[0].elts = [
            _constant(element, constraint) for element in node.comparators[0].elts
        ]
    if (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and isinstance(node.ops[0], ast.In)
        and isinstance(node.comparators[0], (ast.List, ast.Tuple, ast.Set))
        and all(isinstance(e, ast.Constant) for e in node.comparators[0].elts)
    ):
        values: list[ast.Constant] = []
        for element in node.comparators[0].elts:
            if isinstance(element, ast.Constant) and all(
                element.value != v.value for v in values
            ):
                values.append(element)
        if 2 <= len(values) <= max_members:
            return [
                _build(
                    ast.Compare(left=node.left, ops=[ast.Eq()], comparators=[v]),
                    constraint,
                )
                for v in values
            ]
    return None


def _constant(element: ast.expr, constraint: ExpressionConstraint) -> ast.expr:
    """A membership element over no field (`MASKS_565`, `bytes(4)`) as the literal it
    evaluates to; anything else unchanged."""
    names = {n.id for n in ast.walk(element) if isinstance(n, ast.Name)}
    if isinstance(element, ast.Constant) or names & set(constraint.searches):
        return element
    try:
        value = eval(  # noqa: S307 -- the spec's own constraint expression
            compile(ast.Expression(body=element), "<member>", "eval"),
            {**constraint.global_variables, **constraint.local_variables},
        )
    except Exception:
        return element
    return (
        ast.Constant(value=value)
        if isinstance(value, (bytes, str, int, float))
        else element
    )


def _build(node: ast.expr, parent: ExpressionConstraint) -> Constraint:
    """Rebuild one conjunct operand as a finer constraint.

    A binary comparison with a supported operator becomes a `ComparisonConstraint`
    (its searches partitioned into the left and right side); anything else becomes an
    `ExpressionConstraint` over the operand. Searches and variable scopes are inherited
    from `parent` and filtered to the placeholders that actually occur in the operand.
    """
    if (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and type(node.ops[0]) in _AST_COMPARE_OPS
    ):
        left, right = node.left, node.comparators[0]
        return ComparisonConstraint(
            _AST_COMPARE_OPS[type(node.ops[0])],
            ast.unparse(left),
            ast.unparse(right),
            left_searches=_searches_in(left, parent),
            right_searches=_searches_in(right, parent),
            local_variables=parent.local_variables,
            global_variables=parent.global_variables,
        )
    return ExpressionConstraint(
        ast.unparse(node),
        searches=_searches_in(node, parent),
        local_variables=parent.local_variables,
        global_variables=parent.global_variables,
    )


def _searches_in(node: ast.expr, parent: ExpressionConstraint) -> dict[Any, Any]:
    """Return the subset of `parent.searches` whose placeholder names occur in `node`."""
    names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
    return {k: v for k, v in parent.searches.items() if k in names}
