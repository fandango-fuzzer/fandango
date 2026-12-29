"""
Per-element derivation inside a `forall`.

A `forall <s> in <coll>: str(<s>.<len>) == chr(len(bytes(<s>.<data>)))` derives one field of
*every* collection element from that element's siblings (the data sub-block length-byte idiom
of TLV records, length-prefixed frames). It must:

  * be detected as a per-element derivation (not the generic opaque-quantifier fallback);
  * classify the target field as ELEMENT_DERIVE and its sibling source as FREE;
  * decode constructively so every occurrence is framed correctly (100% valid), without the
    residual hill-climb that re-fuzzes one block at a time.

A per-element *link* (both sides invertible single nonterminals, e.g. matched XML open/close
tags) must NOT be diverted here: it has no fixed derive direction and stays on the residual
path. Those negative cases are asserted too.
"""

import random

import pytest

from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.classifier import FieldClassifier, FieldKind
from fandango.evolution.algorithm.tablao.dependencies import _element_derive
from fandango.evolution.algorithm.tablao.resolvers.element import ElementDeriveResolver
from fandango.evolution.algorithm.tablao.resolvers.select import resolver_for
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler
from fandango.language.parse.parse import parse
from fandango.language.symbols.non_terminal import NonTerminal

# A length-prefixed sub-block: <ln> is one byte == len(<data>), repeated. The length byte of
# every block is a function of that same block's data, so each is derivable per occurrence.
_SUBBLOCK = (
    "<start> ::= <block>+\n"
    "<block> ::= <ln> <data>\n"
    "<ln> ::= <byte>\n"
    "<data> ::= <byte>{1,8}\n"
    "<byte> ::= rb'[\\x00-\\xff]'\n"
    "where forall <b> in <block>:\n"
    "    str(<b>.<ln>) == chr(len(bytes(<b>.<data>)))\n"
)

# A per-element LINK (both sides invertible single-NTs): matched open/close names. No fixed
# derive direction; must stay on the residual path, not become ELEMENT_DERIVE.
_PAIRED = (
    "<start> ::= <pair>+\n"
    "<pair> ::= <open> <close>\n"
    "<open> ::= <name>\n"
    "<close> ::= <name>\n"
    "<name> ::= 'a' | 'b' | 'c'\n"
    "where forall <p> in <pair>:\n"
    "    str(<p>.<open>.<name>) == str(<p>.<close>.<name>)\n"
)


def _constraints(spec):
    _grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    return constraints


def _classify(spec):
    """Classify the (single) mode, mirroring the analyzer -> classifier pipeline."""
    constraints = _constraints(spec)
    modes = ConstraintAnalyzer(constraints).detect_modes()
    assert len(modes) == 1
    return FieldClassifier(list(modes[0].constraints)).classify()


def _gen(spec, n, seed=0):
    random.seed(seed)
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    gen = PartitionSampler(grammar, constraints)
    return [(tree, all(c.check(tree) for c in constraints)) for tree in gen.generate(n)]


# --- detection ----------------------------------------------------------------------


def test_detects_per_element_derive():
    """The sub-block forall is recognized: target <ln>, source {<data>}."""
    (constraint,) = _constraints(_SUBBLOCK)
    detected = _element_derive(constraint)
    assert detected is not None
    target, sources = detected
    assert target == "<ln>"
    assert sources == frozenset({"<data>"})


def test_link_not_detected_as_element_derive():
    """A both-sides-invertible per-element link is NOT a per-element derivation."""
    (constraint,) = _constraints(_PAIRED)
    assert _element_derive(constraint) is None


def test_non_forall_not_detected():
    """A plain (non-quantified) constraint never matches the forall detector."""
    spec = (
        "<start> ::= <ln> <data>\n"
        "<ln> ::= <byte>\n"
        "<data> ::= <byte>+\n"
        "<byte> ::= rb'[\\x00-\\xff]'\n"
        "where str(<ln>) == chr(len(bytes(<data>)))\n"
    )
    (constraint,) = _constraints(spec)
    assert _element_derive(constraint) is None


# --- classification -----------------------------------------------------------------


def test_target_classifies_element_derive():
    """The derived length byte is ELEMENT_DERIVE; its data sibling is FREE."""
    classes = _classify(_SUBBLOCK)
    assert classes["<ln>"].kind is FieldKind.ELEMENT_DERIVE
    assert classes["<data>"].kind is FieldKind.FREE


def test_element_derive_sources_recorded():
    """The classification carries the source field for dependency ordering."""
    classes = _classify(_SUBBLOCK)
    assert classes["<ln>"].sources == frozenset({"<data>"})


def test_paired_link_not_element_derive():
    """The matched-name link stays off the element-derive path (routes to residual)."""
    classes = _classify(_PAIRED)
    assert classes  # the link references <name> on both sides
    assert all(fc.kind is not FieldKind.ELEMENT_DERIVE for fc in classes.values())
    assert classes["<name>"].kind is FieldKind.RESIDUAL


# --- dispatch -----------------------------------------------------------------------


def test_dispatch_returns_element_resolver():
    """resolver_for(ELEMENT_DERIVE) yields the ElementDeriveResolver."""
    classes = _classify(_SUBBLOCK)
    assert isinstance(resolver_for(classes["<ln>"]), ElementDeriveResolver)


def test_resolver_requires_constraint():
    """Constructing the resolver without a constraint is a programming error."""
    from fandango.evolution.algorithm.tablao.classifier import FieldClass

    with pytest.raises(ValueError):
        ElementDeriveResolver(FieldClass(field="<ln>", kind=FieldKind.ELEMENT_DERIVE))


# --- end-to-end ---------------------------------------------------------------------


def test_every_block_framed_valid():
    """All decoded outputs satisfy the per-element forall (constructive, no search)."""
    out = _gen(_SUBBLOCK, 40)
    assert out and all(ok for _tree, ok in out)


def test_covers_multi_block_outputs():
    """The fix holds when an output has several blocks (not just the trivial one-block case)."""
    out = _gen(_SUBBLOCK, 40)
    multi = [
        tree
        for tree, _ok in out
        if len(tree.find_all_nodes(NonTerminal("<block>"))) >= 2
    ]
    assert multi, "expected some multi-block outputs"
    for tree in multi:
        for block in tree.find_all_nodes(NonTerminal("<block>")):
            ln = block.find_all_nodes(NonTerminal("<ln>"))[0]
            data = block.find_all_nodes(NonTerminal("<data>"))[0]
            assert str(ln) == chr(len(bytes(data)))


def test_not_routed_to_residual():
    """No field is RESIDUAL: the whole forall is satisfied constructively."""
    classes = _classify(_SUBBLOCK)
    assert all(fc.kind is not FieldKind.RESIDUAL for fc in classes.values())
