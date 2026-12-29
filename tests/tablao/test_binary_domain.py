"""
Numeric domains over binary (multi-byte) fields.

A bound stated through `int.from_bytes(bytes(<f>), 'big'/'little')` must be treated as an
ordered numeric domain just like the decimal `int(<f>)` form, so that generated values
satisfy it (image dimensions).
"""

import random

from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler
from fandango.language.parse.parse import parse

_SPEC = (
    "<start> ::= <ttl>\n"
    "<ttl> ::= <byte> <byte> <byte> <byte>\n"
    "where int.from_bytes(bytes(<ttl>), 'big') < 2147483648\n"
)
_LIMIT = 2147483648  # 2**31, the bound of a signed 32-bit field


def _val(tree) -> int:
    return int.from_bytes(tree.to_bytes(), "big")


def _setup():
    grammar, constraints = parse(_SPEC, use_cache=False)
    hard = [c for c in constraints if isinstance(c, Constraint)]
    return grammar, hard, constraints


def test_interior_respects_binary_bound():
    """Interior values are all strictly below the binary upper bound (was unenforced before)."""
    random.seed(0)
    _g, hard, constraints = _setup()
    gen = PartitionSampler(_g, constraints)
    for tree in gen.generate(30):
        assert _val(tree) < _LIMIT
        assert all(c.check(tree) for c in hard)


def test_little_endian_bound_enforced():
    """The little-endian wrapper is recognized too (interior stays within bound)."""
    spec = (
        "<start> ::= <n>\n<n> ::= <byte> <byte>\n"
        "where int.from_bytes(bytes(<n>), 'little') <= 1000\n"
    )
    grammar, constraints = parse(spec, use_cache=False)
    hard = [c for c in constraints if isinstance(c, Constraint)]
    random.seed(3)
    gen = PartitionSampler(grammar, constraints)
    for tree in gen.generate(20):
        assert int.from_bytes(tree.to_bytes(), "little") <= 1000
        assert all(c.check(tree) for c in hard)


def test_signed_value_and_magnitude_bounds():
    """A signed byte value bounded through its magnitude (BMP's height: 1 to 4 rows, negative
    for top-down) takes values of both signs, each within the magnitude bounds."""
    from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer
    from fandango.evolution.algorithm.tablao.planner import Planner
    from fandango.evolution.algorithm.tablao.producer import Producer

    spec = (
        "<start> ::= <height>\n"
        "<height> ::= <byte> <byte> <byte> <byte>\n"
        "where abs(int.from_bytes(bytes(<height>), 'little', signed=True)) >= 1\n"
        "where abs(int.from_bytes(bytes(<height>), 'little', signed=True)) <= 4\n"
    )
    random.seed(0)
    grammar, constraints = parse(spec, use_cache=False)
    (mode,) = ConstraintAnalyzer(constraints).detect_modes()
    producer = Producer(grammar, Planner(grammar).create_plan(mode))
    values = {
        int.from_bytes(producer.produce_one().to_bytes(), "little", signed=True)
        for _ in range(40)
    }
    assert values <= {-4, -3, -2, -1, 1, 2, 3, 4}
    assert min(values) < 0 < max(values)
