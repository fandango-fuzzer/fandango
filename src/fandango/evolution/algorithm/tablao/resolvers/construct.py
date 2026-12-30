"""
Direct moves for residual constraints of plain arithmetic.

A field read by several constraints is residual, and the local search changes it a byte or an
element at a time. Rules that relate lengths and numbers need more at once: AR's size field is
a number padded with spaces to ten characters that states the length of the data, which has to
be even or odd to match the padding byte. A step that changes one digit, one space or one byte
of data breaks as much as it repairs.

`Constructor` takes one broken constraint at a time and one of the fields it reads, and finds
the lengths (`len(str(<spaces>))`) or the values (`int(str(<size>))`, `bytes(<index>)[0]`) of
that field under which the constraint holds. It evaluates the constraint's own expression
for that, with the other fields as they are, so nothing is assumed about its form except that it
is arithmetic: a call to a function of the specification is left to the search, as is a power
or a repetition that a large number would blow up. The field is then built at such a length, or
set to such a value, and the change is kept if the constraint holds and no more constraints are
broken than before.
"""

from __future__ import annotations

import ast
import collections
import random
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from fandango.constraints.comparison import ComparisonConstraint
from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.resolvers.base import GenerationContext
from fandango.evolution.algorithm.tablao.resolvers.cardinality import (
    built_to_length,
    length_range,
)
from fandango.evolution.algorithm.tablao.resolvers.derived import _SourceValue
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.tree import DerivationTree

# Passes over the broken constraints.
ROUNDS = 6
# Draws that the moves may fail to solve before they get one pass each.
_UNSOLVED = 3
# Steps of a local search on a draw whose like no move ever solved, though the moves apply to
# every constraint it breaks: up to `_UNSOLVED` such draws, and after them.
_FIRST_STEPS = 250
_DOUBTFUL_STEPS = 32
# The longest length tried, and the lengths or values that fit which are then built.
_MAX_LENGTH = 1024
_BUILT = 6
# Failed builds of a field at one length before that length is not tried again.
_MISSES = 2
# Values drawn for a field too wide to try each of its values.
_DRAWN = 256
# The widest padded number.
_MAX_PADDED = 24

_CALLS = {"len", "str", "bytes", "int", "ord", "abs", "min", "max"}
_Nodes = dict[str, list[DerivationTree]]
# Draws solved and not solved, by the names of the fields that their constraints read.
Tally = dict[frozenset[str], list[int]]
_Replacements = list[tuple[DerivationTree, DerivationTree]]


class _Reads(ast.NodeVisitor):
    """How an arithmetic expression reads its fields; `plain` is False for any other."""

    def __init__(self, fields: Iterable[str]) -> None:
        self.fields = set(fields)
        self.plain = True
        self.lengths: set[str] = set()
        self.values: set[str] = set()
        self.numbers: set[str] = set()  # read as a written number, `int(str(<size>))`
        self.risky: set[str] = set()  # in an exponent

    def names(self, node: ast.AST) -> set[str]:
        found = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
        return found & self.fields

    def visit_Call(self, node: ast.Call) -> None:
        function = node.func
        if isinstance(function, ast.Name) and function.id in _CALLS:
            if function.id == "len" and len(node.args) == 1:
                inner = node.args[0]
                if (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Name)
                    and inner.func.id in ("str", "bytes")
                    and len(inner.args) == 1
                ):
                    inner = inner.args[0]
                    if isinstance(inner, ast.Name) and inner.id in self.fields:
                        self.lengths.add(inner.id)
                        return
                self.plain = False
                return
            if function.id == "int":
                self.numbers |= self.names(node)
        elif not (
            isinstance(function, ast.Attribute)
            and function.attr == "from_bytes"
            and isinstance(function.value, ast.Name)
            and function.value.id == "int"
        ):
            self.plain = False
            return
        for argument in [*node.args, *(k.value for k in node.keywords)]:
            self.visit(argument)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if isinstance(node.op, (ast.Pow, ast.LShift)):
            self.risky |= self.names(node.right)
        elif isinstance(node.op, ast.Mult) and any(
            isinstance(n, ast.Constant) and isinstance(n.value, (str, bytes))
            for n in ast.walk(node)
        ):
            self.plain = False
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in self.fields:
            self.values.add(node.id)
        elif node.id not in ("True", "False"):
            self.plain = False  # a variable of the specification, of any size

    def generic_visit(self, node: ast.AST) -> None:
        if not isinstance(
            node,
            (
                ast.Expression,
                ast.BinOp,
                ast.UnaryOp,
                ast.BoolOp,
                ast.Compare,
                ast.Constant,
                ast.Subscript,
                ast.Slice,
                ast.operator,
                ast.unaryop,
                ast.boolop,
                ast.cmpop,
                ast.expr_context,
            ),
        ):
            self.plain = False
            return
        super().generic_visit(node)


