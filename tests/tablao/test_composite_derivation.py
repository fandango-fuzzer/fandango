"""
Deriving over a COMPOSITE source.

A binary length/CRC field is commonly derived over a structured block:
`bytes(<crc>) == zlib.crc32(bytes(<chunk>)).to_bytes(4, 'big')` where `<chunk>` nests its
own constrained leaves (`<ctype>` etc.). The constraint only names `<chunk>`, so without
extra handling the planner is free to order/compute the CRC *before* a nested leaf is
written, and the resolver would read a stale cached value of `<chunk>`, producing a CRC
over the chunk's pre-resolution bytes. The planner expands a composite source to its nested
resolved fields (extra ordering + redecode edges) and flags the composite as a live-read
source (never cached).

These tests pin the byte-exact correctness end to end (producer, sampler, and a
disjunctive multi-class variant).
"""

import random
import zlib

import pytest

from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.planner import Planner
from fandango.evolution.algorithm.tablao.producer import Producer
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler
from fandango.language.parse.parse import parse

_BYTE = "<byte> ::= rb'[\\x00-\\xff]'\n"

# A CRC over a composite <chunk> whose <ctype> leaf is independently pinned to a constant.
_DERIVED_LEAF = (
    "<start> ::= <chunk> <crc>\n"
    "<chunk> ::= <ctype> <payload>\n"
    "<ctype> ::= <byte>\n"
    "<payload> ::= <byte> <byte>\n"
    "<crc> ::= <byte>{4}\n"
    + _BYTE
    + "where bytes(<ctype>) == b'\\x09'\n"
    + "where bytes(<crc>) == zlib.crc32(bytes(<chunk>)).to_bytes(4, 'big')\n"
    + "import zlib\n"
)

# Same shape, but the leaf is a DOMAIN membership (binary colour-type style discriminant).
_MEMBERSHIP_LEAF = (
    "<start> ::= <chunk> <crc>\n"
    "<chunk> ::= <ctype> <payload>\n"
    "<ctype> ::= <byte>\n"
    "<payload> ::= <byte> <byte>\n"
    "<crc> ::= <byte>{4}\n"
    + _BYTE
    + "where bytes(<ctype>) in [b'\\x02', b'\\x06']\n"
    + "where bytes(<crc>) == zlib.crc32(bytes(<chunk>)).to_bytes(4, 'big')\n"
    + "import zlib\n"
)


def _parse(spec):
    return parse(spec, use_stdlib=False, use_cache=False)


def _crc_holds(tree) -> bool:
    raw = tree.to_bytes()
    chunk, crc = raw[:-4], raw[-4:]
    return crc == zlib.crc32(chunk).to_bytes(4, "big")


def test_composite_source_planned_after_its_leaf():
    """The CRC is ordered after the nested leaf, the leaf is an extra dep, chunk is live-read."""
    grammar, constraints = _parse(_DERIVED_LEAF)
    plan = Planner(grammar).create_plans(
        ConstraintAnalyzer(constraints).detect_modes()
    )[0]
    assert plan.order.index("<ctype>") < plan.order.index("<crc>")
    assert "<ctype>" in plan.extra_dependencies.get("<crc>", frozenset())
    assert "<chunk>" in plan.live_sources


def test_producer_crc_over_composite_is_byte_exact():
    """The one-shot producer never emits a stale CRC (every seed is byte-exact)."""
    random.seed(0)
    grammar, constraints = _parse(_DERIVED_LEAF)
    plan = Planner(grammar).create_plans(
        ConstraintAnalyzer(constraints).detect_modes()
    )[0]
    producer = Producer(grammar, plan)
    for _ in range(60):
        tree = producer.produce_one()
        assert tree.to_bytes()[0] == 0x09  # leaf still pinned
        assert _crc_holds(tree)
        assert all(c.check(tree) for c in constraints)


@pytest.mark.parametrize("spec", [_DERIVED_LEAF, _MEMBERSHIP_LEAF])
def test_sampler_crc_over_composite_stays_valid(spec):
    """The partition sampler's outputs keep the CRC byte-exact too, not only the producer's."""
    random.seed(1)
    grammar, constraints = _parse(spec)
    gen = PartitionSampler(grammar, constraints)
    for tree in gen.generate(80):
        assert _crc_holds(tree)
        assert all(c.check(tree) for c in constraints)


def test_disjunctive_classes_with_composite_crc():
    """Two byte-discriminated classes, each carrying a CRC over its own composite chunk."""
    random.seed(2)
    spec = (
        "<start> ::= <chunk> <crc>\n"
        "<chunk> ::= <ctype> <payload>\n"
        "<ctype> ::= <byte>\n"
        "<payload> ::= <byte> <byte>\n"
        "<crc> ::= <byte>{4}\n"
        + _BYTE
        + "where (bytes(<ctype>) == b'\\x02' "
        + "and bytes(<crc>) == zlib.crc32(bytes(<chunk>)).to_bytes(4, 'big')) \\\n"
        + "   or (bytes(<ctype>) == b'\\x06' "
        + "and bytes(<crc>) == zlib.crc32(bytes(<chunk>)).to_bytes(4, 'big'))\n"
        + "import zlib\n"
    )
    grammar, constraints = _parse(spec)
    gen = PartitionSampler(grammar, constraints)
    assert gen.num_classes == 2
    seen = set()
    for tree in gen.generate(80):
        assert _crc_holds(tree)
        assert all(c.check(tree) for c in constraints)
        seen.add(tree.to_bytes()[0])
    assert seen == {0x02, 0x06}  # both classes exercised, both CRC-valid
