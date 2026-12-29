"""
Lengths bounded by expressions over earlier fields.

A row's length can depend on fields the class does not fix (`len(bytes(<row>)) ==
int(<width>) * 3`), and the number of rows on another (`len(bytes(<rows>)) == int(<height>) *
int(<width>) * 3`, or `len(<rows>) == int(<height>)`, `len` of a nonterminal being its number of
children). Such a field is CARDINALITY with the bound's fields as sources, which are filled
first. Every occurrence gets its own value, a repetition gets the element count its byte length
needs, and a field nested inside a constructed field is filled after it.
"""

import random
import zlib

from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.classifier import FieldClassifier, FieldKind
from fandango.evolution.algorithm.tablao.dependencies import (
    DependencyGraph,
    _length_spec,
    length_bound,
)
from fandango.evolution.algorithm.tablao.planner import Planner
from fandango.evolution.algorithm.tablao.producer import Producer
from fandango.evolution.algorithm.tablao.resolvers.cardinality import (
    CardinalityResolver,
    LengthResolver,
)
from fandango.evolution.algorithm.tablao.resolvers.select import resolver_for
from fandango.language.parse.parse import parse
from fandango.language.symbols.non_terminal import NonTerminal

_IMAGE = (
    "<start> ::= <width> <height> <rows>\n"
    "<width> ::= rb'[1-4]'\n"
    "<height> ::= rb'[1-4]'\n"
    "<rows> ::= <row>{1,4}\n"
    "<row> ::= <byte>{1,16}\n"
    "<byte> ::= rb'[\\x00-\\xff]'\n"
    "where len(bytes(<row>)) == int(bytes(<width>)) * 3\n"
    "where len(bytes(<rows>)) == int(bytes(<height>)) * int(bytes(<width>)) * 3\n"
)


def _plan(spec):
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    (mode,) = ConstraintAnalyzer(constraints).detect_modes()
    return grammar, constraints, Planner(grammar).create_plan(mode)


def _produce(spec, n, seed=0):
    grammar, constraints, plan = _plan(spec)
    random.seed(seed)
    producer = Producer(grammar, plan)
    trees = [producer.produce_one() for _ in range(n)]
    return trees, [all(c.check(tree) for c in constraints) for tree in trees]


def test_expression_bound_is_detected():
    _grammar, constraints = parse(_IMAGE, use_stdlib=False, use_cache=False)
    bound = length_bound(constraints[0])
    assert bound is not None
    assert (bound.field, bound.wrapper, bound.op, bound.const) == (
        "<row>",
        "len(bytes(X))",
        "==",
        None,
    )
    assert bound.sources == {"<width>"}
    # The constant form keeps its old shape; an expression bound has none.
    assert _length_spec(constraints[0]) is None
    graph = DependencyGraph(constraints)
    assert ("<row>", "<width>") in graph.edges()
    assert ("<rows>", "<height>") in graph.edges()
    assert not graph.cyclic_fields()


def test_a_bound_reading_the_field_itself_is_not_a_length_bound():
    spec = (
        "<start> ::= <data>\n<data> ::= <byte>{1,8}\n<byte> ::= rb'[\\x00-\\xff]'\n"
        "where len(bytes(<data>)) == bytes(<data>)[0] % 8\n"
    )
    _grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    assert length_bound(constraints[0]) is None


def test_expression_bounds_classify_as_cardinality_with_sources():
    _grammar, constraints = parse(_IMAGE, use_stdlib=False, use_cache=False)
    classes = FieldClassifier(constraints).classify()
    assert classes["<row>"].kind is FieldKind.CARDINALITY
    assert classes["<row>"].sources == {"<width>"}
    assert classes["<row>"].cardinality is None
    assert classes["<rows>"].kind is FieldKind.CARDINALITY
    assert classes["<rows>"].sources == {"<width>", "<height>"}
    assert classes["<width>"].kind is FieldKind.FREE
    assert isinstance(resolver_for(classes["<row>"]), LengthResolver)


def test_a_single_constant_bound_keeps_the_value_resolver():
    spec = (
        "<start> ::= <data>\n<data> ::= <byte>+\n<byte> ::= rb'[\\x00-\\xff]'\n"
        "where len(bytes(<data>)) == 4\n"
    )
    _grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    classes = FieldClassifier(constraints).classify()
    assert isinstance(resolver_for(classes["<data>"]), CardinalityResolver)


