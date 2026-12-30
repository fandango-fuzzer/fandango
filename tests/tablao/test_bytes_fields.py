"""
Resolvers keep raw bytes >= 0x80 in byte fields.

Regression: deciding bytes-vs-text from a field's current subtree treats
an empty repetition (`<hb>*`, no children) as text, so the cardinality resolver UTF-8 re-encoded
the bytes it built (a 4-byte field became 8 bytes). A field of bits that fill no whole byte has
no such value: what is computed from it reads its tree.
"""

from __future__ import annotations

import random

import pytest

from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.planner import Planner
from fandango.evolution.algorithm.tablao.producer import Producer
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler
from fandango.language.symbols.non_terminal import NonTerminal

from .fixtures import parse

_HIGH = "<hb> ::= rb'[\\x80-\\xff]'\n"


def _producer(spec: str, **kwargs) -> Producer:
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    plan = Planner(grammar).create_plans(
        ConstraintAnalyzer(constraints).detect_modes()
    )[0]
    return Producer(grammar, plan, **kwargs)


def test_cardinality_fills_an_empty_byte_repetition_with_raw_bytes(monkeypatch):
    spec = "<start> ::= b'L' <data>\n<data> ::= <hb>*\n" + _HIGH
    spec += "where len(bytes(<data>)) == 4\n"
    random.seed(0)
    # A one-node budget: the skeleton leaves <data> empty.
    monkeypatch.setattr(
        "fandango.evolution.algorithm.tablao.producer.fuzz_budget", lambda *_args: 1
    )
    producer = _producer(spec)
    for _ in range(20):
        raw = producer.produce_one().to_bytes()
        assert len(raw) == 5
        assert all(byte >= 0x80 for byte in raw[1:])


def test_cardinality_keeps_raw_bytes_with_a_fuzzed_skeleton():
    spec = "<start> ::= b'L' <data>\n<data> ::= <hb>*\n" + _HIGH
    spec += "where len(bytes(<data>)) == 16\n"
    random.seed(1)
    producer = _producer(spec)
    assert all(len(producer.produce_one().to_bytes()) == 17 for _ in range(20))


def test_copied_byte_field_keeps_raw_bytes():
    """A copy constraint between byte fields (a header field repeated elsewhere)."""
    spec = "<start> ::= <a> <b>\n<a> ::= <hb>{2}\n<b> ::= <hb>{2}\n" + _HIGH
    spec += "where bytes(<b>) == bytes(<a>)\n"
    random.seed(2)
    producer = _producer(spec)
    for _ in range(20):
        raw = producer.produce_one().to_bytes()
        assert len(raw) == 4 and raw[:2] == raw[2:]


_NIBBLES = (
    "<a> ::= <bit>{4}\n<b> ::= <bit>{4}\n<bit> ::= 0 | 1\n<sum> ::= rb'[\\x00-\\xff]'\n"
)


@pytest.mark.parametrize(
    "spec",
    [
        "<start> ::= <a> <b> <sum>\n"
        + _NIBBLES
        + "where bytes(<sum>) == bytes([int(<a>) + 1])\n",
        "<start> ::= <record>{1,3}\n<record> ::= <a> <b> <sum>\n"
        + _NIBBLES
        + "where forall <r> in <record>: bytes(<r>.<sum>) == bytes([int(<r>.<a>) + 1])\n",
    ],
    ids=["field", "element"],
)
def test_field_is_computed_from_bits_that_fill_no_byte(spec):
    """Four bits have no text and no bytes, but they have a number."""
    random.seed(3)
    producer = _producer(spec)
    for _ in range(20):
        raw = producer.produce_one().to_bytes()
        assert raw and all(
            raw[i + 1] == (raw[i] >> 4) + 1 for i in range(0, len(raw), 2)
        )


@pytest.mark.parametrize("bits", [4, 11, 13])
def test_a_field_takes_the_bits_of_another(bits: int):
    # The fields fill no whole bytes, and are rarely equal by chance.
    grammar, constraints = parse(
        f"<start> ::= <a> <b> <pad>\n<a> ::= <bit>{{{bits}}}\n<b> ::= <bit>{{{bits}}}\n"
        f"<pad> ::= <bit>{{{8 - 2 * bits % 8}}}\n<bit> ::= 0 | 1\n"
        "where int(<a>) == int(<b>)\n",
        use_stdlib=False,
        use_cache=False,
    )
    random.seed(1)
    sampler = PartitionSampler(grammar, constraints)
    values = set()
    for tree in sampler.generate(10):
        assert all(constraint.check(tree) for constraint in constraints)
        first, second = (
            tree.find_all_nodes(NonTerminal("<a>"))[0],
            tree.find_all_nodes(NonTerminal("<b>"))[0],
        )
        assert first.to_bits() == second.to_bits()
        values.add(first.to_bits())
    assert len(values) > 5
