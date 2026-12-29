"""
Resolvers keep raw bytes >= 0x80 in byte fields.

Regression: deciding bytes-vs-text from a field's current subtree treats
an empty repetition (`<hb>*`, no children) as text, so the cardinality resolver UTF-8 re-encoded
the bytes it built (a 4-byte field became 8 bytes).
"""

from __future__ import annotations

import random

from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.planner import Planner
from fandango.evolution.algorithm.tablao.producer import Producer
from fandango.language.parse.parse import parse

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
