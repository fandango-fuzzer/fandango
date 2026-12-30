"""
Repair constraints: one function that both makes and checks a field.

    where bytes(<start>) == repair(<start>)
    where forall <c> in <chunk>: bytes(<c>) == repair(<c>)

The function returns a valid field as it is and any other field repaired, so a specification
states its rules once: a generated field is repaired, and a parsed one is valid exactly if the
function leaves it alone. The producer applies such a function until its output no longer
changes (`Producer._repair`).

The function is ordinary Python that no analysis reads, so a mistake in it only shows as inputs
that never satisfy the constraint. `Repair.problem` names the mistake: the function raises, it
returns something the grammar does not derive, or it changes its own output.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from fandango.constraints.comparison import ComparisonConstraint
from fandango.constraints.constraint import Constraint
from fandango.constraints.failing_tree import Comparison
from fandango.constraints.forall import ForallConstraint
from fandango.evolution.algorithm.tablao.dependencies import _single_nt_side
from fandango.language.grammar.grammar import Grammar
from fandango.language.search import RuleSearch
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.tree import DerivationTree

# The ways to write the field itself, with `X` in its place (`_single_nt_side`).
_WHOLE = frozenset({"X", "bytes(X)", "str(X)"})


@dataclass(frozen=True)
class Repair:
    """A repair constraint: `field` equals `expression` over nothing but itself.

    Attributes:
        constraint: The constraint as written, for messages.
        field: The field repaired.
        quantified: Whether the constraint repairs each occurrence by itself (`forall`).
    """

    constraint: Constraint
    field: NonTerminal
    quantified: bool
    _body: ComparisonConstraint
    _expression: str
    _placeholders: tuple[str, ...]

    def apply(self, node: DerivationTree) -> Any:
        """What the function makes of `node`."""
        values = dict(self._body.local_variables)
        values.update(dict.fromkeys(self._placeholders, node))
        return self._body.eval(self._expression, self._body.global_variables, values)

    def problem(self, tree: DerivationTree, grammar: Grammar) -> str | None:
        """Why no repair of the fields in `tree` holds, or None if one of each does."""
        name = self.constraint.format_as_spec()
        for node in tree.find_all_nodes(self.field):
            try:
                repaired = self.apply(node)
                if not isinstance(repaired, (bytes, bytearray, str, DerivationTree)):
                    return (
                        f"the repair `{name}` returns {_short(repaired)}, which is "
                        "neither bytes nor a string"
                    )
                again = _parsed(repaired, self.field, grammar)
                if again is None:
                    return (
                        f"the repair `{name}` returns a value that the grammar does not "
                        f"derive from {self.field.name()}: {_short(repaired)}"
                    )
                if not is_value(again, repaired):
                    continue
                if not is_value(again, self.apply(again)):
                    return (
                        f"the repair `{name}` changes its own output, so no input is ever "
                        "valid. It must return a valid input as it is. If it does, the "
                        "grammar reads the output differently than the repair wrote it"
                    )
            except Exception as error:
                return f"the repair `{name}` raises {type(error).__name__}: {error}"
        return None


def repair_of(constraint: Any) -> Repair | None:
    """`constraint` as a repair, or None if it is another constraint."""
    body, field, quantified = constraint, None, False
    if isinstance(constraint, ForallConstraint):
        points = constraint.search.get_access_points()
        if type(constraint.search) is not RuleSearch or len(points) != 1:
            return None
        body, field, quantified = constraint.statement, points[0], True
    if (
        not isinstance(body, ComparisonConstraint)
        or body._operator is not Comparison.EQUAL
    ):
        return None
    sides = (
        (body._left, body._left_searches, body._right, body._right_searches),
        (body._right, body._right_searches, body._left, body._left_searches),
    )
    for own, own_searches, other, other_searches in sides:
        side = _single_nt_side(own, own_searches)
        if side is None or side[1] not in _WHOLE or not other_searches:
            continue
        whole = _single_nt_side(other, other_searches)
        if whole is not None and whole[1] in _WHOLE:
            return None  # a copy, `<a> == <b>`
        searches = (*own_searches.values(), *other_searches.values())
        if any(
            type(search) is not RuleSearch
            or [point.name() for point in search.get_access_points()] != [side[0]]
            for search in searches
        ):
            continue
        if quantified and side[0] != _name(constraint.bound):
            return None
        return Repair(
            constraint,
            field or NonTerminal(side[0]),
            quantified,
            body,
            other,
            tuple(other_searches),
        )
    return None


def repairs(constraints: Iterable[Any]) -> tuple[Repair, ...]:
    """The repairs among `constraints`."""
    found = (repair_of(constraint) for constraint in constraints)
    return tuple(repair for repair in found if repair is not None)


def is_value(node: DerivationTree, value: Any) -> bool:
    """Whether `node` spells `value`."""
    if isinstance(value, (bytes, bytearray)):
        return bytes(node) == bytes(value)
    if isinstance(value, str):
        return str(node) == value
    return bool(node == value)


def _parsed(value: Any, field: NonTerminal, grammar: Grammar) -> DerivationTree | None:
    if isinstance(value, DerivationTree) and value.symbol == field:
        return value
    return grammar.parse(value, start=field)


def _name(symbol: Any) -> str:
    return symbol.name() if isinstance(symbol, NonTerminal) else str(symbol)


def _short(value: Any, length: int = 60) -> str:
    text = repr(value)
    return text if len(text) <= length else text[:length] + "..."


class RepairCheck:
    """Collects why the repairs of a specification fail on the draws of inference, and tells
    when to stop drawing: a function that never works fails on every draw of every class."""

    def __init__(self, grammar: Grammar, constraints: Iterable[Any]) -> None:
        self._grammar = grammar
        self._repairs = repairs(constraints)
        # What is wrong with each repair that failed on some draw, and which repairs are
        # written so that they compare occurrences with each other.
        self.problems: dict[Repair, str] = {}
        self.warnings: list[str] = []
        self._single = [repair for repair in self._repairs if not repair.quantified]
        # Draws since the last one that no repair failed on, and invalid draws the repairs had
        # no part in.
        self._broken = 0
        self._innocent = 0

    def broken(self, tree: DerivationTree, valid: bool) -> bool:
        """Look at a draw of inference; returns whether a repair fails on it."""
        for repair in list(self._single):
            if len(tree.find_all_nodes(repair.field)) > 1:
                self._single.remove(repair)
                name = repair.field.name()
                self.warnings.append(
                    f"The repair `{repair.constraint.format_as_spec()}` compares every "
                    f"{name} with the repair of every other, which makes all of them equal. "
                    f"To repair each by itself, quantify it with `forall <x> in {name}`"
                )
        found = False
        if (
            not valid
            and not getattr(tree, "moved", False)
            and self._innocent < _INNOCENT
        ):
            for repair in self._repairs:
                problem = repair.problem(tree, self._grammar)
                if problem is not None:
                    self.problems.setdefault(repair, problem)
                    found = True
            self._innocent += not found
        self._broken = self._broken + 1 if found else 0
        return found

    @property
    def patience(self) -> int:
        """The draws of a class that a repair may all fail on before the class is dropped."""
        return _PATIENCE if self._broken < 2 * _PATIENCE else 1


_PATIENCE = 8
# Invalid draws without a failing repair after which `RepairCheck` no longer looks for one.
_INNOCENT = 16
