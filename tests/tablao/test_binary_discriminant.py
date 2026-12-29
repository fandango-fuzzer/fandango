"""
Bytes-constant equality as a derivation.

`bytes(<f>) == b'\\x00\\x01'` pins a byte field to an exact constant; `bytes(<len>) ==
len(bytes(<data>)).to_bytes(2, 'big')` derives a binary length. Both rely on `bytes(X)`
being in the invertible-wrapper whitelist so they classify as DERIVED (constructive)
rather than DOMAIN/RESIDUAL. This is the engine capability behind binary record-type
classes (e.g. BMP, where the 2-byte bit count selects the colour masks).
"""

import random

from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
from fandango.evolution.algorithm.tablao.classifier import FieldClassifier, FieldKind
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler
from fandango.language.parse.parse import parse

# Two binary record-type classes, discriminated by a 2-byte TYPE constant, each with a
# binary length field derived from its data.
_BINARY_CLASSES = (
    "<start> ::= <rtype> <rdlen> <rdata>\n"
    "<rtype> ::= <byte> <byte>\n"
    "<rdlen> ::= <byte> <byte>\n"
    "<rdata> ::= <byte>+\n"
    "<byte> ::= rb'[\\x00-\\xff]'\n"
    "where (bytes(<rtype>) == b'\\x00\\x01' "
    "and bytes(<rdlen>) == len(bytes(<rdata>)).to_bytes(2, 'big')) \\\n"
    "   or (bytes(<rtype>) == b'\\x00\\x1c' "
    "and bytes(<rdlen>) == len(bytes(<rdata>)).to_bytes(2, 'big'))\n"
)


def _parse():
    return parse(_BINARY_CLASSES, use_stdlib=False, use_cache=False)


def test_bytes_constant_and_length_classify_derived():
    """The 2-byte discriminant and the binary length field are both DERIVED, not DOMAIN."""
    _grammar, constraints = _parse()
    modes = ConstraintAnalyzer(constraints).detect_modes()
    assert len(modes) == 2
    for mode in modes:
        kinds = {
            f: fc.kind
            for f, fc in FieldClassifier(list(mode.constraints)).classify().items()
        }
        assert kinds["<rtype>"] == FieldKind.DERIVED
        assert kinds["<rdlen>"] == FieldKind.DERIVED


def test_discriminant_decodes_to_exact_constant_bytes():
    """Every output's TYPE field equals one of the class constants, exactly."""
    random.seed(0)
    grammar, constraints = _parse()
    gen = PartitionSampler(grammar, constraints)
    assert gen.num_classes == 2
    seen = set()
    for tree in gen.generate(60):
        raw = tree.to_bytes()
        rtype = raw[:2]
        rdlen = int.from_bytes(raw[2:4], "big")
        rdata = raw[4:]
        assert rtype in (b"\x00\x01", b"\x00\x1c")  # exact discriminant
        assert rdlen == len(rdata)  # derived binary length matches the actual bytes
        seen.add(rtype)
    assert seen == {b"\x00\x01", b"\x00\x1c"}  # both classes are exercised


def test_bytes_membership_classifies_domain_and_decodes_to_a_member():
    """`bytes(<f>) in [b'..', ...]` is DOMAIN and every output is one of the literal members.

    The numeric membership path cannot represent byte literals, and blind rejection sampling
    almost never lands a specific multi-byte tag, so the DomainResolver samples the bytes set
    directly. Without that path this field is effectively unsatisfiable (0% valid).
    """
    random.seed(2)
    spec = (
        "<start> ::= <tag> <rest>\n"
        "<tag> ::= <byte> <byte>\n"
        "<rest> ::= <byte>*\n"
        "<byte> ::= rb'[\\x00-\\xff]'\n"
        "where bytes(<tag>) in [b'\\x00\\x01', b'\\x00\\x02', b'\\xff\\xfe']\n"
    )
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    classes = FieldClassifier(constraints).classify()
    assert classes["<tag>"].kind == FieldKind.DOMAIN
    gen = PartitionSampler(grammar, constraints)
    members = {b"\x00\x01", b"\x00\x02", b"\xff\xfe"}
    seen = set()
    for tree in gen.generate(60):
        assert all(c.check(tree) for c in constraints)  # every output valid
        tag = tree.to_bytes()[:2]
        assert (
            tag in members
        )  # exactly a literal member, never a rejection-sampled near-miss
        seen.add(tag)
    assert len(seen) >= 2  # the resolver samples across the set, not one fixed member


def test_bytes_membership_classes_are_disjoint_and_balanced():
    """A disjunction of bytes memberships forms classes, each decoding to its own member set."""
    random.seed(3)
    spec = (
        "<start> ::= <tag> <rest>\n"
        "<tag> ::= <byte>\n"
        "<rest> ::= <byte>*\n"
        "<byte> ::= rb'[\\x00-\\xff]'\n"
        "where bytes(<tag>) in [b'\\x01', b'\\x02'] "
        "or bytes(<tag>) in [b'\\x80', b'\\x81']\n"
    )
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    gen = PartitionSampler(grammar, constraints)
    # Membership sets are normalized into one mode per member.
    assert gen.num_classes == 4
    tags = []
    for tree in gen.generate(60):
        assert all(c.check(tree) for c in constraints)
        tags.append(tree.to_bytes()[:1])
    assert sorted(set(tags)) == [b"\x01", b"\x02", b"\x80", b"\x81"]
    assert gen.class_outputs() == [15, 15, 15, 15]


def test_single_bytes_constant_is_one_derived_field():
    """A lone `bytes(<f>) == const` (no disjunction) derives the field to the constant."""
    random.seed(1)
    spec = (
        "<start> ::= <tag> <rest>\n"
        "<tag> ::= <byte> <byte>\n"
        "<rest> ::= <byte>+\n"
        "<byte> ::= rb'[\\x00-\\xff]'\n"
        "where bytes(<tag>) == b'\\xca\\xfe'\n"
    )
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    classes = FieldClassifier(constraints).classify()
    assert classes["<tag>"].kind == FieldKind.DERIVED
    gen = PartitionSampler(grammar, constraints)
    for tree in gen.generate(20):
        assert tree.to_bytes()[:2] == b"\xca\xfe"
