#!/usr/bin/env pytest

import unittest

import pytest

from fandango.constraints.comparison import ComparisonConstraint
from fandango.constraints.conjunction import ConjunctionConstraint
from fandango.constraints.constraint import Constraint
from fandango.constraints.expression import ExpressionConstraint
from fandango.language.parse.parse import parse
from fandango.language.symbols import NonTerminal, Terminal
from fandango.language.tree import DerivationTree

from .utils import RESOURCES_ROOT


class ConstraintTest(unittest.TestCase):
    def get_constraint(self, constraint):
        with open(RESOURCES_ROOT / "constraints.fan", "r") as file:
            _, constraints = parse(
                file, constraints=[constraint], use_stdlib=False, use_cache=False
            )
        self.assertEqual(1, len(constraints), len(constraints))
        return constraints[0]

    def test_explicit_fitness(self):
        constraint = self.get_constraint("len(str(<start>));")
        example = DerivationTree(
            NonTerminal("<start>"),
            [
                DerivationTree(
                    NonTerminal("<ab>"),
                    [
                        DerivationTree(
                            NonTerminal("<ab>"),
                            [
                                DerivationTree(
                                    NonTerminal("<ab>"),
                                    [DerivationTree(Terminal(""))],
                                ),
                                DerivationTree(Terminal("b")),
                            ],
                        ),
                        DerivationTree(Terminal("b")),
                    ],
                )
            ],
        )
        self.assertEqual(
            1,
            constraint.fitness(example).fitness(),
            constraint.fitness(example).fitness(),
        )
        example = DerivationTree(
            NonTerminal("<start>"),
            [
                DerivationTree(
                    NonTerminal("<ab>"),
                    [
                        DerivationTree(
                            NonTerminal("<ab>"), [DerivationTree(Terminal(""))]
                        ),
                        DerivationTree(Terminal("b")),
                    ],
                )
            ],
        )
        self.assertEqual(
            1,
            constraint.fitness(example).fitness(),
            constraint.fitness(example).fitness(),
        )

    def test_expression_constraint(self):
        constraint = self.get_constraint("'a' not in str(<ab>);")
        example = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(
                    NonTerminal("<ab>"),
                    [
                        DerivationTree(
                            NonTerminal("<ab>"), [DerivationTree(Terminal(""))]
                        ),
                        DerivationTree(Terminal("b")),
                    ],
                ),
                DerivationTree(Terminal("b")),
            ],
        )
        self.assertTrue(constraint.check(example))
        counter_example = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(
                    NonTerminal("<ab>"),
                    [
                        DerivationTree(Terminal("a")),
                        DerivationTree(
                            NonTerminal("<ab>"), [DerivationTree(Terminal(""))]
                        ),
                    ],
                ),
                DerivationTree(Terminal("b")),
            ],
        )
        self.assertFalse(constraint.check(counter_example))

    def test_comparison_constraint(self):
        constraint = self.get_constraint("|<ab>| > 2;")
        example = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(
                    NonTerminal("<ab>"),
                    [
                        DerivationTree(
                            NonTerminal("<ab>"), [DerivationTree(Terminal(""))]
                        ),
                        DerivationTree(Terminal("b")),
                    ],
                ),
                DerivationTree(Terminal("b")),
            ],
        )
        self.assertTrue(constraint.check(example))
        counter_example = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(NonTerminal("<ab>"), [DerivationTree(Terminal(""))]),
                DerivationTree(Terminal("b")),
            ],
        )
        self.assertFalse(constraint.check(counter_example))

    def test_conjunction_constraint(self):
        constraint = self.get_constraint("'a' not in str(<ab>) and |<ab>| > 2;")
        example = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(
                    NonTerminal("<ab>"),
                    [
                        DerivationTree(
                            NonTerminal("<ab>"), [DerivationTree(Terminal(""))]
                        ),
                        DerivationTree(Terminal("b")),
                    ],
                ),
                DerivationTree(Terminal("b")),
            ],
        )
        self.assertTrue(constraint.check(example))
        counter_example = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(
                    NonTerminal("<ab>"),
                    [
                        DerivationTree(Terminal("a")),
                        DerivationTree(
                            NonTerminal("<ab>"), [DerivationTree(Terminal(""))]
                        ),
                    ],
                ),
                DerivationTree(Terminal("b")),
            ],
        )
        self.assertFalse(constraint.check(counter_example))
        counter_example = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(NonTerminal("<ab>"), [DerivationTree(Terminal(""))]),
                DerivationTree(Terminal("b")),
            ],
        )
        self.assertFalse(constraint.check(counter_example))

    def test_disjunction_constraint(self):
        constraint = self.get_constraint("'a' not in str(<ab>) or |<ab>| > 2;")
        example = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(
                    NonTerminal("<ab>"),
                    [
                        DerivationTree(
                            NonTerminal("<ab>"), [DerivationTree(Terminal(""))]
                        ),
                        DerivationTree(Terminal("b")),
                    ],
                ),
                DerivationTree(Terminal("b")),
            ],
        )
        self.assertTrue(constraint.check(example))
        example = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(
                    NonTerminal("<ab>"),
                    [
                        DerivationTree(Terminal("a")),
                        DerivationTree(
                            NonTerminal("<ab>"), [DerivationTree(Terminal(""))]
                        ),
                    ],
                ),
                DerivationTree(Terminal("b")),
            ],
        )
        self.assertTrue(constraint.check(example))
        example = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(NonTerminal("<ab>"), [DerivationTree(Terminal(""))]),
                DerivationTree(Terminal("b")),
            ],
        )
        self.assertTrue(constraint.check(example))
        counter_example = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(Terminal("a")),
                DerivationTree(NonTerminal("<ab>"), [DerivationTree(Terminal(""))]),
            ],
        )
        self.assertFalse(constraint.check(counter_example))

    def test_forall_constraint(self):
        constraint = self.get_constraint("forall <x> in <ab>: 'a' not in str(<x>);")
        example = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(
                    NonTerminal("<ab>"),
                    [
                        DerivationTree(
                            NonTerminal("<ab>"), [DerivationTree(Terminal(""))]
                        ),
                        DerivationTree(Terminal("b")),
                    ],
                ),
                DerivationTree(Terminal("b")),
            ],
        )
        self.assertTrue(constraint.check(example))
        counter_example = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(
                    NonTerminal("<ab>"),
                    [
                        DerivationTree(Terminal("a")),
                        DerivationTree(
                            NonTerminal("<ab>"), [DerivationTree(Terminal(""))]
                        ),
                    ],
                ),
                DerivationTree(Terminal("b")),
            ],
        )
        self.assertFalse(constraint.check(counter_example))

    def test_hash(self):
        tree_1 = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(Terminal("a")),
                DerivationTree(NonTerminal("<ab>"), [DerivationTree(Terminal(""))]),
            ],
        )
        tree_2 = DerivationTree(NonTerminal("<ab>"), [DerivationTree(Terminal(""))])
        self.assertNotEqual(tree_1, tree_2)

    def test_exists_constraint(self):
        constraint = self.get_constraint("exists <x> in <ab>: 'a' == str(<x>);")
        counter_example = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(
                    NonTerminal("<ab>"),
                    [
                        DerivationTree(
                            NonTerminal("<ab>"), [DerivationTree(Terminal(""))]
                        ),
                        DerivationTree(Terminal("b")),
                    ],
                ),
                DerivationTree(Terminal("b")),
            ],
        )
        self.assertFalse(constraint.check(counter_example))
        example = DerivationTree(
            NonTerminal("<ab>"),
            [
                DerivationTree(
                    NonTerminal("<ab>"),
                    [
                        DerivationTree(Terminal("a")),
                        DerivationTree(
                            NonTerminal("<ab>"), [DerivationTree(Terminal(""))]
                        ),
                    ],
                ),
                DerivationTree(Terminal("b")),
            ],
        )
        self.assertTrue(constraint.check(example))

    def test_direct_children(self):
        constraint = self.get_constraint("str(<start>.<ab>) == 'a';")
        counter_example = DerivationTree(
            NonTerminal("<start>"),
            [DerivationTree(NonTerminal("<ab>"), [DerivationTree(Terminal("b"), [])])],
        )

        self.assertFalse(constraint.check(counter_example))
        example = DerivationTree(
            NonTerminal("<start>"),
            [DerivationTree(NonTerminal("<ab>"), [DerivationTree(Terminal("a"), [])])],
        )
        self.assertTrue(constraint.check(example))

    def test_indirect_children(self):
        with open(RESOURCES_ROOT / "indirect_children.fan", "r") as file:
            grammar, constraints = parse(file, use_stdlib=False, use_cache=False)
            assert grammar is not None

        self.assertEqual(1, len(constraints), len(constraints))
        constraint = constraints[0]
        assert isinstance(constraint, Constraint)

        counter_example = grammar.parse("19")
        assert counter_example is not None
        self.assertFalse(constraint.check(counter_example))

        example = grammar.parse("11")
        assert example is not None
        self.assertTrue(constraint.check(example))

    def test_accessing_children(self):
        with open(RESOURCES_ROOT / "children.fan", "r") as file:
            grammar, constraints = parse(file, use_stdlib=False, use_cache=False)
            assert grammar is not None
        constraint = constraints[0]
        assert isinstance(constraint, Constraint)

        counter_example = grammar.parse("11")
        assert counter_example is not None
        self.assertFalse(constraint.check(counter_example))

        example = grammar.parse("01")
        assert example is not None
        self.assertTrue(constraint.check(example))

    def test_eval_constraint(self):
        with open(RESOURCES_ROOT / "eval.fan") as file:
            grammar, constraints = parse(file, use_stdlib=True, use_cache=False)
            assert grammar is not None
        constraint = constraints[0]

        counter_example = grammar.parse("+05 * 0 / 96 + 10")
        self.assertIsNone(counter_example)

        example = grammar.parse("+5 * 0 / 96 + 10")
        assert example is not None
        self.assertTrue(constraint.check(example))

    def test_complex_constraint(self):
        constraint_str = """
where int(<number>) % 2 == 0
where int(<number>) > 10000
where int(<number>) < 100000
"""

        with open(RESOURCES_ROOT / "complex_constraints.fan", "r") as file:
            _, constraints = parse(
                file, constraints=[constraint_str], use_stdlib=False, use_cache=False
            )
        self.assertEqual(3, len(constraints), len(constraints))

        def get_tree(x):
            return DerivationTree(
                NonTerminal("<number>"), [DerivationTree(Terminal(str(x)))]
            )

        examples = [
            (get_tree(20002), True, True, True),
            (get_tree(20001), False, True, True),
            (get_tree(2), True, False, True),
            (get_tree(1), False, False, True),
            (get_tree(200002), True, True, False),
            (get_tree(200001), False, True, False),
        ]

        for tree, sat_even, sat_greater, sat_less in examples:
            for sat, constraint in zip(
                (sat_even, sat_greater, sat_less), constraints, strict=True
            ):
                assert isinstance(constraint, Constraint)
                fitness = constraint.fitness(tree)
                self.assertEqual(sat, fitness.success, fitness.success)
                self.assertEqual(1 if sat else 0, fitness.solved, fitness.solved)
                if not sat:
                    self.assertEqual(
                        1, len(fitness.failing_trees), len(fitness.failing_trees)
                    )
                    self.assertEqual(
                        tree,
                        fitness.failing_trees[0].tree,
                        fitness.failing_trees[0].tree,
                    )