def _reads(constraint: ComparisonConstraint) -> _Reads | None:
    """How a comparison reads its fields, or None if it is not plain arithmetic."""
    reads = _Reads([*constraint._left_searches, *constraint._right_searches])
    try:
        for side in (constraint._left, constraint._right):
            reads.visit(ast.parse(side.strip(), mode="eval"))
    except (SyntaxError, ValueError):
        return None
    return reads if reads.plain else None


class _Known:
    """A field's node in an expression that is evaluated many times: its string and its bytes
    are made once."""

    def __init__(self, node: DerivationTree) -> None:
        self._node = node
        self._str: str | None = None
        self._bytes: bytes | None = None

    def __str__(self) -> str:
        if self._str is None:
            self._str = str(self._node)
        return self._str

    def __bytes__(self) -> bytes:
        if self._bytes is None:
            self._bytes = bytes(self._node)
        return self._bytes

    def __int__(self) -> int:
        return int(self._node)

    def __getitem__(self, item: Any) -> Any:
        return self._node[item]


class Constructor:
    """Repairs broken constraints of plain arithmetic by direct moves on the fields that
    `may_change` allows. `affected` names the constraints that a change of a field can change.

    Example:
        moves = Constructor(constraints, may_change, affected)
        solved = moves.construct(ctx, expired, tally={})
    """

    def __init__(
        self,
        constraints: tuple[Constraint, ...],
        may_change: Callable[[str], bool],
        affected: Callable[[str], tuple[Constraint, ...]],
    ) -> None:
        self._constraints = constraints
        self._may_change = may_change
        self._affected = affected
        self._reads = {
            id(c): reads
            for c in constraints
            if isinstance(c, ComparisonConstraint) and (reads := _reads(c)) is not None
        }
        self._sides = {
            id(c): tuple(
                compile(side.strip(), "<constraint>", "eval")
                for side in (c._left, c._right)
            )
            for c in constraints
            if isinstance(c, ComparisonConstraint) and id(c) in self._reads
        }
        # The lengths each field can have, and those it was not built at, with how often.
        self._ranges: dict[str, tuple[int, int | None]] = {}
        self._misses: collections.Counter[tuple[str, int]] = collections.Counter()
        # The most steps for a local search on the last draw (`construct`), or None.
        self.steps: int | None = None

    def construct(
        self, ctx: GenerationContext, expired: Callable[[], bool], tally: Tally
    ) -> bool:
        """Repair the broken constraints on `ctx.tree`; True if all of them hold.

        `tally` counts the draws solved and not solved, by the fields that the constraints
        with something to say about a draw read. Fields that the moves never brought together
        may not go together at all (AR's BSD members, whose size has to state two lengths):
        after some draws they get one pass each. `steps` then bounds the search by smaller
        moves, which hardly helps where these applied to every constraint still broken.
        """
        kind = frozenset(
            symbol.name()
            for c in self._constraints
            if _applies(c, ctx.tree)
            for symbol in c.get_access_points()
        )
        counts = tally.setdefault(kind, [0, 0])
        doubtful = not counts[0] and counts[1] >= _UNSOLVED
        solved = self._repair(ctx, expired, 1 if doubtful else ROUNDS)
        counts[0 if solved else 1] += 1
        self.steps = None
        if not counts[0] and all(id(c) in self._reads for c in self._broken(ctx.tree)):
            self.steps = _DOUBTFUL_STEPS if doubtful else _FIRST_STEPS
        return solved

    def _repair(
        self, ctx: GenerationContext, expired: Callable[[], bool], rounds: int
    ) -> bool:
        broken = self._broken(ctx.tree)
        for _ in range(rounds):
            moved = False
            order = [c for c in broken if id(c) in self._reads]
            random.shuffle(order)
            for constraint in order:
                if expired():
                    return False
                if all(constraint is not c for c in broken):
                    continue  # met by the move for another one
                assert isinstance(constraint, ComparisonConstraint)
                # The first move that leaves fewer constraints broken, or else the first that
                # leaves as many: that one trades this constraint for another.
                best: tuple[DerivationTree, list[Constraint]] | None = None
                for tree, changed in self._moves(ctx, constraint):
                    after = self._after(tree, changed, constraint, broken)
                    if after is None:
                        continue
                    if best is None or len(after) < len(broken):
                        best = tree, after
                    if len(after) < len(broken):
                        break
                if best is not None:
                    (ctx.tree, broken), moved = best, True
            if not broken:
                return True
            if not moved:
                return False
        return False

    def _broken(self, tree: DerivationTree) -> list[Constraint]:
        return [c for c in self._constraints if not _holds(c, tree)]

    def _after(
        self,
        tree: DerivationTree,
        changed: set[str],
        constraint: Constraint,
        broken: list[Constraint],
    ) -> list[Constraint] | None:
        """The constraints broken on `tree`, in which the fields `changed` differ from the tree
        on which `broken` were; None if `constraint` is among them or if they are more."""
        if not _holds(constraint, tree):
            return None
        touched = {id(c): c for field in changed for c in self._affected(field)}
        after = [c for c in broken if id(c) not in touched]
        for c in touched.values():
            if c is not constraint and not _holds(c, tree):
                after.append(c)
                if len(after) > len(broken):
                    return None
        return after

    def _moves(
        self, ctx: GenerationContext, constraint: ComparisonConstraint
    ) -> Iterator[tuple[DerivationTree, set[str]]]:
        """Trees, with the names of the fields changed there, in which one field that `constraint` reads was changed so that it holds for
        the first occurrence of the others; then the same with the other fields' occurrences
        alike, since a constraint without a quantifier compares every occurrence with every
        other."""
        searches = {**constraint._left_searches, **constraint._right_searches}
        nodes: _Nodes = {
            name: [match.evaluate() for match in search.find(ctx.tree)]
            for name, search in searches.items()
        }
        if not all(
            found and all(isinstance(node, DerivationTree) for node in found)
            for found in nodes.values()
        ):
            return
        names = [
            name
            for name, found in nodes.items()
            if found[0].symbol.is_non_terminal
            and self._may_change(found[0].nonterminal.name())
            and not any(n.read_only or ctx.grammar.is_use_generator(n) for n in found)
            and all(n.symbol == found[0].symbol for n in found)
        ]
        # The smallest field first: its values cost the least to build and to check.
        random.shuffle(names)
        names.sort(key=lambda name: sum(node.size() for node in nodes[name]))
        alike = [
            (node, found[0].deepcopy(copy_parent=False))
            for name, found in nodes.items()
            if name in names
            for node in found[1:]
            if node != found[0]
        ]
        for name in names:
            for replacements in self._changes(ctx, constraint, nodes, name):
                moved = replacements
                yield (
                    ctx.tree.replace_multiple(ctx.grammar, moved),
                    {node.nonterminal.name() for node, _new in moved},
                )
                placed = {id(node) for node, _new in replacements}
                others = [pair for pair in alike if id(pair[0]) not in placed]
                if others:
                    moved = replacements + others
                    yield (
                        ctx.tree.replace_multiple(ctx.grammar, moved),
                        {node.nonterminal.name() for node, _new in moved},
                    )

    def _lengths(
        self, ctx: GenerationContext, symbol: NonTerminal, as_bytes: bool
    ) -> range:
        bounds = self._ranges.get(symbol.name())
        if bounds is None:
            bounds = length_range(ctx.grammar, symbol, as_bytes)
            self._ranges[symbol.name()] = bounds
        low, high = bounds
        return range(
            low, min(high, _MAX_LENGTH) + 1 if high is not None else _MAX_LENGTH + 1
        )

    def _changes(
        self,
        ctx: GenerationContext,
        constraint: ComparisonConstraint,
        nodes: _Nodes,
        name: str,
    ) -> Iterator[_Replacements]:
        """Replacements of every occurrence of one field under which the constraint holds."""
        reads = self._reads[id(constraint)]
        first = nodes[name][0]
        symbol = first.nonterminal
        as_bytes = (
            first.contains_bytes()
            or first.contains_bits()
            or ctx.grammar.contains_bytes(start=symbol)
        )
        variables: dict[str, Any] = {
            **constraint.global_variables,
            **constraint.local_variables,
            **{key: _Known(found[0]) for key, found in nodes.items()},
        }
        left, right = self._sides[id(constraint)]

        def holds(value: Any) -> bool:
            variables[name] = value
            try:
                return constraint._operator.compare(
                    eval(left, variables),  # noqa: S307 - the constraint's own expression
                    eval(right, variables),  # noqa: S307
                )
            except Exception:
                return False

        built = 0
        if name in reads.lengths and name not in reads.values:
            unit: str | bytes = b"0" if as_bytes else "0"
            lengths = [
                n
                for n in self._lengths(ctx, symbol, as_bytes)
                if self._misses[symbol.name(), n] < _MISSES
                and holds(_SourceValue(unit * n))
            ]
            random.shuffle(lengths)
            for length in lengths:
                made: _Replacements = []
                for node in nodes[name]:
                    new = built_to_length(ctx.grammar, symbol, length, as_bytes)
                    if new is None:
                        break
                    made.append((node, new))
                if len(made) < len(nodes[name]):
                    self._misses[symbol.name(), length] += 1
                    continue
                self._misses[symbol.name(), length] = 0
                yield made
                built += 1
                if built >= _BUILT:
                    return
            return
        # The number that the other side states, if it does not read the field.
        number = None
        for side, searches in (
            (left, constraint._left_searches),
            (right, constraint._right_searches),
        ):
            if name not in searches:
                try:
                    number = eval(side, variables)  # noqa: S307
                except Exception:
                    number = None
        width = len(bytes(first)) if as_bytes else len(str(first))
        if name in reads.risky and not (as_bytes and width == 1):
            return  # an exponent of any size
        for value in _values(
            number if name in reads.numbers else None, width, as_bytes
        ):
            if not holds(_SourceValue(value)):
                continue
            parsed = ctx.grammar.parse(value, start=symbol)
            if parsed is None:
                continue
            yield [(node, parsed.deepcopy(copy_parent=False)) for node in nodes[name]]
            built += 1
            if built >= _BUILT:
                return


