"""
Pairwise selection of classes beyond the budget.

When the product of the categories exceeds the class budget, inference without `pairwise`
leaves the late categories unsplit. With `pairwise=True` every pair of choices of two
categories occurs in some class instead, combinations that folding prunes are not asked for,
the class count stays within the budget, and the selection does not depend on the random state.
The values a structure selects no class for share a rest class, so every combination stays in
some class; a category without room for that stays unsplit.
"""

from __future__ import annotations

import itertools
import random

from fandango.evolution.algorithm.tablao.inference import infer_partition
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler
from fandango.language.parse.parse import parse

# Three categories of three values each: 27 combinations, 9 classes cover every pair.
THREE = (
    "<start> ::= <a> <b> <c>\n<a> ::= b'a' | b'b' | b'c'\n<b> ::= b'1' | b'2' | b'3'\n"
    "<c> ::= b'x' | b'y' | b'z'\n"
)


def _spec(text: str):
    return parse(text, use_stdlib=False, use_cache=False)


def _choices(classes) -> list[dict[str, int]]:
    return [dict(class_.choices) for class_ in classes]


def _pairs(rows: list[dict[str, int]]) -> set:
    return {
        ((x, row[x]), (y, row[y]))
        for row in rows
        for x, y in itertools.combinations(sorted(row), 2)
    }


def test_without_pairwise_the_last_category_is_left_unsplit():
    grammar, constraints = _spec(THREE)
    random.seed(0)
    classes, report = infer_partition(grammar, constraints, max_classes=9)
    assert len(classes) == 9 and report.blocked_symbols == ["<c>"]


def _rest(
    rows: list[dict[str, int]], name: str, alternatives: int
) -> list[dict[str, int]]:
    """The rows of own choices: those whose `name` is not the rest class (index
    `alternatives`)."""
    return [row for row in rows if row.get(name, 0) < alternatives]


def test_pairwise_covers_every_pair_and_keeps_every_combination():
    grammar, constraints = _spec(THREE)
    random.seed(0)
    classes, report = infer_partition(
        grammar, constraints, max_classes=18, pairwise=True
    )
    rows = _choices(classes)
    assert len(classes) <= 18 and report.pairwise_symbols == ["<c>"]
    assert report.uncovered_pairs == 0 and not report.blocked_symbols
    names = ["<a>", "<b>", "<c>"]
    expected = {
        ((x, i), (y, j))
        for x, y in itertools.combinations(names, 2)
        for i in range(3)
        for j in range(3)
    }
    assert _pairs(_rest(rows, "<c>", 3)) == expected
    # Every structure keeps its other values of <c> in a rest class: no combination of the 27
    # is left without a class.
    for a, b in itertools.product(range(3), repeat=2):
        own = {row["<c>"] for row in rows if (row["<a>"], row["<b>"]) == (a, b)}
        assert own and (own == {0, 1, 2} or 3 in own)


def test_without_room_for_the_rest_the_category_is_left_unsplit():
    # Nine structures need two classes each for one value of <c> and the rest: <c> stays
    # unsplit, so that every combination remains in a class.
    grammar, constraints = _spec(THREE)
    random.seed(0)
    classes, report = infer_partition(
        grammar, constraints, max_classes=9, pairwise=True
    )
    assert len(classes) == 9 and report.blocked_symbols == ["<c>"]
    assert not report.pairwise_symbols


def test_combinations_pruned_by_folding_are_not_required():
    # `<c>` is `z` exactly when `<a>` is `c`: three values of c are feasible with a or b, one
    # with c.
    text = THREE.replace(
        "<c> ::= b'x' | b'y' | b'z'", "<c> ::= b'w' | b'x' | b'y' | b'z'"
    )
    text += "where (bytes(<c>) == b'z') == (bytes(<a>) == b'c')\n"
    grammar, constraints = _spec(text)
    random.seed(0)
    classes, report = infer_partition(
        grammar, constraints, max_classes=15, pairwise=True
    )
    rows = _choices(classes)
    # `<a>` and `<c>`, which the constraint couples, are combined in full, and `<b>` in pairs.
    assert len(classes) <= 15 and report.pairwise_symbols == ["<b>"]
    # Every feasible pair of a and c has a class; the infeasible ones are never asked for.
    assert {(row["<a>"], row["<c>"]) for row in rows} == {
        (a, c) for a in range(2) for c in range(3)
    } | {(2, 3)}
    # Each value of b occurs with every value of a and of c.
    own = _rest(rows, "<b>", 3)
    assert {(row["<a>"], row["<b>"]) for row in own} == {
        (a, b) for a in range(3) for b in range(3)
    }


def test_a_budget_too_small_for_every_pair_reports_the_uncovered_ones():
    # `<a>` x `<b>` fill 9 classes. Five values of `<c>` make 15 pairs with `<a>`, and a
    # budget of 18 holds one value of `<c>` and the rest per structure.
    grammar, constraints = _spec(
        THREE.replace(
            "<c> ::= b'x' | b'y' | b'z'", "<c> ::= b'v' | b'w' | b'x' | b'y' | b'z'"
        )
    )
    random.seed(0)
    classes, report = infer_partition(
        grammar, constraints, max_classes=18, pairwise=True
    )
    assert len(classes) == 18 and report.pairwise_symbols == ["<c>"]
    assert report.uncovered_pairs > 0


def test_the_selection_does_not_depend_on_the_random_state():
    grammar, constraints = _spec(THREE)
    labels = []
    for seed in (0, 1, 2):
        random.seed(seed)
        classes, _report = infer_partition(
            grammar, constraints, max_classes=18, pairwise=True
        )
        labels.append([class_.label for class_ in classes])
    assert labels[0] == labels[1] == labels[2]


def test_generation_reaches_every_pairwise_class():
    grammar, constraints = _spec(THREE)
    random.seed(4)
    generator = PartitionSampler(grammar, constraints, max_classes=9)
    outputs = [tree.to_bytes() for tree in generator.generate(9)]
    assert len(set(outputs)) == 9
    assert sorted(generator.class_outputs()) == [1] * 9