class ConverterTest(unittest.TestCase):
    def test_standards(self):
        # Earlier Fandango versions overloaded int(); so check if it still works
        self.assertEqual(int(45), 45, int(45))
        for endian in ("little", "big"):
            self.assertEqual(
                int.from_bytes(b"\x01", byteorder=endian),
                1,
                int.from_bytes(b"\x01", byteorder=endian),
            )

    def test_string_converters(self):
        tree = DerivationTree(Terminal("5"))
        self.assertEqual(int(tree), 5, int(tree))
        self.assertEqual(bytes(tree), b"5", bytes(tree))
        self.assertEqual(str(tree), "5", str(tree))
        self.assertEqual(tree.value(), "5", tree.value())

    def test_byte_converters(self):
        tree = DerivationTree(Terminal(b"\x05"))
        self.assertEqual(bytes(tree), b"\x05", bytes(tree))
        self.assertEqual(str(tree), "\x05", str(tree))
        self.assertEqual(tree.value(), b"\x05", tree.value())

    def test_bit_converters(self):
        tree = DerivationTree(Terminal(1))
        self.assertEqual(int(tree), 1, int(tree))
        self.assertEqual(tree.to_bits(), "1", tree.to_bits())


def parse_digits_constraint(constraint):
    grammar, constraints = parse(
        '<start> ::= <digit>+\n<digit> ::= "0" | "1" | "2" | "3" | "4" | "5"\n',
        constraints=[constraint],
        use_stdlib=False,
        use_cache=False,
    )
    assert grammar is not None
    assert len(constraints) == 1
    return grammar, constraints[0]


