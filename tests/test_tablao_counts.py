"""Computed repetition counts and child-count constraints in the Tablao sampler."""

import random

from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.analyzer import Mode
from fandango.evolution.algorithm.tablao.fold import child_counts, fold_mode
from fandango.evolution.algorithm.tablao.inference import specialize
from fandango.evolution.algorithm.tablao.producer import repetition_bounds
from fandango.evolution.algorithm.tablao.sampler import (
    PartitionSampler,
    _EmptyCounts,
    _meets,
)
from fandango.language.grammar import nodes
from fandango.language.parse.parse import parse
from fandango.language.symbols.non_terminal import NonTerminal

# A length of two random bytes asks for 32,768 elements on average, more than a tree may hold.
LENGTH_PREFIXED = r"""
<start> ::= <block>{1,3}
<block> ::= <len> <data>
<len> ::= <byte>{2}
<data> ::= <byte>{int.from_bytes(bytes(<len>), 'little')}
<byte> ::= rb'[\x00-\xff]'
"""

COUNTED = r"""
<start> ::= <n> <item>{int(<n>)}
<n> ::= '0' | '2' | '3'
<item> ::= 'x' | 'y'
"""

HEADERS = r"""
<start> ::= <header> <body>
<header> ::= <a> <b> | <a> <b> <c>
<a> ::= 'a'
<b> ::= 'b' | 'B'
<c> ::= 'c' | 'C'
<body> ::= 'x' | 'y'
where forall <h> in <header>: len(<h>) == 2
"""


def _spec(text):
    return parse(text, use_cache=False, use_stdlib=False)


def _gate(grammar, constraints):
    hard = [c for c in constraints if isinstance(c, Constraint)]
    return hard + list(repetition_bounds(grammar)) + [_EmptyCounts(grammar)]


def test_counts_read_from_random_bytes_are_met():
    random.seed(7)
    grammar, constraints = _spec(LENGTH_PREFIXED)
    gate = _gate(grammar, constraints)
    sampler = PartitionSampler(grammar, constraints)
    valid = 0
    for tree in sampler.generate(12):
        assert tree.size() <= nodes.MAX_SAFE_NODES + 64
        if all(_meets(c, tree) for c in gate):
            valid += 1
            data = tree.to_bytes()
            at = 0
            while at < len(data):  # each block is its length and that many bytes
                at += 2 + int.from_bytes(data[at : at + 2], "little")
            assert at == len(data)
    # Fandango's repair alone refuses nearly every draw (a count under 5,000 has a chance
    # of one in thirteen per block).
    assert valid >= 10


def test_empty_repetition_is_filled_and_checked():
    random.seed(3)
    grammar, constraints = _spec(COUNTED)
    gate = _gate(grammar, constraints)
    sampler = PartitionSampler(grammar, constraints)
    texts = set()
    for tree in sampler.generate(30):
        assert all(_meets(c, tree) for c in gate)
        text = str(tree)
        assert len(text) == 1 + int(text[0])
        texts.add(text[0])
    assert texts == {"0", "2", "3"}


def test_count_of_an_empty_repetition_is_checked():
    random.seed(5)
    grammar, constraints = _spec(COUNTED)
    sampler = PartitionSampler(grammar, constraints)
    tree = next(t for t in sampler.generate(40) if str(t).startswith("2"))
    tree.set_children(tree.children[:1])  # "2" with no element
    assert str(tree) == "2"
    count = repetition_bounds(grammar)[0]
    count.cache.clear()
    assert count.check(tree)  # Fandango finds no element and takes the count as met
    assert not _EmptyCounts(grammar).check(tree)


# The counts of <data> are read from <data> itself: the function climbs to the number.
SELF_COUNTED = r"""
def asked(d):
    t = d
    while t.parent is not None:
        t = t.parent
    return int(str(t.children[0]))

<start> ::= <n> <data>
<n> ::= '0' | '1' | '2' | '3' | '4' | '5'
<data> ::= <pair>{asked(<data>) // 2} <single>{asked(<data>) % 2}
<pair> ::= 'aa'
<single> ::= 'b'
"""


def test_count_read_from_its_own_node_is_checked_where_the_first_repetition_is_empty():
    """A count may be read from the node whose elements it counts (WOFF2's compressed data
    in chunks of 256, 16 and 1 bytes, each count looked up from the node). Where the first
    repetition of such a node has no element, nothing before its place is that node; the
    count is then read from the node as it stands. It used to be refused unread: every
    WOFF2 output with under 256 bytes of compressed data."""
    grammar, _ = _spec(SELF_COUNTED)
    empty = _EmptyCounts(grammar)
    for text in ("0", "1b", "3aab", "4aaaa"):
        assert empty.check(next(iter(grammar.parse_forest(text)))), text
    tree = next(iter(grammar.parse_forest("1b")))
    three = next(iter(grammar.parse_forest("3aab")))
    tree.set_children([three.children[0], tree.children[1]])
    assert str(tree) == "3b"  # asks for a pair and holds none
    assert not empty.check(tree)


# A page's header states how many values follow it (as many as its body needs) and a check
# digit over those values; only a call says what the header must be.
PAGED = r"""
def fix(h):
    page = h.parent
    values = ''.join(str(c) for c in page.children[1:-1])
    needed = (len(str(page.children[-1])) + 2) // 3
    return f"{needed}{(sum(map(int, values)) + needed) % 10}"

<start> ::= <page>
<page> ::= <hdr> <value>{int(str(<hdr>)[0])} <body>
<hdr> ::= <digit> <digit>
<value> ::= <digit>
<body> ::= 'x'{1,9}
<digit> ::= '0' | '1' | '2' | '3' | '4' | '5' | '6' | '7' | '8' | '9'
where forall <h> in <hdr>: str(<h>) == fix(<h>)
"""