def _applies(constraint: Constraint, tree: DerivationTree) -> bool:
    """Whether every field that `constraint` reads occurs in `tree`: it holds on any other."""
    if not isinstance(constraint, ComparisonConstraint):
        return False
    return all(
        any(True for _match in search.find(tree))
        for searches in (constraint._left_searches, constraint._right_searches)
        for search in searches.values()
    )


def _holds(constraint: Constraint, tree: DerivationTree) -> bool:
    try:
        return bool(constraint.check(tree))
    except Exception:
        return False


def _values(number: Any, width: int, as_bytes: bool) -> Iterator[str | bytes]:
    """Values worth trying for a field `width` wide: `number` written out and padded, and the
    field's own values if they are few, or some of them."""
    if type(number) is int and number >= 0:
        text = str(number)
        seen = set()
        for wide in [width, *range(len(text), _MAX_PADDED + 1)]:
            for padded in (text.ljust(wide), text.rjust(wide), text.zfill(wide)):
                if padded not in seen:
                    seen.add(padded)
                    yield padded.encode("latin-1") if as_bytes else padded
    if as_bytes and 0 < width <= 8:
        most = 256**width
        numbers = (
            random.sample(range(most), most)
            if most <= _DRAWN
            else [0, 1, *(random.randrange(most) for _ in range(_DRAWN))]
        )
        for value in numbers:
            yield value.to_bytes(width, "big")
