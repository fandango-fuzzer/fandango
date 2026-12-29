"""
Repair constraints (`where bytes(<x>) == repair(<x>)`, `repairs.py`).

One function makes and checks a field, so the tests look at both directions: what Tablao
generates is accepted when it is parsed, a broken input is not, and a function that cannot
work ends in an error that says why.
"""

import logging
import random
import zlib

import pytest

from fandango import Fandango
from fandango.constraints.constraint import Constraint
from fandango.errors import FandangoFailedError
from fandango.evolution.algorithm.tablao.producer import Producer
from fandango.evolution.algorithm.tablao.repairs import repair_of
from fandango.language.symbols.non_terminal import NonTerminal

from .fixtures import parse

_SPEC = r"""
import zlib
<start> ::= b"REC" <kind> <packed> <chunk>{1,3} <crc>
<kind> ::= b"\x00" | b"\x01" | b"\x02"
<packed> ::= b"\x00" | b"\x01"
<chunk> ::= <length> <data>
<length> ::= <byte>{2}
<data> ::= <byte>{int.from_bytes(bytes(<length>), "big")}
<crc> ::= <byte>{4}
<byte> ::= rb"[\x00-\xff]"
def crc(raw):
    return zlib.crc32(raw).to_bytes(4, "big")
def build(start, packed, data_of=lambda data: data):
    out = b"REC" + bytes(start.children[1]) + packed
    for chunk in start.children[3:-1]:
        data = data_of(bytes(chunk.children[1]))
        out += len(data).to_bytes(2, "big") + data
    return out
"""
_WHERE = "where bytes(<start>) == repair(<start>)\n"
# The function holds a rule of its own: an input of kind 2 is never packed.
_RULE = """
def repair(start):
    kind, packed = bytes(start.children[1]), bytes(start.children[2])
    raw = build(start, b"\\x00" if kind == b"\\x02" else packed)
    return raw + crc(raw)
"""


def _fandango(text):
    return Fandango(_SPEC + text, use_cache=False, logging_level=logging.CRITICAL)


def _repair(where):
    _grammar, constraints = parse(_SPEC + where, use_cache=False)
    (constraint,) = [c for c in constraints if "Repetition" not in type(c).__name__]
    return repair_of(constraint)


@pytest.mark.parametrize(
    "where, field, quantified",
    [
        ("where bytes(<start>) == crc(<start>)", "<start>", False),
        ("where crc(<start>) == bytes(<start>)", "<start>", False),
        ("where <start> == build(<start>, bytes(<start>))", "<start>", False),
        ("where forall <c> in <chunk>: bytes(<c>) == crc(<c>)", "<chunk>", True),
    ],
)
def test_repairs_are_recognized(where, field, quantified):
    repair = _repair(where)
    assert repair is not None
    assert repair.field == NonTerminal(field)
    assert repair.quantified is quantified


@pytest.mark.parametrize(
    "where",
    [
        "where bytes(<crc>) == crc(bytes(<kind>))",
        "where bytes(<start>) == crc(bytes(<start>) + bytes(<kind>))",
        "where bytes(<kind>) == bytes(<packed>)",
        "where bytes(<start>) != crc(<start>)",
        "where len(bytes(<start>)) == len(crc(<start>))",
        "where forall <c> in <chunk>: bytes(<c>.<length>) == crc(<c>)",
    ],
)
def test_other_constraints_are_no_repairs(where):
    assert _repair(where) is None


def test_generates_every_variant_the_repair_allows_and_parses_it():
    random.seed(1)
    fan = _fandango(_WHERE + _RULE)
    outputs = [bytes(t) for t in fan.fuzz(desired_solutions=10, algorithm="tablao")]
    variants = {(raw[3], raw[4]) for raw in outputs}
    assert variants == {(0, 0), (0, 1), (1, 0), (1, 1), (2, 0)}
    for raw in outputs:
        assert zlib.crc32(raw[:-4]).to_bytes(4, "big") == raw[-4:]
        assert list(fan.parse(raw))
        broken = raw[:-1] + bytes([raw[-1] ^ 1])
        assert not list(fan.parse(broken))


