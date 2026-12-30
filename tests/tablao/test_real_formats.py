"""Shapes that the specifications of real formats have (Fanbase's AR, GIF, HEIC, MP3, OGG, PNG
and TAR), each cut down to the few rules that Tablao once could not produce."""

import random
from typing import cast

import pytest

from fandango.evolution.algorithm.tablao.inference import _base, infer_partition
from fandango.evolution.algorithm.tablao.resolvers.base import GenerationContext
from fandango.evolution.algorithm.tablao.resolvers.cardinality import (
    built_to_length,
    length_range,
)
from fandango.evolution.algorithm.tablao.resolvers.construct import Constructor, Tally
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.symbols.non_terminal import NonTerminal

from .fixtures import parse

_BYTE = "<byte> ::= rb'[\\x00-\\xff]'\n"
_BITS = "<byte> ::= <bit>{8}\n<bit> ::= 0 | 1\n"


def _outputs(spec: str, count: int = 12, seed: int = 0):
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    random.seed(seed)
    trees = list(PartitionSampler(grammar, constraints).generate(count))
    assert len(trees) == count
    for tree in trees:
        assert all(c.check(tree) for c in constraints), bytes(tree)
    return trees


def test_a_choice_may_mix_text_and_byte_literals():
    # HEIC: `"\x00" | b"\xff"`. The least of the two is the choice's boundary value.
    grammar, _ = parse(
        '<start> ::= <kind>\n<kind> ::= b"\\xff" | "\\x00" | "A"\n', use_stdlib=False
    )
    alternatives = cast(Alternative, grammar.rules[NonTerminal("<kind>")]).alternatives
    assert _base(grammar, alternatives) == 1


def test_a_size_that_a_checksum_covers_is_computed_for_each_member():
    # TAR: the checksum of a member reads its size, which is computed itself.
    trees = _outputs(
        "<start> ::= <entry>{1,4}\n<entry> ::= <size> <sum> <data>\n"
        "<size> ::= <byte>\n<sum> ::= <byte>\n<data> ::= <byte>{0,9}\n"
        + _BYTE
        + "where "
        "forall <e> in <entry>: bytes(<e>.<size>) == bytes([len(bytes(<e>.<data>))])\n"
        "where forall <e> in <entry>: bytes(<e>.<sum>) == "
        "bytes([sum(bytes(<e>.<size>) + bytes(<e>.<data>)) % 256])\n"
    )
    sizes = {
        bytes(size)[0]
        for t in trees
        for size in t.find_all_nodes(NonTerminal("<size>"))
    }
    assert len(sizes) > 3


def test_the_length_of_a_member_field_counts_as_the_constraint_does():
    # OGG: `len(<c>.<vendor>)` is the number of the vendor's children, not of its bytes.
    _outputs(
        "<start> ::= <c>{1,3}\n<c> ::= <n> <vendor>\n<n> ::= <byte>\n"
        "<vendor> ::= <pair>{0,5}\n<pair> ::= <byte> <byte>\n" + _BYTE + "where "
        "forall <x> in <c>: bytes(<x>.<n>) == bytes([len(<x>.<vendor>)])\n"
    )


def test_a_generator_without_an_inverse_keeps_its_sources():
    # GIF: the output is computed from a tree that cannot be read back from it.
    trees = _outputs(
        "<start> ::= <out>\n<out> ::= <byte>{2,9} := packed(<raw>)\n"
        "<raw> ::= <n> <data>\n<n> ::= <byte>\n<data> ::= <byte>{1,5}\n"
        + _BYTE
        + "where "
        "bytes(<n>)[0] == len(bytes(<data>))\n"
        "def packed(raw):\n    return bytes(raw)[:1] + bytes(b ^ 1 for b in bytes(raw)[1:])\n"
    )
    assert all(len(bytes(tree)) == bytes(tree)[0] + 1 for tree in trees)


@pytest.mark.parametrize("byte", [_BYTE, _BITS], ids=["bytes", "bits"])
def test_a_constraint_without_a_quantifier_holds_for_every_pair(byte: str):
    # MP3: every length is compared with every data field, so all of them must agree.
    trees = _outputs(
        "<start> ::= <frame>{3}\n<frame> ::= <n> <data>\n<n> ::= <byte>\n"
        "<data> ::= <byte>{1,30}\n"
        + byte
        + "where bytes(<n>)[0] == len(bytes(<data>))\n"
    )
    assert len({bytes(tree)[0] for tree in trees}) > 3