def test_field_computed_with_a_count_is_set_again_after_the_count_is_repaired():
    """The header the search sets changes the count read from it, the count's repair adds or
    drops values, and the header's check digit over them is stale (an Ogg page header with
    its lacing values and checksum). The counts and the fields computed with them are
    settled in turn until both hold; settled once, 12 draws in 40 were valid."""
    random.seed(7)
    grammar, constraints = _spec(PAGED)
    gate = _gate(grammar, constraints)
    sampler = PartitionSampler(grammar, constraints)
    texts = set()
    for tree in sampler.generate(40):
        assert all(_meets(c, tree) for c in gate), str(tree)
        text = str(tree)
        values, body = text[2 : 2 + int(text[0])], text[2 + int(text[0]) :]
        assert body and set(body) == {"x"} and int(text[0]) == (len(body) + 2) // 3
        assert int(text[1]) == (sum(map(int, values)) + len(values)) % 10
        texts.add(text)
    assert len(texts) >= 30


def test_child_count_constraint_decides_a_class():
    grammar, constraints = _spec(HEADERS)
    start, header = NonTerminal("<start>"), NonTerminal("<header>")
    hard = tuple(c for c in constraints if isinstance(c, Constraint))
    mode = Mode(
        constraints=hard, soft=(), nonterminals=frozenset({"<header>"}), signature=()
    )
    two, three = specialize(grammar, header, 0), specialize(grammar, header, 1)
    assert child_counts(two)[header] == 2
    assert child_counts(three)[header] == 3
    assert header not in child_counts(grammar)
    assert (
        fold_mode(mode, three, start) is None
    )  # no input of this class has two children
    folded = fold_mode(mode, two, start)
    assert folded is not None and not folded.constraints  # it holds on every input
    assert (
        fold_mode(mode, grammar, start) is mode
    )  # undecided while both alternatives remain


def test_infeasible_alternative_gets_no_class():
    random.seed(1)
    grammar, constraints = _spec(HEADERS)
    sampler = PartitionSampler(grammar, constraints)
    hard = [c for c in constraints if isinstance(c, Constraint)]
    for tree in sampler.generate(16):
        assert all(_meets(c, tree) for c in hard)
        assert len(str(tree)) == 3
    assert not any("<header>#1" in label for label in sampler.labels)


# Two classes by the kind of the frame, both with a bounded list and a computed count.
SHARED = r"""
<start> ::= <kind> <count> <item>{int(<count>)} <mark>{0,3}
<kind> ::= 'a' | 'b'
<count> ::= '1' | '2' | '3'
<item> ::= 'x' | 'y'
<mark> ::= '+' <item> | '-' <item>
"""


def _nodes_of(rules):
    found, waiting = {}, list(rules.values())
    while waiting:
        node = waiting.pop()
        if id(node) not in found:
            found[id(node)] = node
            waiting += node.children()
    return found


def test_a_copy_of_the_rules_shares_no_node():
    """Fandango's nodes return themselves on `deepcopy`, so the classes need this copy."""
    from fandango import Fandango
    from fandango.evolution.algorithm.tablao.lift import copied_rules
    from fandango.language.grammar.nodes.repetition import Repetition

    rules = Fandango(SHARED, use_cache=False, use_stdlib=False).grammar.rules
    first, second = copied_rules(rules), copied_rules(rules)
    written, one, two = _nodes_of(rules), _nodes_of(first), _nodes_of(second)
    assert len(written) == len(one) == len(two)
    assert not written.keys() & one.keys() and not one.keys() & two.keys()
    assert {s: r.format_as_spec() for s, r in first.items()} == {
        s: r.format_as_spec() for s, r in rules.items()
    }
    counted = [
        n for n in one.values() if isinstance(n, Repetition) and n.bounds_constraint
    ]
    # A computed count is repaired with the copy it belongs to.
    assert len(counted) == 1 and counted[0].bounds_constraint is not None
    assert counted[0].bounds_constraint.repetition_node is counted[0]
    # Two copies number their derivations apart: a tree may hold parts drawn from both.
    assert (
        len(
            {
                n.iteration
                for n in [*one.values(), *two.values()]
                if isinstance(n, Repetition)
            }
        )
        == 2
    )


def test_counting_a_class_first_leaves_every_other_grammar_as_it_was():
    from fandango import Fandango
    from fandango.evolution.algorithm.tablao.repetition import (
        CountedRepetition,
        stratify_counts,
    )

    def counted(grammar):
        return sum(
            isinstance(n, CountedRepetition) for n in _nodes_of(grammar.rules).values()
        )

    grammar = Fandango(SHARED, use_cache=False, use_stdlib=False).grammar
    assert counted(stratify_counts(grammar)) == 1
    assert counted(grammar) == 0
    # A class whose constraints read the marks keeps Fandango's count, whatever another did.
    assert counted(stratify_counts(grammar, residual=frozenset({"<mark>"}))) == 0


def test_parsers_keep_equal_sets_of_first_characters_once():
    from fandango import Fandango

    grammar = Fandango(
        "<start> ::= <a> | <b> <c>\n<a> ::= <d> 'x'\n<b> ::= <d> 'y'\n"
        "<c> ::= <d>\n<d> ::= r'[a-z]'\n",
        use_cache=False,
        use_stdlib=False,
    ).grammar
    assert grammar.parse("qx") is not None and grammar.parse("5x") is None
    sets = [
        c
        for c, _ in grammar._parser._iter_parser._compiler._first_characters.values()
        if c
    ]
    assert len(sets) > 4 and len({id(s) for s in sets}) == len(set(sets))
