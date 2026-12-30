"""
Direct moves for residual constraints of plain arithmetic.

A field read by several constraints is residual, and the local search changes it a byte or an
element at a time. Rules that relate lengths and numbers need more at once: AR's size field is
a number padded with spaces to ten characters that states the length of the data, which has to
be even or odd to match the padding byte. A step that changes one digit, one space or one byte
of data breaks as much as it repairs.

`Constructor` takes one broken constraint at a time and one of the fields it reads, and finds
the lengths (`len(str(<spaces>))`) or the values (`int(str(<size>))`, `bytes(<index>)[0]`) of
that field under which the constraint holds. It evaluates the constraint's own expressions
for that, with the other fields as they are, so nothing is assumed about its form except that it
is arithmetic: a call to a function of the specification is left to the search, as is a power
or a repetition that a large number would blow up. The field is then built at such a length, or
set to such a value, and the change is kept if the constraint holds and no more constraints are
broken than before.

A constraint may join comparisons with `and` and `or`, and may be inside a `forall`: then the
occurrences for which it is broken (AR's members) are repaired one at a time.
"""

from __future__ import annotations

import ast
import collections
import random
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from fandango.constraints.comparison import ComparisonConstraint
from fandango.constraints.conjunction import ConjunctionConstraint
from fandango.constraints.constraint import Constraint
from fandango.constraints.disjunct import DisjunctionConstraint
from fandango.constraints.forall import ForallConstraint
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
# The widest padded number, and numbers other than the stated one that are tried.
_MAX_PADDED = 24
_OTHERS = 4

_CALLS = {"len", "str", "bytes", "int", "ord", "abs", "min", "max"}
_Nodes = dict[str, list[DerivationTree]]
_Scope = dict[NonTerminal, DerivationTree]
# How often each broken constraint is broken, by its id: once, or per occurrence (`forall`).
_Broken = dict[int, int]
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


