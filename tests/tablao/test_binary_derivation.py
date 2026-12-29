"""
Bytes-valued constructible constraints.

The producer must fix binary length/checksum fields by construction, the same way it fixes
decimal lengths, so that real formats (PNG chunk length + CRC32, BMP file size) are
reachable. The crux is byte fidelity: a derived `bytes` value
must be written as byte-typed terminals, not laundered through a latin-1 string that a byte
field would re-encode as UTF-8 (which corrupts every byte >= 0x80, e.g. most CRCs).

Covered:
  POSITIVE
    - length derivation: <length> == len(bytes(<data>)).to_bytes(4, 'big') holds byte-exact;
    - CRC32 derivation: <crc> == zlib.crc32(bytes(<data>)).to_bytes(4, 'big') holds, incl.
      outputs whose CRC contains high bytes (the regression that motivated bytes mode);
    - the sampler's output stream stays 100% valid over many outputs.
  NEGATIVE
    - a malformed (wrong-width / wrong-endian) length must NOT validate, so the positive
      results are not vacuous.
"""

from __future__ import annotations

import random
import zlib

from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler

from .fixtures import parse_spec


def _hard(constraints) -> list[Constraint]:
    return [c for c in constraints if isinstance(c, Constraint)]


def _generate(name: str, n: int, seed: int = 0):
    random.seed(seed)
    grammar, constraints = parse_spec(name)
    trees = list(PartitionSampler(grammar, constraints).generate(n))
    return trees, _hard(constraints)


def test_binary_length_is_valid_and_byte_exact():
    """Every output's 4-byte BE length equals the actual byte length of the data."""
    trees, hard = _generate("binary_length", 200)
    assert len(trees) == 200
    assert all(all(c.check(t) for c in hard) for t in trees)
    # Independent re-derivation: split the raw bytes into the 4-byte header + payload and
    # confirm the header is exactly len(payload) big-endian.
    for t in trees:
        raw = t.to_bytes()
        length, data = raw[:4], raw[4:]
        assert length == len(data).to_bytes(4, "big"), (length, len(data))


def test_binary_crc_is_valid_and_handles_high_bytes():
    """Every output's trailing CRC32 matches zlib.crc32 of the data, including high bytes."""
    trees, hard = _generate("binary_crc", 300)
    assert len(trees) == 300
    assert all(all(c.check(t) for c in hard) for t in trees)
    saw_high_byte = False
    for t in trees:
        raw = t.to_bytes()
        data, crc = raw[:-4], raw[-4:]
        assert crc == zlib.crc32(data).to_bytes(4, "big"), (crc, data)
        if any(b >= 0x80 for b in crc):
            saw_high_byte = True
    # The whole point of bytes mode: CRCs with bytes >= 0x80 must round-trip. With 300
    # random payloads this is overwhelmingly likely; assert we actually exercised it.
    assert saw_high_byte, (
        "expected at least one CRC with a high byte across 300 outputs"
    )


def test_binary_derivation_reproducible_under_seed():
    """Same seed -> identical binary outputs (bytes mode stays deterministic)."""

    def run():
        random.seed(123)
        grammar, constraints = parse_spec("binary_crc")
        return [
            t.to_bytes() for t in PartitionSampler(grammar, constraints).generate(40)
        ]

    assert run() == run()


def test_wrong_length_does_not_validate():
    """Negative control: a corrupted length must fail the constraint (results not vacuous)."""
    trees, hard = _generate("binary_length", 1)
    t = trees[0]
    raw = bytearray(t.to_bytes())
    # Flip the low length byte so the header no longer equals the payload length.
    raw[3] = (raw[3] + 1) % 256
    grammar, constraints = parse_spec("binary_length")
    reparsed = grammar.parse(bytes(raw))
    # If it still parses, the constraint must reject it; either outcome means "not valid".
    assert reparsed is None or not all(c.check(reparsed) for c in _hard(constraints))
