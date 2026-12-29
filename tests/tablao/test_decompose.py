"""
Tests for split_conjuncts (opaque-conjunction split).

Fandango 1.1.1 parsed a parenthesized `(A and B)` branch of an `or` as a single opaque
ExpressionConstraint; 1.3.2 parses it as a conjunction, so these tests build the opaque form
(`_opaque`). split_conjuncts rebuilds one finer constraint per conjunct, so the classifier can
handle each field constructively. Covers positive cases (and-split into the right constraint
types, search partitioning, nesting, the end-to-end analyzer + classifier effect) and negative
cases (or-expression, bare comparison, non-expression constraint, single atom all left untouched).
"""

from typing import Any

from fandango.constraints.comparison import Comparison, ComparisonConstraint
from fandango.constraints.conjunction import ConjunctionConstraint
from fandango.constraints.disjunct import DisjunctionConstraint
from fandango.constraints.expression import ExpressionConstraint
from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.classifier import FieldClassifier
from fandango.evolution.algorithm.tablao.decompose import split_conjuncts

from .fixtures import parse


def _opaque(constraint):
    """The conjunction `constraint` as one opaque ExpressionConstraint over all its fields, as
    Fandango 1.1.1 parsed a parenthesized branch."""
    searches: dict[Any, Any] = {}
    parts = []
    for part in constraint.constraints:
        if isinstance(part, ComparisonConstraint):
            searches |= part._left_searches | part._right_searches
            parts.append(f"{part._left} {part._operator.value} {part._right}")
        else:
            searches |= part.searches
            parts.append(part.expression)
    first = constraint.constraints[0]
    return ExpressionConstraint(
        " and ".join(parts),
        searches=searches,
        local_variables=first.local_variables,
        global_variables=first.global_variables,
    )


def _branches(spec):
    """The branches of a spec whose single `where` is a top-level `or`; the conjunctions among
    them as opaque expressions."""
    _grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    assert len(constraints) == 1
    top = constraints[0]
    assert isinstance(top, DisjunctionConstraint)
    return [
        _opaque(c) if isinstance(c, ConjunctionConstraint) else c
        for c in top.constraints
    ]


_HTTP = r"""
<start> ::= <method> "|" <clen> "|" <body>
<method> ::= "GET" | "HEAD" | "POST" | "PUT"
<clen> ::= <d>+
<d> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"
<body> ::= <byte>*
<byte> ::= "x" | "y" | "z"
where (str(<method>) in ["GET", "HEAD"] and int(<clen>) == 0) or (str(<method>) in ["POST", "PUT"] and int(<clen>) == len(str(<body>)))
"""


# --- positive --------------------------------------------------------------------


def test_splits_and_branch_into_two_constraints():
    """An opaque `(membership and comparison)` branch splits into two conjuncts."""
    branch = _branches(_HTTP)[0]
    assert isinstance(branch, ExpressionConstraint)  # parser collapsed the conjunction
    parts = split_conjuncts(branch)
    assert parts is not None
    assert len(parts) == 2


def test_split_assigns_correct_constraint_types():
    """`in [...]` stays an ExpressionConstraint; `==` becomes a ComparisonConstraint."""
    parts: Any = split_conjuncts(_branches(_HTTP)[0])
    kinds = sorted(type(c).__name__ for c in parts)
    assert kinds == ["ComparisonConstraint", "ExpressionConstraint"]
    comp = next(c for c in parts if isinstance(c, ComparisonConstraint))
    assert comp._operator == Comparison.EQUAL


def test_split_partitions_searches_per_side():
    """The rebuilt comparison carries its field on the correct side, not the blob's."""
    parts: Any = split_conjuncts(
        _branches(_HTTP)[1]
    )  # str(<m>) in ... and int(<clen>)==len(str(<body>))
    comp = next(c for c in parts if isinstance(c, ComparisonConstraint))
    left_nts = {
        nt.name() for s in comp._left_searches.values() for nt in s.get_access_points()
    }
    right_nts = {
        nt.name() for s in comp._right_searches.values() for nt in s.get_access_points()
    }
    assert left_nts == {"<clen>"}
    assert right_nts == {"<body>"}
    # The membership conjunct only sees <method>, not <clen>/<body>.
    expr = next(c for c in parts if isinstance(c, ExpressionConstraint))
    expr_nts = {nt.name() for nt in expr.get_access_points()}
    assert expr_nts == {"<method>"}


def test_three_way_conjunction_flattened():
    """`A and B and C` (flattened by the Python parser) yields three conjuncts."""
    spec = r"""
<start> ::= <a> "|" <b> "|" <c>
<a> ::= <d>+
<b> ::= <d>+
<c> ::= <d>+
<d> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"
where (int(<a>) == 0 and int(<b>) == 0 and int(<c>) == 0) or int(<a>) > 100
"""
    parts = split_conjuncts(_branches(spec)[0])
    assert parts is not None
    assert len(parts) == 3
    assert all(isinstance(c, ComparisonConstraint) for c in parts)


# --- end-to-end effect on classes ------------------------------------------------


def test_analyzer_decomposes_branches_into_constructive_fields():
    """Each class's fields classify constructively (no longer one RESIDUAL blob)."""
    _grammar, constraints = parse(_HTTP, use_stdlib=False, use_cache=False)
    modes = ConstraintAnalyzer(constraints).detect_modes()
    assert len(modes) == 2
    for mode in modes:
        assert len(mode.constraints) == 2  # split, not one opaque atom
        kinds = {
            fc.kind.name
            for fc in FieldClassifier(list(mode.constraints)).classify().values()
        }
        assert "RESIDUAL" not in kinds
        assert "DOMAIN" in kinds and "DERIVED" in kinds


# --- negative: leave untouched ---------------------------------------------------


def test_or_expression_not_split():
    """A parenthesized inner `or` is not a conjunction -> kept whole (returns None)."""
    _grammar, constraints = parse(
        "<start> ::= <a>\n<a> ::= <d>+\n<d> ::= '0' | '1'\nwhere int(<a>) == 0 or int(<a>) == 1\n",
        use_stdlib=False,
        use_cache=False,
    )
    inner_or = _opaque(constraints[0])
    inner_or.expression = inner_or.expression.replace(" and ", " or ")
    assert split_conjuncts(inner_or) is None


def test_bare_comparison_not_split():
    """A plain ComparisonConstraint is not an ExpressionConstraint -> returns None."""
    _grammar, constraints = parse(
        "<start> ::= <a>\n<a> ::= <d>+\n<d> ::= '0' | '1'\nwhere int(<a>) > 5\n",
        use_stdlib=False,
        use_cache=False,
    )
    assert isinstance(constraints[0], ComparisonConstraint)
    assert split_conjuncts(constraints[0]) is None


def test_single_membership_not_split():
    """A lone `in [...]` ExpressionConstraint has no top-level `and` -> returns None."""
    _grammar, constraints = parse(
        "<start> ::= <a>\n<a> ::= <d>+\n<d> ::= '0' | '1'\nwhere int(<a>) in [1, 2, 3]\n",
        use_stdlib=False,
        use_cache=False,
    )
    assert isinstance(constraints[0], ExpressionConstraint)
    assert split_conjuncts(constraints[0]) is None