@pytest.mark.parametrize(
    "constraint, comparisons",
    [
        (
            "0 < int(<start>) <= 100",
            ["0 < int(<start>)", "int(<start>) <= 100"],
        ),
        (
            "1 < 2 == len(<start>) != 4 >= 3",
            ["1 < 2", "2 == len(<start>)", "len(<start>) != 4", "4 >= 3"],
        ),
        # Operands bind tighter than comparison operators
        (
            "0 < int(<start>) + 1 > 2 | 4",
            ["0 < int(<start>) + 1", "int(<start>) + 1 > 2 | 4"],
        ),
    ],
)
def test_chained_comparison_structure(constraint, comparisons):
    """Like in Python, `a < b <= c` means `a < b and b <= c`."""
    _, parsed = parse_digits_constraint(constraint)
    assert type(parsed) is ConjunctionConstraint
    assert all(type(c) is ComparisonConstraint for c in parsed.constraints)
    assert [c.format_as_spec() for c in parsed.constraints] == comparisons


@pytest.mark.parametrize(
    "constraint, constraint_type",
    [
        ("int(<start>) < 5", ComparisonConstraint),
        # `not` and `if` bind looser than comparison operators
        ("not 0 < int(<start>) < 5", ExpressionConstraint),
        ("0 < int(<start>) < 5 if True else False", ExpressionConstraint),
    ],
)
def test_unchained_comparison_structure(constraint, constraint_type):
    _, parsed = parse_digits_constraint(constraint)
    assert type(parsed) is constraint_type
    assert parsed.format_as_spec() == constraint