@pytest.mark.parametrize("byte", [_BYTE, _BITS], ids=["bytes", "bits"])
def test_a_table_and_an_index_into_it(byte: str):
    # GIF: the table's length is a power of two times three, and the index stays below it.
    _outputs(
        "<start> ::= <packed> <index> <table>\n<packed> ::= <byte>\n<index> ::= <byte>\n"
        "<table> ::= <rgb>{2,256}\n<rgb> ::= <byte> <byte> <byte>\n" + byte + "where "
        "len(bytes(<table>)) == 3 * (2 ** ((bytes(<packed>)[0] & 7) + 1)) and "
        "bytes(<index>)[0] < len(bytes(<table>)) // 3\n",
        count=6,
    )


_MEMBER = (
    "where int(str(<size>)) == len(str(<data>))\n"
    "where len(str(<digits>)) + len(str(<spaces>)) == 10\n"
    "where ((len(str(<data>)) % 2 == 0 and len(str(<pad>)) == 0) or "
    "(len(str(<data>)) % 2 == 1 and len(str(<pad>)) == 1))\n"
)


def test_a_padded_number_states_the_length_of_padded_data():
    # AR: a size is up to three digits and spaces to a width of ten; data has an even length.
    trees = _outputs(
        "<start> ::= <size> <data> <pad>\n<size> ::= <digits> <spaces>\n"
        "<digits> ::= rb'[0-9]{1,3}'\n<spaces> ::= rb' {7,9}'\n"
        "<data> ::= rb'[\\x00-\\xff]{0,24}'\n<pad> ::= b'' | b'\\n'\n" + _MEMBER,
        count=120,
    )
    lengths = {int(bytes(tree)[:10]) for tree in trees}
    assert {n % 2 for n in lengths} == {0, 1} and max(lengths) > 20  # beyond 20 rounds


def test_kinds_are_told_apart_though_the_modes_exceed_the_budget():
    # AR: each kind has a padding rule of its own, so there are 2 ** 6 modes. Within one kind
    # only two of them differ.
    kinds = range(6)
    spec = "<start> ::= " + " | ".join(f"<k{i}>" for i in kinds) + "\n"
    for i in kinds:
        spec += f"<k{i}> ::= b'{i}' <d{i}> <p{i}>\n<d{i}> ::= rb'[a-z]{{0,9}}'\n"
        spec += f"<p{i}> ::= b'' | b'.'\n"
        spec += (
            f"where ((len(str(<d{i}>)) % 2 == 0 and len(str(<p{i}>)) == 0) or "
            f"(len(str(<d{i}>)) % 2 == 1 and len(str(<p{i}>)) == 1))\n"
        )
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    random.seed(0)
    classes, report = infer_partition(grammar, constraints)
    assert report.constraint_modes == 64
    assert len(classes) == 12 and "<start>" in report.split_symbols
    trees = _outputs(spec, count=12)
    assert {bytes(tree)[:1] for tree in trees} == {b"%d" % i for i in kinds}


@pytest.mark.parametrize(
    "rule, as_bytes, low, high",
    [
        ("rb'[A-Z][a-z]{3,40}'", True, 4, 41),
        ("b'x' | b'xyz'", True, 1, 3),
        ("b'ab'{2,5}", True, 4, 10),
        ("rb'a+'", True, 1, None),
        ("b'x' <a>?", True, 1, None),
        ("(0 | 1){16}", True, 2, 2),
        ("'\u00e9'", False, 1, 1),
        ("'\u00e9'", True, 2, 2),
    ],
)
def test_the_lengths_a_field_can_have(rule: str, as_bytes: bool, low: int, high):
    grammar, _ = parse(f"<start> ::= <a>\n<a> ::= {rule}\n", use_stdlib=False)
    assert length_range(grammar, NonTerminal("<a>"), as_bytes) == (low, high)


@pytest.mark.parametrize("length", [4, 21, 30, 41])
def test_a_field_is_built_at_a_length_beyond_twenty_rounds(length: int):
    grammar, _ = parse(
        "<start> ::= <a>\n<a> ::= rb'[A-Z][a-z]{3,40}'\n", use_stdlib=False
    )
    symbol = NonTerminal("<a>")
    random.seed(0)
    made = built_to_length(grammar, symbol, length, as_bytes=True)
    assert made is not None and len(bytes(made)) == length
    assert grammar.parse(bytes(made), start=symbol) is not None
    assert built_to_length(grammar, symbol, 42, as_bytes=True) is None