def test_container_follows_the_sources_of_its_nested_bounds_and_precedes_them():
    _grammar, _constraints, plan = _plan(_IMAGE)
    order = plan.order
    assert order.index("<width>") < order.index("<rows>") < order.index("<row>")
    assert order.index("<height>") < order.index("<rows>")
    assert [b.field for b in plan.field_classes["<rows>"].nested_bounds] == ["<row>"]


def test_rows_follow_width_and_their_number_follows_height():
    trees, ok = _produce(_IMAGE, 40)
    assert all(ok)
    for tree in trees:
        raw = tree.to_bytes()
        width, height = int(raw[0:1]), int(raw[1:2])
        rows = tree.find_all_nodes(NonTerminal("<row>"))
        assert len(rows) == height
        assert all(len(bytes(row)) == 3 * width for row in rows)


def test_every_occurrence_gets_its_own_value():
    trees, ok = _produce(_IMAGE, 40)
    assert all(ok)
    differing = 0
    for tree in trees:
        rows = [bytes(row) for row in tree.find_all_nodes(NonTerminal("<row>"))]
        differing += len(rows) > 1 and len(set(rows)) > 1
    assert differing > 10


def test_child_count_bound():
    """`len(<rows>)` counts the rows (Fandango's `len` of a tree), not their bytes."""
    spec = (
        "<start> ::= <height> <rows>\n"
        "<height> ::= rb'[1-4]'\n"
        "<rows> ::= <row>{1,6}\n"
        "<row> ::= <byte>{1,3}\n"
        "<byte> ::= rb'[\\x00-\\xff]'\n"
        "where len(<rows>) == int(bytes(<height>)) + 1\n"
    )
    trees, ok = _produce(spec, 30)
    assert all(ok)
    for tree in trees:
        height = int(tree.to_bytes()[0:1])
        assert len(tree.find_all_nodes(NonTerminal("<row>"))) == height + 1


def test_a_field_nested_in_a_constructed_field_is_filled_after_it():
    """A presence wrapper sorted after its contents by name is still filled first."""
    spec = (
        "<start> ::= <z_wrap>\n"
        "<z_wrap> ::= <a_inner>?\n"
        "<a_inner> ::= <byte>{1,8}\n"
        "<byte> ::= rb'[\\x00-\\xff]'\n"
        "where len(bytes(<z_wrap>)) > 0\n"
        "where len(bytes(<a_inner>)) == 3\n"
    )
    _grammar, _constraints, plan = _plan(spec)
    assert plan.order.index("<z_wrap>") < plan.order.index("<a_inner>")
    trees, ok = _produce(spec, 30)
    assert all(ok)
    assert all(len(tree.to_bytes()) == 3 for tree in trees)


def test_generator_source_keeps_its_structure():
    """Lines built one per row inside a `:=` source stay so after the output is refreshed;
    re-deriving the source from the compressed bytes would split them anew."""
    spec = (
        "<start> ::= <count> <data>\n"
        "<count> ::= rb'[1-4]'\n"
        "<data> ::= rb'[\\x00-\\xff]*' := zlib.compress(bytes(<lines>))\n"
        "<lines> ::= <line>{1,4} := zlib.decompress(bytes(<data>))\n"
        "<line> ::= <byte>{1,8}\n"
        "<byte> ::= rb'[\\x00-\\xff]'\n"
        "where len(bytes(<line>)) == 3\n"
        "where len(bytes(<lines>)) == 3 * int(bytes(<count>))\n"
        "import zlib\n"
    )
    trees, ok = _produce(spec, 30)
    assert all(ok)
    for tree in trees:
        raw = tree.to_bytes()
        assert len(zlib.decompress(raw[1:])) == 3 * int(raw[0:1])


_OPTIONAL_SIGNATURE = (
    "<start> ::= <method> <sig>\n"
    "<method> ::= b'S' | b'D'\n"
    "<sig> ::= b'' | b'SG'\n"
    "where len(bytes(<sig>)) >= (2 if bytes(<method>) == b'S' else 0)\n"
)


def test_an_inequality_bound_keeps_the_longer_alternatives_of_a_choice():
    """Under `len(<sig>) >= 0` both alternatives fit, so neither is rebuilt to the shortest
    (a trailer keeps its optional signature)."""
    grammar, constraints, plan = _plan(_OPTIONAL_SIGNATURE)
    random.seed(0)
    producer = Producer(grammar, plan, count_weights=True)
    seen = set()
    for _ in range(40):
        tree = producer.produce_one()
        assert all(c.check(tree) for c in constraints)
        seen.add(tree.to_bytes())
    assert seen == {b"SSG", b"D", b"DSG"}