def test_chained_comparison_check():
    grammar, parsed = parse_digits_constraint("0 < int(<start>) <= 100")
    for value, expected in {"0": False, "1": True, "100": True, "101": False}.items():
        assert parsed.check(grammar.parse(value)) == expected, value


@pytest.mark.parametrize("comparison", ["broken(<d>) == 1", "1 == broken(<d>)"])
def test_comparison_that_raises_is_not_satisfied(comparison, monkeypatch):
    """Otherwise, parsing accepts every input the function cannot handle."""
    monkeypatch.setattr("fandango.logger._RAISE_ON_LOGGED_EXCEPTIONS", False)
    grammar, constraints = parse(
        '<start> ::= <d>{2}\n<d> ::= "0" | "1"\n'
        "def broken(d):\n"
        "    if str(d) == '0':\n"
        "        raise ValueError('no zero')\n"
        "    return int(d)\n"
        f"where {comparison}\n",
        use_stdlib=False,
        use_cache=False,
    )
    assert grammar is not None
    (constraint,) = constraints
    valid = grammar.parse("11")
    assert valid is not None and constraint.check(valid)
    for word in ("01", "10", "00"):
        tree = grammar.parse(word)
        assert tree is not None and isinstance(constraint, Constraint)
        fitness = constraint.fitness(tree)
        assert not fitness.success
        assert fitness.failing_trees