class _Statement:
    """A constraint of plain arithmetic: comparisons joined by `and` and `or`, for each
    combination of the variables that `quantifiers` bind."""

    def __init__(
        self,
        quantifiers: list[ForallConstraint],
        body: Constraint,
        leaves: dict[int, tuple[ComparisonConstraint, _Reads]],
    ) -> None:
        self.quantifiers = quantifiers
        self.body = body
        self.leaves = leaves
        self.sides = {
            key: tuple(
                compile(side.strip(), "<constraint>", "eval")
                for side in (leaf._left, leaf._right)
            )
            for key, (leaf, _reads_) in leaves.items()
        }

    @staticmethod
    def of(constraint: Constraint) -> _Statement | None:
        """`constraint` as a statement, or None if it is not plain arithmetic."""
        quantifiers: list[ForallConstraint] = []
        while isinstance(constraint, ForallConstraint):
            if not isinstance(constraint.bound, NonTerminal):
                return None
            quantifiers.append(constraint)
            constraint = constraint.statement
        leaves: dict[int, tuple[ComparisonConstraint, _Reads]] = {}
        pending = [constraint]
        while pending:
            part = pending.pop()
            if isinstance(part, (ConjunctionConstraint, DisjunctionConstraint)):
                pending += part.constraints
            elif (
                isinstance(part, ComparisonConstraint)
                and (reads := _reads(part)) is not None
            ):
                leaves[id(part)] = part, reads
            else:
                return None
        return _Statement(quantifiers, constraint, leaves)

    def scopes(self, tree: DerivationTree) -> Iterator[_Scope]:
        """Each combination of nodes that the quantifiers bind on `tree`."""

        def bind(depth: int, scope: _Scope) -> Iterator[_Scope]:
            if depth == len(self.quantifiers):
                yield scope
                return
            quantifier = self.quantifiers[depth]
            assert isinstance(quantifier.bound, NonTerminal)
            for match in quantifier.search.quantify(tree, scope):
                yield from bind(
                    depth + 1, {**scope, quantifier.bound: match.evaluate()}
                )

        return bind(0, {})

    def failing(self, tree: DerivationTree) -> list[_Scope]:
        """The combinations for which the statement does not hold on `tree`."""
        return [
            scope for scope in self.scopes(tree) if not _holds(self.body, tree, scope)
        ]

    def nodes(self, tree: DerivationTree, scope: _Scope) -> dict[int, _Nodes]:
        """Per comparison, the occurrences of each field it reads; without the comparisons
        that hold because a field they read does not occur."""
        found = {
            key: {
                name: [match.evaluate() for match in search.find(tree, scope)]
                for searches in (leaf._left_searches, leaf._right_searches)
                for name, search in searches.items()
            }
            for key, (leaf, _reads_) in self.leaves.items()
        }
        return {key: nodes for key, nodes in found.items() if all(nodes.values())}

    def holds(self, part: Constraint, values: dict[int, dict[str, Any]]) -> bool:
        """Whether `part` of the body holds, given the variables of its comparisons."""
        if isinstance(part, ConjunctionConstraint):
            return all(self.holds(c, values) for c in part.constraints)
        if isinstance(part, DisjunctionConstraint):
            return any(self.holds(c, values) for c in part.constraints)
        variables = values.get(id(part))
        if variables is None:
            return True
        assert isinstance(part, ComparisonConstraint)
        left, right = self.sides[id(part)]
        try:
            return part._operator.compare(
                eval(left, variables),  # noqa: S307 - the constraint's own expression
                eval(right, variables),  # noqa: S307
            )
        except Exception:
            return False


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
        self._statements = {
            id(c): statement
            for c in constraints
            if (statement := _Statement.of(c)) is not None
        }
        # The lengths each field can have, and those it was not built at, with how often.
        self._ranges: dict[str, tuple[int, int | None]] = {}
        self._misses: collections.Counter[tuple[str, int]] = collections.Counter()
        # Draws solved and not solved, of these constraints only (`construct`'s tally may be
        # shared with other classes), and the counts of the last draw.
        self._own: Tally = {}
        self._counts: list[list[int]] = []
        # The constraints that some move met on the last draw, though others broke.
        self._met: set[int] = set()
        # The most steps for a local search on the last draw (`construct`), or None.
        self.steps: int | None = None

    def construct(
        self, ctx: GenerationContext, expired: Callable[[], bool], tally: Tally
    ) -> bool:
        """Repair the broken constraints on `ctx.tree`; True if all of them hold.

        `tally` counts the draws solved and not solved, by the fields that the constraints
        with something to say about a draw read. Fields that the moves never brought together
        may not go together at all (an AR archive in an archive has an even length, so the
        class of the odd ones is empty): after some draws they get one pass each. `steps` then
        bounds the search by smaller moves, if all constraints still broken are plain. Before
        that it bounds it less, and only where a move met each of them, but not all at once.
        A draw that the search solves counts (`found`), and after 8, 16, 32... draws in vain
        it is not bounded.
        """
        kind = frozenset(
            symbol.name()
            for c in self._constraints
            if self._applies(c, ctx.tree)
            for symbol in c.get_access_points()
        )
        self._counts = [t.setdefault(kind, [0, 0]) for t in (tally, self._own)]
        self._met.clear()
        unsolved = max((n for done, n in self._counts if not done), default=0)
        doubtful = unsolved >= _UNSOLVED
        solved = self._repair(ctx, expired, 1 if doubtful else ROUNDS)
        for counts in self._counts:
            counts[0 if solved else 1] += 1
        self.steps = None
        if any(not done for done, _n in self._counts):
            broken = self._broken(ctx.tree).keys()
            if doubtful:
                again = unsolved >= 8 and unsolved & (unsolved - 1) == 0
                if not again and broken <= self._statements.keys():
                    self.steps = _DOUBTFUL_STEPS
            elif broken <= self._met:
                self.steps = _FIRST_STEPS
        return solved

    def found(self) -> None:
        """Count the last draw as solved: the search did it."""
        for counts in self._counts:
            counts[0] += 1

    def _applies(self, constraint: Constraint, tree: DerivationTree) -> bool:
        """Whether a plain constraint reads fields that occur in `tree`: it holds on any
        other."""
        statement = self._statements.get(id(constraint))
        return statement is not None and any(
            len(statement.nodes(tree, scope)) == len(statement.leaves)
            for scope in statement.scopes(tree)
        )

    def _repair(
        self, ctx: GenerationContext, expired: Callable[[], bool], rounds: int
    ) -> bool:
        broken = self._broken(ctx.tree)
        for _ in range(rounds):
            moved = False
            order = [c for c in self._constraints if id(c) in self._statements]
            random.shuffle(order)
            for constraint in order:
                statement = self._statements[id(constraint)]
                stuck = 0  # occurrences that no move repairs
                while broken.get(id(constraint), 0) > stuck:
                    if expired():
                        return False
                    scopes = statement.failing(ctx.tree)
                    if len(scopes) <= stuck:
                        break
                    # The first move that leaves fewer constraints broken, or else the first
                    # that leaves as many: that one trades this constraint for another.
                    best: tuple[DerivationTree, _Broken] | None = None
                    most = sum(broken.values())
                    for tree, changed in self._moves(ctx, statement, scopes[stuck]):
                        after = self._after(tree, changed, constraint, broken)
                        if after is None:
                            continue
                        fewer = sum(after.values()) < most
                        if best is None or fewer:
                            best = tree, after
                        if fewer:
                            break
                    if best is None:
                        stuck += 1
                    else:
                        (ctx.tree, broken), moved = best, True
            if not broken:
                return True
            if not moved:
                return False
        return False

    def _broken(self, tree: DerivationTree) -> _Broken:
        counts = {id(c): self._count(c, tree) for c in self._constraints}
        return {key: count for key, count in counts.items() if count}

    def _count(self, constraint: Constraint, tree: DerivationTree) -> int:
        """How often `constraint` is broken on `tree`: once, or per occurrence."""
        if _holds(constraint, tree):
            return 0
        statement = self._statements.get(id(constraint))
        if statement is None or not statement.quantifiers:
            return 1
        return max(1, len(statement.failing(tree)))

    def _after(
        self,
        tree: DerivationTree,
        changed: set[str],
        constraint: Constraint,
        broken: _Broken,
    ) -> _Broken | None:
        """The constraints broken on `tree`, in which the fields `changed` differ from the tree
        on which `broken` were; None if `constraint` is broken as often as it was, or if there
        are more."""
        count = self._count(constraint, tree)
        if count >= broken[id(constraint)]:
            return None
        self._met.add(id(constraint))
        touched = {id(c): c for field in changed for c in self._affected(field)}
        touched.pop(id(constraint), None)
        after = {key: n for key, n in broken.items() if key not in touched}
        after[id(constraint)] = count
        most, total = sum(broken.values()), sum(after.values())
        for key, other in touched.items():
            count = self._count(other, tree)
            after[key] = count
            total += count
            if total > most:
                return None
        return {key: n for key, n in after.items() if n}

    def _moves(
        self, ctx: GenerationContext, statement: _Statement, scope: _Scope
    ) -> Iterator[tuple[DerivationTree, set[str]]]:
        """Trees, with the names of the fields changed there, in which one field that
        `statement` reads was changed so that it holds for the first occurrence of the others;
        then the same with the other fields' occurrences alike, since a constraint without a
        quantifier compares every occurrence with every other."""
        leaves = statement.nodes(ctx.tree, scope)
        # Two names may stand for one field: they change together.
        fields: dict[tuple[int, ...], tuple[set[str], list[DerivationTree]]] = {}
        for nodes in leaves.values():
            for name, found in nodes.items():
                if not all(isinstance(node, DerivationTree) for node in found):
                    return
                fields.setdefault(tuple(map(id, found)), (set(), found))[0].add(name)
        changeable = [
            (names, found)
            for names, found in fields.values()
            if found[0].symbol.is_non_terminal
            and self._may_change(found[0].nonterminal.name())
            and not any(n.read_only or ctx.grammar.is_use_generator(n) for n in found)
            and all(n.symbol == found[0].symbol for n in found)
        ]
        # The smallest field first: its values cost the least to build and to check.
        random.shuffle(changeable)
        changeable.sort(key=lambda field: sum(node.size() for node in field[1]))
        alike = [
            (node, found[0].deepcopy(copy_parent=False))
            for _names, found in changeable
            for node in found[1:]
            if node != found[0]
        ]
        for names, found in changeable:
            for replacements in self._changes(ctx, statement, leaves, names, found):
                placed = {id(node) for node, _new in replacements}
                others = [pair for pair in alike if id(pair[0]) not in placed]
                for moved in [
                    replacements,
                    *([replacements + others] if others else []),
                ]:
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
        statement: _Statement,
        leaves: dict[int, _Nodes],
        names: set[str],
        found: list[DerivationTree],
    ) -> Iterator[_Replacements]:
        """Replacements of every occurrence of the field that `names` stand for, under which
        the statement holds."""
        symbol = found[0].nonterminal
        as_bytes = (
            found[0].contains_bytes()
            or found[0].contains_bits()
            or ctx.grammar.contains_bytes(start=symbol)
        )
        values: dict[int, dict[str, Any]] = {}
        known: dict[int, _Known] = {}
        for key, nodes in leaves.items():
            leaf = statement.leaves[key][0]
            values[key] = {**leaf.global_variables, **leaf.local_variables}
            for name, occurrences in nodes.items():
                first = occurrences[0]
                values[key][name] = known.setdefault(id(first), _Known(first))
        places = [
            (values[key], name)
            for key, nodes in leaves.items()
            for name in nodes.keys() & names
        ]

        def holds(value: Any) -> bool:
            for variables, name in places:
                variables[name] = value
            return statement.holds(statement.body, values)

        reads = [statement.leaves[key][1] for key in leaves]
        built = 0
        if not any(names & read.values for read in reads):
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
                for node in found:
                    new = built_to_length(ctx.grammar, symbol, length, as_bytes)
                    if new is None:
                        break
                    made.append((node, new))
                if len(made) < len(found):
                    self._misses[symbol.name(), length] += 1
                    continue
                self._misses[symbol.name(), length] = 0
                yield made
                built += 1
                if built >= _BUILT:
                    return
            return
        # The numbers that the other sides state, if they do not read the field.
        numbers = []
        for key in leaves:
            leaf, read = statement.leaves[key]
            if not names & read.numbers:
                continue
            for side, searches in zip(
                statement.sides[key],
                (leaf._left_searches, leaf._right_searches),
                strict=True,
            ):
                if not names & searches.keys():
                    try:
                        numbers.append(eval(side, values[key]))  # noqa: S307
                    except Exception:
                        continue
        width = len(bytes(found[0])) if as_bytes else len(str(found[0]))
        if any(names & read.risky for read in reads) and not (as_bytes and width == 1):
            return  # an exponent of any size
        for value in _values(numbers, width, as_bytes):
            if not holds(_SourceValue(value)):
                continue
            parsed = ctx.grammar.parse(value, start=symbol)
            if parsed is None:
                continue
            yield [(node, parsed.deepcopy(copy_parent=False)) for node in found]
            built += 1
            if built >= _BUILT:
                return


