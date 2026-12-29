"""Reading a repaired value along the tree it was repaired from."""

import logging
import random

import pytest

from fandango import Fandango
from fandango.evolution.algorithm.tablao import producer
from fandango.evolution.algorithm.tablao.reread import reread, underivable

_RECORD = r"""
<start> ::= b"R" <kind> <chunk>{1,3} <end>?
<kind> ::= b"\x00" | b"\x01" <extra>
<extra> ::= <byte>
<chunk> ::= <length> <data>
<length> ::= <byte>
<data> ::= <byte>{int.from_bytes(bytes(<length>), "big")}
<end> ::= b"END"
<byte> ::= rb"[\x00-\xff]"
"""


def _grammar(spec):
    return Fandango(
        spec, use_stdlib=False, use_cache=False, logging_level=logging.CRITICAL
    ).grammar


def _shape(tree):
    """A tree with its repetitions numbered from 0, to compare two of them."""
    seen: dict = {}

    def of(node):
        origins = [
            (r[0], seen.setdefault(r[:2], len(seen)), r[2])
            for r in node.origin_repetitions
        ]
        return repr(node.symbol), origins, [of(child) for child in node.children]

    return of(tree)


@pytest.mark.parametrize(
    "value",
    [
        b"R\x00\x02ab",  # as the old tree, with other content
        b"R\x00\x00",  # a count of 0
        b"R\x00\x01a\x03abc",  # one chunk more
        b"R\x01x\x02ab",  # the other alternative
        b"R\x00\x02abEND",  # the optional part
    ],
)
def test_reads_the_tree_the_parser_builds(value):
    grammar = _grammar(_RECORD)
    old = grammar.parse(b"R\x00\x03xyz")
    tree = reread(grammar, old, value)
    assert tree is not None and bytes(tree) == value
    assert _shape(tree) == _shape(grammar.parse(value))


@pytest.mark.parametrize("value", [b"", b"X\x00\x01a", b"R\x00\x05ab", b"R\x02\x01a"])
def test_reads_no_value_the_grammar_does_not_derive(value):
    grammar = _grammar(_RECORD)
    old = grammar.parse(b"R\x00\x03xyz")
    assert reread(grammar, old, value) is None
    assert not value or grammar.parse(value) is None


def test_says_a_value_cannot_fit_only_if_no_other_way_was_left():
    grammar = _grammar('<start> ::= <a>{0,3} "ab"\n<a> ::= "a" | "ab"\n')
    old = grammar.parse("aab")
    # The walk takes "ab" for an <a>, or an "a" too many, and finds no "ab" after it.
    assert grammar.parse("aaab") is not None
    assert not underivable(grammar, old, "aaab")
    fixed = _grammar('<start> ::= <a> "b"\n<a> ::= "a" | "c"\n')
    assert underivable(fixed, fixed.parse("ab"), "xb")
    assert not underivable(fixed, fixed.parse("ab"), "cb")


def test_leaves_generators_and_bits_to_the_parser():
    grammar = _grammar('<start> ::= <a>\n<a> ::= "a" | "b" := "a"\n')
    assert reread(grammar, grammar.fuzz(), "a") is None
    grammar = _grammar("<start> ::= <bit>{8}\n<bit> ::= 0 | 1\n")
    assert reread(grammar, grammar.fuzz(), b"a") is None


def test_repairs_do_not_parse_the_whole_input(monkeypatch):
    spec = _RECORD + (
        "where bytes(<start>) == repair(<start>)\n"
        "def repair(start):\n"
        "    out = b''.join(bytes(c) for c in start.children[:2])\n"
        "    for c in start.children[2:]:\n"
        "        if c.symbol.name() == '<chunk>':\n"
        "            data = bytes(c.children[1])[:9]\n"
        "            out += bytes([len(data)]) + data\n"
        "    return out + b'END'\n"
    )
    fan = Fandango(
        spec, use_stdlib=False, use_cache=False, logging_level=logging.CRITICAL
    )
    read = []

    def counted(*args):
        tree = reread(*args)
        read.append(tree is not None)
        return tree

    monkeypatch.setattr(producer, "reread", counted)
    random.seed(1)
    outputs = fan.fuzz(desired_solutions=10, algorithm="tablao")
    assert len(outputs) == 10 and all(bytes(t).endswith(b"END") for t in outputs)
    assert read and all(read)
