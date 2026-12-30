# Tests are spread all over the place, adding this while none other are available.

import os
import pickle
import random
import subprocess
import sys
from collections.abc import Generator
from typing import Any, cast

import pytest

from fandango import Fandango
from fandango.constraints.repetition_bounds import RepetitionBoundsConstraint
from fandango.language.parse.parse import parse
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.symbols.terminal import Terminal
from fandango.language.tree import DerivationTree
from fandango.language.tree_value import TreeValue


@pytest.mark.parametrize("constructor", [lambda e: e, lambda e: NonTerminal(e)])
def tests_find_nt(constructor):
    SPEC = """
    <start> ::= <a> <b> <c> <c>
    <a> ::= "a" | "A"
    <b> ::= "b" | "B"
    <c> ::= "c" <d> | "C" <d>
    <d> ::= "d" | "D"
    """

    grammar, _ = parse(SPEC)
    assert grammar is not None
    tree = grammar.parse("abcdCD")
    assert isinstance(tree, DerivationTree)

    assert isinstance(tree.find_subtrees(constructor("<a>")), Generator)

    assert list(tree.find_subtrees(constructor("<a>"))) == [
        grammar.parse("a", start="<a>")
    ]
    assert list(tree.find_subtrees(constructor("<b>"))) == [
        grammar.parse("b", start="<b>")
    ]

    ds = list(tree.find_subtrees(constructor("<d>")))
    assert len(ds) == 2
    assert grammar.parse("d", start="<d>") in ds
    assert grammar.parse("D", start="<d>") in ds

    cs = list(tree.find_subtrees(constructor("<c>")))
    assert len(cs) == 2
    assert "cd" in cs
    assert "CD" in cs

    for c in cs:
        assert isinstance(c, DerivationTree)
        match str(c.children[0]):
            case "c":
                d = grammar.parse("d", start="<d>")
                assert c.children[1] == d
                assert list(c.find_subtrees(constructor("<d>"))) == [d]
            case "C":
                d = grammar.parse("D", start="<d>")
                assert c.children[1] == d
                assert list(c.find_subtrees(constructor("<d>"))) == [d]
            case _:
                raise AssertionError("Should not happen")


def test_find_nt_is_breadth_first():
    spec = """
<start> ::= <left> <right>
<left> ::= <target>
<right> ::= "x" <target>
<target> ::= "a"
"""
    grammar, _ = parse(spec)
    assert grammar is not None
    tree = grammar.parse("axa")
    assert isinstance(tree, DerivationTree)

    targets = list(tree.find_subtrees("<target>"))

    assert len(targets) == 2
    assert str(targets[0]) == "a"
    assert str(targets[1]) == "a"
    assert targets[0].parent is not None
    assert targets[1].parent is not None
    assert str(targets[0].parent.symbol) == "<left>"
    assert str(targets[1].parent.symbol) == "<right>"


def test_pickled_tree_is_usable_in_another_process():
    """
    A tree pickled in one process must work against the same spec parsed in
    another. String hashes differ between processes, so neither cached hashes
    nor ids derived from them may end up in the pickle.
    """
    spec = '<start> ::= <n> <x>{int(<n>)}\n<n> ::= "1" | "2" | "3"\n<x> ::= "x"\n'
    writer = f"""
import pickle, sys
from fandango.language.parse.parse import parse
from fandango.language.symbols.terminal import Terminal
from fandango.language.tree import DerivationTree

grammar, constraints = parse({spec!r}, use_cache=False, use_stdlib=False)
good = grammar.parse("2xx")
bad = grammar.parse("2xx")
bad.children[0].set_children([DerivationTree(Terminal("3"))])  # now "3xx"
# fill the hash caches before pickling
assert good.symbol in grammar.rules and hash(good) != hash(bad)
sys.stdout.buffer.write(pickle.dumps((good, bad)))
"""
    seed = "2" if os.environ.get("PYTHONHASHSEED") != "2" else "3"
    result = subprocess.run(
        [sys.executable, "-c", writer],
        env={**os.environ, "PYTHONHASHSEED": seed},
        capture_output=True,
        check=True,
    )
    good, bad = pickle.loads(result.stdout)

    grammar, constraints = parse(spec, use_cache=False, use_stdlib=False)
    assert grammar is not None
    (constraint,) = constraints

    assert str(good) == "2xx" and str(bad) == "3xx"
    # hash caches
    assert good.symbol == NonTerminal("<start>")
    assert hash(good.symbol) == hash(NonTerminal("<start>"))
    assert good.symbol in grammar.rules
    assert good == grammar.parse("2xx")
    # repetition ids
    assert isinstance(constraint, RepetitionBoundsConstraint)
    assert len(good.find_by_origin(constraint.repetition_id)) == 2
    assert constraint.fitness(good).success
    assert not constraint.fitness(bad).success


