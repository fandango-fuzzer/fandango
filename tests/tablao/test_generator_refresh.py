"""
Recompute `:=` generator outputs after resolution.

A bidirectional generator field encodes its value from a source subtree:

    <payload> ::= rb'[\\x00-\\xff]*' := zlib.compress(bytes(<raw>))
    <raw>     ::= <byte>{1,8}        := zlib.decompress(bytes(<payload>))

The generator output is computed at fuzz time from a freshly fuzzed source. When a resolver
then edits a field *inside* that source (here `<raw>` is length-pinned), the engine must
re-derive the generator output so the serialized bytes match the resolved source, and
recompute any length/CRC derived from those bytes. These tests assert that round-trip holds
on generated outputs, and that generator-free specs are untouched.
"""

import random
import zlib

from fandango.evolution.algorithm.tablao.sampler import PartitionSampler
from fandango.language.parse.parse import parse
from fandango.language.symbols.non_terminal import NonTerminal

# `<pixel>` (inside the generator source `<block>`) is length-pinned; `<lenfield>` is derived
# over the regenerated compressed bytes. A correct decode must satisfy both at once.
_ZLIB = (
    "<start> ::= <lenfield> <payload>\n"
    "<lenfield> ::= <byte> <byte> <byte> <byte>\n"
    "<payload> ::= rb'[\\x00-\\xff]*' := zlib.compress(bytes(<block>))\n"
    "<block> ::= b'\\x00' <pixel> := zlib.decompress(bytes(<payload>))\n"
    "<pixel> ::= <byte>{1,8}\n"
    "<byte> ::= rb'[\\x00-\\xff]'\n"
    "where <lenfield> == len(bytes(<payload>)).to_bytes(4, 'big')\n"
    "where len(bytes(<pixel>)) == 5\n"
    "import zlib\n"
)

# No generators: a length field derived from a free data field (must be unaffected).
_PLAIN = (
    "<start> ::= <lenfield> <data>\n"
    "<lenfield> ::= <byte> <byte> <byte> <byte>\n"
    "<data> ::= <byte>{1,8}\n"
    "<byte> ::= rb'[\\x00-\\xff]'\n"
    "where <lenfield> == len(bytes(<data>)).to_bytes(4, 'big')\n"
)


def _parse(spec):
    return parse(spec, use_stdlib=False, use_cache=False)


def _gen(spec, n, seed=0):
    random.seed(seed)
    grammar, constraints = _parse(spec)
    gen = PartitionSampler(grammar, constraints)
    return grammar, constraints, list(gen.generate(n))


def test_constrained_source_field_satisfied():
    """`<pixel>` (inside the generator source) is exactly 5 bytes in every decode."""
    grammar, constraints, trees = _gen(_ZLIB, 40)
    assert trees
    for t in trees:
        pixel = t.find_all_nodes(NonTerminal("<pixel>"))[0]
        assert len(bytes(pixel)) == 5


def test_output_matches_resolved_source():
    """The compressed `<payload>` decompresses back to the regenerated source block."""
    grammar, constraints, trees = _gen(_ZLIB, 40)
    for t in trees:
        payload = bytes(t.find_all_nodes(NonTerminal("<payload>"))[0])
        block = bytes(t.find_all_nodes(NonTerminal("<block>"))[0])
        assert zlib.decompress(payload) == block


def test_derived_length_over_regenerated_bytes():
    """`<lenfield>` equals the length of the *regenerated* payload, not the stale one."""
    grammar, constraints, trees = _gen(_ZLIB, 40)
    for t in trees:
        assert all(c.check(t) for c in constraints)


def test_variation_paths_stay_valid():
    """Across many outputs (resample/redecode fall back to full decode), all are valid."""
    grammar, constraints, trees = _gen(_ZLIB, 60)
    valid = sum(all(c.check(t) for c in constraints) for t in trees)
    assert valid == len(trees)


def test_generator_free_spec_unaffected():
    """A spec with no generators still decodes correctly (no-op refresh path)."""
    grammar, constraints, trees = _gen(_PLAIN, 40)
    assert trees
    for t in trees:
        assert all(c.check(t) for c in constraints)
