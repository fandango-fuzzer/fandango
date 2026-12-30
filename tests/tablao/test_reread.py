"""Reading a repaired value along the tree it was repaired from."""

import logging
import random

import pytest

from fandango import Fandango
from fandango.evolution.algorithm.tablao import producer
from fandango.evolution.algorithm.tablao.reread import reread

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
    tree, certain = reread(grammar, old, value)
    assert certain and tree is not None and bytes(tree) == value
    assert _shape(tree) == _shape(grammar.parse(value))


@pytest.mark.parametrize("value", [b"", b"X\x00\x01a", b"R\x00\x05ab", b"R\x02\x01a"])
def test_reads_no_value_the_grammar_does_not_derive(value):
    grammar = _grammar(_RECORD)
    old = grammar.parse(b"R\x00\x03xyz")
    assert reread(grammar, old, value) == (None, True)
    assert not value or grammar.parse(value) is None


def test_goes_back_where_the_first_way_does_not_get_through():
    """The walk takes "ab" for an <a>, or an "a" too many, and must give it back."""
    grammar = _grammar('<start> ::= <a>{0,3} "ab"\n<a> ::= "a" | "ab"\n')
    old = grammar.parse("aab")
    for value in ("ab", "aab", "aaab", "ababab", "abaab"):
        tree, _ = reread(grammar, old, value)
        assert tree is not None and str(tree) == value
    for value in ("a", "aa", "abababababab", "b"):
        assert reread(grammar, old, value) == (None, True)


def test_a_part_that_varies_in_length_ends_where_it_did():
    """Nothing but the old tree and the bytes themselves tells the name from what follows it."""
    grammar = _grammar(
        r"""
<start> ::= <size> <name> <pad> <data> <sum>
<size> ::= rb"[\x00-\xff]"
<name> ::= rb"[a-z]{1,40}"
<pad> ::= rb"[a-z]{0,3}"
<data> ::= <byte>{0,40}
<byte> ::= rb"[a-z]"
<sum> ::= rb"[\x00-\xff]{2}"
"""
    )
    parts = [b"\x01", b"name", b"", b"thecontent", b"\x00\x01"]
    old = grammar.parse(b"".join(parts))
    for child, part in zip(old.children, parts, strict=True):
        child.set_children(grammar.parse(part, start=child.symbol).children)
    longer = [b"\x09", b"name", b"", b"thecontentandsomemore", b"\x07\x08"]
    tree, _ = reread(grammar, old, b"".join(longer))
    assert tree is not None
    assert [bytes(child) for child in tree.children] == longer


def test_reads_text_terminals_in_bytes():
    grammar = _grammar(
        '<start> ::= "07" <digits> <name> b"\\x00"\n'
        "<digits> ::= r'[0-7]{3}'\n<name> ::= r'[a-z]{1,8}'\n"
    )
    old = grammar.parse(b"07123abc\x00")
    tree, _ = reread(grammar, old, b"07777abcdef\x00")
    assert tree is not None
    assert _shape(tree) == _shape(grammar.parse(b"07777abcdef\x00"))


def test_leaves_bits_to_the_parser():
    grammar = _grammar("<start> ::= <bit>{8}\n<bit> ::= 0 | 1\n")
    assert reread(grammar, grammar.fuzz(), b"a") == (None, False)


def test_gives_up_on_an_endless_search():
    """Left recursion never moves on, and the steps are bounded."""
    grammar = _grammar('<start> ::= <e>\n<e> ::= <e> "+" <e> | "1"\n')
    old = grammar.parse("1+1")
    tree, certain = reread(grammar, old, "1+1+1+1-")
    assert tree is None and not certain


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
        tree, certain = reread(*args)
        read.append(tree is not None)
        return tree, certain

    monkeypatch.setattr(producer, "reread", counted)
    random.seed(1)
    outputs = fan.fuzz(desired_solutions=10, algorithm="tablao")
    assert len(outputs) == 10 and all(bytes(t).endswith(b"END") for t in outputs)
    assert read and all(read)