def test_repaired_repetitions_keep_enclosing_repetitions():
    spec = """<start> ::= (<n> <x>{int(<n>)} ";")+
<n> ::= "1" | "2" | "3" | "4" | "5" | "6"
<x> ::= "a" | "b"
"""
    fandango = Fandango(spec, use_stdlib=False, use_cache=False)
    random.seed(1)
    solutions = fandango.fuzz(desired_solutions=20, max_generations=50)
    assert solutions
    for tree in solutions:
        for child in tree.children:
            kinds = [id_.split(":")[0] for id_, _, _ in child.origin_repetitions]
            if str(child.symbol.format_as_spec()) == "<x>":
                assert kinds == ["plus", "repetition"], str(tree)
            else:
                assert kinds == ["plus"], str(tree)


TWO_COUNTS = """<start> ::= <a> | <b> | <a> ";" <b>
<a> ::= "a" <n> <x>{int(<n>)}
<b> ::= "b" <n> <y>{int(<n>)}
<n> ::= "0" | "1" | "2" | "3"
<x> ::= "x"
<y> ::= "y"
"""


def test_repetition_origins_are_the_ids_find_by_origin_finds_trees_for():
    fandango = Fandango(TWO_COUNTS, use_stdlib=False, use_cache=False)
    fandango.init_population()
    evaluator = cast(Any, fandango.fandango).evaluator
    constraints = evaluator._repetition_bounds_constraints
    assert len(constraints) == 2
    seen, failed = set(), 0
    for text in ("a2xx", "a0", "b1y", "b3yyy", "a1x;b2yy", "a3xxx;b0", "a0;b0"):
        for broken in (False, True):
            tree = fandango.grammar.parse(text)
            assert tree is not None, text
            if broken:  # another count than the elements there are
                count = next(tree.find_subtrees("<n>"))
                digit = "1" if str(count) == "3" else "3"
                count.set_children([DerivationTree(Terminal(digit))])
            origins = tree.repetition_origins()
            for constraint in constraints:
                found = tree.find_by_origin(constraint.repetition_id)
                assert bool(found) == (constraint.repetition_id in origins), text
            seen.add(frozenset(origins))
            # The evaluator asks only the bounds of the repetitions present, to the same end.
            plain = evaluator._evaluate_constraints(tree, constraints)
            quick = evaluator.evaluate_repetition_bounds_constraints(tree)
            assert quick[0] == plain[0], text
            assert [id(f.tree) for f in quick[1]] == [id(f.tree) for f in plain[1]]
            assert [type(s) for s in quick[2].suggestions] == [
                type(s) for s in plain[2].suggestions
            ]
            failed += quick[0] < 1
    assert len(seen) >= 3  # none, one and both of the repetitions have elements
    assert failed >= 4


def test_value_is_the_values_of_the_children_appended_in_order():
    """A tree's value is built in parts and joined once; it is what appending the values
    of the children one by one gives, for strings, bytes and bits in any mix, and it fails
    where that fails (bits that do not fill a byte before a string or bytes, a string
    that has no encoding)."""

    def appended(tree: DerivationTree) -> TreeValue:
        if tree.symbol.is_terminal:
            return tree.symbol.value()
        value = TreeValue.empty()
        for child in tree.children:
            value = value.append(appended(child))
        return value

    def outcome(function, tree):
        try:
            value = function(tree)
        except Exception as error:  # noqa: BLE001
            return type(error), str(error)
        return type(value._value), value._value, value._trailing_bits

    rng = random.Random(1)
    strings = [Terminal(text) for text in ("a", "bc", "", "é", "\udc80", "0")]
    blobs = [Terminal(blob) for blob in (b"a", b"\x00\xff", b"", b"hello")]
    bits = [Terminal(0), Terminal(1)]

    def build(depth: int) -> DerivationTree:
        leaves = rng.choice([strings, blobs, bits, strings + blobs + bits])
        children = [
            build(depth - 1)
            if depth > 0 and rng.random() < 0.35
            else DerivationTree(rng.choice(leaves))
            for _ in range(rng.choice([0, 1, 1, 2, 3, 5, 9, 17]))
        ]
        return DerivationTree(NonTerminal(f"<n{depth}>"), children)

    failed = 0
    for _ in range(3000):
        tree = build(rng.randrange(1, 5))
        expected = outcome(appended, tree)
        assert outcome(DerivationTree.value, tree) == expected
        failed += len(expected) == 2
    assert 100 < failed < 2900  # both the values and the failures are covered