def _holds(
    constraint: Constraint, tree: DerivationTree, scope: _Scope | None = None
) -> bool:
    try:
        if scope:
            return constraint.fitness(tree, dict(scope)).success
        return bool(constraint.check(tree))
    except Exception:
        return False


def _values(numbers: list[Any], width: int, as_bytes: bool) -> Iterator[str | bytes]:
    """Values worth trying for a field `width` wide: `numbers` written out and padded, and the
    field's own values if they are few, or some of them."""
    seen = set()
    for number in numbers:
        if type(number) is not int or number < 0:
            continue
        # Others than the number itself, for an inequality.
        most = max(number + 1, 10 ** min(width, _MAX_PADDED))
        others = [random.randrange(most) for _ in range(_OTHERS)]
        others += [random.randrange(number + 1) for _ in range(_OTHERS)]
        for stated in [number, *others, number + 1, max(number - 1, 0)]:
            text = str(stated)
            wides = [width, *range(len(text), _MAX_PADDED + 1)]
            for wide in wides if stated == number else [width, len(text)]:
                for padded in (text.ljust(wide), text.rjust(wide), text.zfill(wide)):
                    if padded not in seen:
                        seen.add(padded)
                        yield padded.encode("latin-1") if as_bytes else padded
    if as_bytes and 0 < width <= 8:
        most = 256**width
        drawn = (
            random.sample(range(most), most)
            if most <= _DRAWN
            else [0, 1, *(random.randrange(most) for _ in range(_DRAWN))]
        )
        for value in drawn:
            yield value.to_bytes(width, "big")