def test_members_are_repaired_one_at_a_time_without_a_search():
    # AR: the size, its padding and the data's parity are tied within each member.
    grammar, constraints = parse(
        "<start> ::= <m>{1,5}\n<m> ::= <size> <data> <pad>\n<size> ::= <digits> <spaces>\n"
        "<digits> ::= rb'[0-9]{1,3}'\n<spaces> ::= rb' {7,9}'\n"
        "<data> ::= rb'[a-z]{0,24}'\n<pad> ::= b'' | b'.'\n"
        "where forall <x> in <m>: int(str(<x>.<size>)) == len(str(<x>.<data>))\n"
        "where forall <x> in <size>: "
        "len(str(<x>.<digits>)) + len(str(<x>.<spaces>)) == 10\n"
        "where forall <x> in <m>: "
        "((len(str(<x>.<data>)) % 2 == 0 and len(str(<x>.<pad>)) == 0) or "
        "(len(str(<x>.<data>)) % 2 == 1 and len(str(<x>.<pad>)) == 1))\n",
        use_stdlib=False,
        use_cache=False,
    )
    rules = tuple(constraints)
    moves = Constructor(rules, lambda _field: True, lambda _field: rules)
    random.seed(0)
    solved, members = 0, []
    for _ in range(20):
        ctx = GenerationContext(grammar, grammar.fuzz("<start>"))
        if moves.construct(ctx, lambda: False, {}):
            assert all(c.check(ctx.tree) for c in constraints)
            solved += 1
            members += ctx.nodes_of("<m>")
    assert solved >= 15 and len(members) > solved
    assert len({int(bytes(m)[:10]) for m in members}) > 10


def test_a_number_is_set_for_an_inequality_too():
    grammar, constraints = parse(
        "<start> ::= <n>{1,4}\n<n> ::= rb'[0-9]{3}'\n"
        "where forall <x> in <n>: int(str(<x>)) < 200\n",
        use_stdlib=False,
        use_cache=False,
    )
    rules = tuple(constraints)
    moves = Constructor(rules, lambda _field: True, lambda _field: rules)
    random.seed(0)
    numbers = set()
    for _ in range(20):
        ctx = GenerationContext(grammar, grammar.fuzz("<start>"))
        assert moves.construct(ctx, lambda: False, {})
        numbers |= {int(bytes(n)) for n in ctx.nodes_of("<n>")}
    assert max(numbers) < 200 and len(numbers) > 10


def test_the_search_is_bounded_only_where_no_draw_succeeds():
    # A length that is odd and even at once: no move meets both rules.
    grammar, constraints = parse(
        "<start> ::= <a>\n<a> ::= rb'[a-z]{0,9}'\n"
        "where len(str(<a>)) % 2 == 0\nwhere len(str(<a>)) % 2 == 1\n",
        use_stdlib=False,
        use_cache=False,
    )
    rules = tuple(constraints)
    random.seed(0)

    def steps(found_at: int | None) -> list[int | None]:
        moves = Constructor(rules, lambda _field: True, lambda _field: rules)
        bounds = []
        tally: Tally = {}
        for draw in range(18):
            ctx = GenerationContext(grammar, grammar.fuzz("<start>"))
            assert not moves.construct(ctx, lambda: False, tally)
            bounds.append(moves.steps)
            if draw == found_at:
                moves.found()
        return bounds

    bounds = steps(None)
    assert [i for i, bound in enumerate(bounds) if bound is None] == [8, 16]
    assert bounds[0] is not None and bounds[3] is not None and bounds[3] < bounds[0]
    assert steps(1)[2:] == [None] * 16


def test_kinds_are_told_apart_by_what_a_valid_input_allows():
    # AR: read without its constraints, an archive in an archive is some members of a plain
    # one. The sizes rule that out, and only the nested kind has padding rules.
    parts = range(4)
    spec = (
        "<start> ::= <plain> | <nested> | <other>\n<plain> ::= <member>{1,8}\n"
        "<member> ::= <n> <data>\n<n> ::= rb'[0-9]'\n<data> ::= rb'[a-z.]{0,9}'\n"
        "<other> ::= b'-' <data>\n<size> ::= rb'[0-9]'\n<inner> ::= rb'0z[a-z]{0,6}'\n"
        "<nested> ::= <size> <inner>" + "".join(f" <part{i}>" for i in parts) + "\n"
        "where forall <m> in <member>: int(str(<m>.<n>)) == len(str(<m>.<data>))\n"
        "where int(str(<size>)) == len(str(<inner>)) + 1\n"
    )
    for i in parts:
        spec += f"<part{i}> ::= b'0' <d{i}> <p{i}>\n<d{i}> ::= rb'[a-z]{{0,9}}'\n"
        spec += f"<p{i}> ::= b'' | b'.'\n"
        spec += (
            f"where ((len(str(<d{i}>)) % 2 == 0 and len(str(<p{i}>)) == 0) or "
            f"(len(str(<d{i}>)) % 2 == 1 and len(str(<p{i}>)) == 1))\n"
        )
    grammar, constraints = parse(spec, use_stdlib=False, use_cache=False)
    random.seed(0)
    classes, report = infer_partition(grammar, constraints)
    assert report.constraint_modes == 16
    assert "<start>" in report.split_symbols and len(classes) <= 32
    kinds = {
        cast(NonTerminal, t.children[0].symbol).name() for t in _outputs(spec, count=6)
    }
    assert kinds == {"<plain>", "<nested>", "<other>"}