def test_a_draw_moved_to_another_class_is_given_up_at_once(monkeypatch):
    """The class of kind 2, packed has no input. Its draws settle no counts, which fills the
    chunks with up to thousands of bytes."""
    settled = []
    settle = Producer._settle_counts

    def record(self, ctx, rounds=4):
        settled.append(ctx.tree)
        return settle(self, ctx, rounds)

    monkeypatch.setattr(Producer, "_settle_counts", record)
    random.seed(1)
    list(_fandango(_WHERE + _RULE).fuzz(desired_solutions=5, algorithm="tablao"))
    assert settled
    assert all(
        (bytes(tree)[3], bytes(tree)[4]) != (2, 1) and tree.size() < 1000
        for tree in settled
    )


def test_a_repair_may_need_several_runs():
    """The function sets the checksum only once everything before it is as it should be."""
    fan = _fandango(
        _WHERE
        + """
def repair(start):
    raw = build(start, b"\\x00", lambda data: data[:20])
    return raw + (crc(raw) if bytes(start)[:-4] == raw else bytes(4))
"""
    )
    outputs = fan.fuzz(desired_solutions=6, algorithm="tablao")
    assert len(outputs) == 6
    assert all(c.check(t) for c in _hard(fan) for t in outputs)


def test_a_repair_that_raises_on_some_inputs_loses_only_these():
    fan = _fandango(
        _WHERE
        + """
def repair(start):
    if len(bytes(start.children[3].children[1])) % 3 == 0:
        raise KeyError("no entry")
    raw = build(start, bytes(start.children[2]))
    return raw + crc(raw)
"""
    )
    outputs = fan.fuzz(desired_solutions=10, algorithm="tablao")
    assert len(outputs) == 10
    assert all(int.from_bytes(bytes(t)[5:7], "big") % 3 for t in outputs)


@pytest.mark.parametrize(
    "body, reason",
    [
        ("return build(start, b'\\x00') + start.nope", "raises AttributeError"),
        ("build(start, b'\\x00')", "returns None, which is neither bytes nor a string"),
        ("return build(start, b'\\x00') + bytes(9)", "the grammar does not derive"),
        (
            "raw = build(start, b'\\x00', lambda data: data + b'x'); return raw + crc(raw)",
            "changes its own output",
        ),
    ],
)
def test_the_error_says_why_a_repair_cannot_work(body, reason):
    fan = _fandango(_WHERE + f"def repair(start):\n    {body}\n")
    with pytest.raises(FandangoFailedError) as error:
        fan.fuzz(desired_solutions=1, algorithm="tablao")
    assert "`bytes(<start>) == repair(<start>)`" in str(error.value)
    assert reason in str(error.value)


_CHUNK = """
def repair(chunk):
    data = bytes(chunk.children[1])[:9]
    return len(data).to_bytes(2, "big") + data
"""


def test_repairs_every_occurrence_by_itself(caplog):
    where = "where forall <c> in <chunk>: bytes(<c>) == repair(<c>)\n"
    random.seed(1)
    fan = _fandango(where + _CHUNK)
    with caplog.at_level(logging.WARNING, logger="fandango"):
        outputs = fan.fuzz(desired_solutions=12, algorithm="tablao")
    chunks = [
        [bytes(c) for c in t.find_all_nodes(NonTerminal("<chunk>"))] for t in outputs
    ]
    assert any(len(set(c)) > 1 for c in chunks)
    assert "of every other" not in caplog.text


def test_warns_if_occurrences_are_compared_with_each_other(caplog):
    """Without `forall`, the constraint holds for every pair of chunks."""
    random.seed(1)
    fan = _fandango("where bytes(<chunk>) == repair(<chunk>)\n" + _CHUNK)
    with caplog.at_level(logging.WARNING, logger="fandango"):
        fan.fuzz(desired_solutions=6, algorithm="tablao")
    assert (
        caplog.text.count("compares every <chunk> with the repair of every other") == 1
    )


def _hard(fan):
    return [c for c in fan.constraints if isinstance(c, Constraint)]
