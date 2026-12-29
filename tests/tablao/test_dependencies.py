"""
Tests for DependencyGraph.

Covers derivation-direction detection (bare, invertible-wrapped, length case), equality /
def-use links, edge construction, and cycle detection (positive and negative).
"""

from fandango.evolution.algorithm.tablao.dependencies import DependencyGraph
from fandango.language.parse.parse import parse

from .fixtures import parse_spec

_BASE = (
    "<start> ::= <a> <b> <data> <len>\n"
    "<a> ::= <d>+\n"
    "<b> ::= <d>+\n"
    "<len> ::= <d>+\n"
    "<data> ::= <c>*\n"
    '<c> ::= "x" | "y"\n'
    '<d> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"\n'
)


def _graph(where_clauses: str) -> DependencyGraph:
    _g, constraints = parse(_BASE + where_clauses, use_stdlib=False, use_cache=False)
    return DependencyGraph(constraints)


def _links(graph: DependencyGraph) -> list[frozenset[str]]:
    """Bidirectional equality links: field pairs where either may derive the other."""
    return [dep.derive_targets for dep in graph.deps if dep.is_link]


def _def_use_links(graph: DependencyGraph) -> list[frozenset[str]]:
    """Bare `<a> == <b>` field pairs."""
    return [dep.derive_targets for dep in graph.deps if dep.is_def_use]


# --- positive: direction detection ----------------------------------------------


def test_length_derivation_direction():
    """`int(<len>) == len(str(<data>))` derives <len> from <data> (len is not invertible)."""
    g = _graph("where int(<len>) == len(str(<data>))\n")
    assert g.edges() == {("<len>", "<data>")}
    assert not g.cyclic_fields()
    assert _links(g) == []  # one-directional, not a bidirectional link


def test_bare_equality_is_def_use_link():
    """`<a> == <b>` (both bare) is a def-use link, not a directed edge."""
    g = _graph("where <a> == <b>\n")
    assert g.edges() == set()
    assert _links(g) == [frozenset({"<a>", "<b>"})]
    assert _def_use_links(g) == [frozenset({"<a>", "<b>"})]


def test_invertible_mirror_is_link_not_defuse():
    """`int(<a>) == int(<b>)` is a bidirectional link but NOT def-use (wrapped)."""
    g = _graph("where int(<a>) == int(<b>)\n")
    assert _links(g) == [frozenset({"<a>", "<b>"})]
    assert _def_use_links(g) == []
    assert g.edges() == set()


def test_constant_equality_derives_field_with_no_sources():
    """`<a> == <b>` vs constant: `int(<a>) == 5` derives <a>, no source fields."""
    g = _graph("where int(<a>) == 5\n")
    assert g.edges() == set()  # no source field
    deps = g.deps
    assert deps[0].derive_targets == frozenset({"<a>"})
    assert deps[0].sources_for("<a>") == frozenset()


def test_inequality_has_no_derivation():
    """A `>` constraint constrains but derives nothing."""
    g = _graph("where int(<a>) > 5\n")
    assert g.edges() == set()
    assert g.deps[0].derive_targets == frozenset()


def test_fields_collects_all_referenced():
    """The graph reports every referenced field."""
    g = _graph("where int(<len>) == len(str(<data>))\n")
    assert g.fields == {"<len>", "<data>"}


# --- positive: chains and diamonds ----------------------------------------------


def test_chain_dependency_is_acyclic():
    """A derivation chain <a><-<b><-<c> builds edges and stays acyclic."""
    g = _graph(
        "where int(<a>) == int(<b>) + 1\n"  # <a> derived from <b>
        "where int(<b>) == int(<len>) + 1\n"  # <b> derived from <len>
    )
    edges = g.edges()
    assert ("<a>", "<b>") in edges
    assert ("<b>", "<len>") in edges
    assert not g.cyclic_fields()


# --- negative / edge cases -------------------------------------------------------


def test_cycle_is_detected():
    """Negative: mutual derivation `<a> from <b>` and `<b> from <a>` is a cycle."""
    g = _graph("where int(<a>) == int(<b>) + 1\nwhere int(<b>) == int(<a>) + 1\n")
    assert g.cyclic_fields() >= {"<a>", "<b>"}


def test_no_constraints_empty_graph():
    """Negative: no constraints -> no fields, no edges, no cycle."""
    g = DependencyGraph([])
    assert g.fields == frozenset()
    assert g.edges() == set()
    assert not g.cyclic_fields()


def test_membership_multi_field_has_no_derivation():
    """Negative: opaque/membership shapes derive nothing (left to classifier/residual)."""
    g = _graph("where int(<a>) in [1, 2, 3]\n")
    assert g.deps[0].derive_targets == frozenset()
    assert g.edges() == set()


def test_scalar_defuse_fixture():
    """The scalar def-use fixture `str(<use>)==str(<decl>)` is a (mirror) equality link."""
    _g, constraints = parse_spec("scalar_defuse")
    graph = DependencyGraph(constraints)
    assert _links(graph) == [frozenset({"<use>", "<decl>"})]
    # It is NOT a bare def-use link (the sides are str()-wrapped, not bare).
    assert _def_use_links(graph) == []
