"""
Constructive length/cardinality resolution.

A `len(<f>) OP n` constraint pins a field's byte/char length. It must classify as
CARDINALITY (not DOMAIN, which samples values and cannot control length) and decode to a
value of exactly the mandated length. This is the capability behind fixed-size binary
fields (a 4-byte checksum, a 16-byte identifier) and structural-length constraints.
"""

import random

from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.classifier import FieldClassifier, FieldKind
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler
from fandango.language.parse.parse import parse


def _classify(spec):
    """Classify the (single) mode, mirroring the pipeline (analyzer splits conjunctions)."""
    _grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    modes = ConstraintAnalyzer(constraints).detect_modes()
    assert len(modes) == 1
    return FieldClassifier(list(modes[0].constraints)).classify()


def _gen(spec, n, seed=0):
    random.seed(seed)
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    gen = PartitionSampler(grammar, constraints)
    out = []
    for tree in gen.generate(n):
        out.append((tree.to_bytes(), all(c.check(tree) for c in constraints)))
    return out


_EXACT = (
    "<start> ::= <data>\n"
    "<data> ::= <byte>+\n"
    "<byte> ::= rb'[\\x00-\\xff]'\n"
    "where len(bytes(<data>)) == 4\n"
)


def test_length_eq_classifies_cardinality():
    """`len(bytes(<data>)) == 4` is CARDINALITY, not DOMAIN."""
    assert _classify(_EXACT)["<data>"].kind == FieldKind.CARDINALITY
    assert _classify(_EXACT)["<data>"].cardinality == ("==", 4)


def test_exact_length_produced():
    """Every output is exactly 4 bytes and satisfies the constraint."""
    out = _gen(_EXACT, 40)
    assert out and all(ok and len(raw) == 4 for raw, ok in out)


def test_greater_than_length():
    """`len > n` yields lengths strictly greater than n."""
    spec = (
        "<start> ::= <data>\n"
        "<data> ::= <byte>+\n"
        "<byte> ::= rb'[\\x00-\\xff]'\n"
        "where len(bytes(<data>)) > 3\n"
    )
    assert _classify(spec)["<data>"].kind == FieldKind.CARDINALITY
    out = _gen(spec, 20)
    assert out and all(ok and len(raw) > 3 for raw, ok in out)


def test_inequality_selects_a_feasible_grammar_alternative():
    """A nonempty alternative need not have the smallest satisfying length."""
    spec = (
        "<start> ::= <chunk>\n"
        "<chunk> ::= b'' | b'abcdefghijklmno'\n"
        "where len(bytes(<chunk>)) > 0\n"
    )
    out = _gen(spec, 40)
    assert out and all(ok and raw == b"abcdefghijklmno" for raw, ok in out)


def test_string_field_length():
    """Length resolution also works on a string (non-byte) repetition field."""
    spec = (
        "<start> ::= <word>\n"
        "<word> ::= <ch>+\n"
        "<ch> ::= r'[a-z]'\n"
        "where len(str(<word>)) == 5\n"
    )
    assert _classify(spec)["<word>"].kind == FieldKind.CARDINALITY
    out = _gen(spec, 20)
    assert out and all(ok and len(raw) == 5 for raw, ok in out)


def test_cardinality_with_derived_length_source():
    """A field can be both a CARDINALITY (its own length) and a derivation SOURCE.

    `<rdata>` has a fixed length AND feeds a binary length field `<rdlen>`. The SOURCE role
    must not block CARDINALITY classification; both must hold in the output.
    """
    spec = (
        "<start> ::= <rdlen> <rdata>\n"
        "<rdlen> ::= <byte> <byte>\n"
        "<rdata> ::= <byte>+\n"
        "<byte> ::= rb'[\\x00-\\xff]'\n"
        "where bytes(<rdlen>) == len(bytes(<rdata>)).to_bytes(2, 'big') "
        "and len(bytes(<rdata>)) == 16\n"
    )
    classes = _classify(spec)
    assert classes["<rdata>"].kind == FieldKind.CARDINALITY
    assert classes["<rdlen>"].kind == FieldKind.DERIVED
    out = _gen(spec, 30)
    assert out
    for raw, ok in out:
        assert ok
        assert int.from_bytes(raw[:2], "big") == 16
        assert len(raw[2:]) == 16
