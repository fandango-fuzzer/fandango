"""
Fill a field constrained to a domain.

A DOMAIN field is constrained only by single-field predicates (`int(<x>) > 5`,
`<m> in S`). The resolver tries to sample the satisfying domain *directly* (fast, no
rejection):
  - membership `f(<x>) in [literals]` -> pick an element of the literal set;
  - numeric inequalities `f(<x>) </<=/>/>= n` -> pick an integer in the satisfying window.
Both require `f` to be an invertible single-nonterminal wrapper (bare / int / str / float /
bytes); a numeric bound may also read the field through `int.from_bytes`.
Each direct candidate is verified with `constraint.check`; on any failure (unrecognized
shape, parse error, sparse range) it falls back to bounded field-local rejection sampling,
which keeps the resolver sound and general.
"""

from __future__ import annotations

import random
import re
from typing import Literal, cast

from fandango.constraints.comparison import ComparisonConstraint
from fandango.constraints.constraint import Constraint
from fandango.constraints.expression import ExpressionConstraint
from fandango.constraints.failing_tree import Comparison
from fandango.evolution.algorithm.tablao.classifier import FieldClass
from fandango.evolution.algorithm.tablao.dependencies import (
    _INVERTIBLE_WRAPPERS,
    _MARK,
    _single_nt_side,
)
from fandango.evolution.algorithm.tablao.resolvers.base import (
    GenerationContext,
    Resolver,
)
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.tree import DerivationTree

_ByteOrder = Literal["big", "little"]

DEFAULT_MAX_TRIES = 64
# Window for sampling an unbounded numeric side (e.g. `> 5` -> [6, 6 + WINDOW]).
_RANGE_WINDOW = 1024


# Rounds of rejection sampling without a value, in a row and with none ever found, after
# which a field gets one try a round (`DomainResolver._rejection_value`).
_FRUITLESS_ROUNDS = 3


class DomainResolver(Resolver):
    """Fills a domain-constrained field by direct sampling, then rejection fallback.

    Responsibility: produce a value satisfying the field's single-field constraints,
    touching no other field. Prefers closed-form domain sampling; verifies every candidate.

    Example:
        # int(<a>) in [1, 2, 3] -> "2";  int(<a>) > 5 -> e.g. "37"
        DomainResolver(field_class).value(ctx, "<a>")
    """

    def __init__(
        self, field_class: FieldClass, *, max_tries: int = DEFAULT_MAX_TRIES
    ) -> None:
        """Initialize with the DOMAIN-classified field and a rejection-fallback budget."""
        self._fc = field_class
        self._max_tries = max_tries
        # Set by a producer, which keeps it from draw to draw: the rounds of rejection
        # sampling in a row that found no value for this field, and those that found one.
        self.tally: list[int] | None = None

    def value(
        self, ctx: GenerationContext, field: str
    ) -> str | bytes | DerivationTree | None:
        """Return a satisfying value (a string, bytes or a tree of the field), or None to keep
        an already-valid fuzzed value."""
        target = ctx.node_of(field)
        if target is None:
            return None
        if self._satisfies(ctx.tree):
            return None  # current fuzzed value already valid

        # Bytes membership (`bytes(<x>) in [b'..', ...]`, a binary discriminant): the
        # numeric path below cannot represent these literals, and rejection sampling almost
        # never hits a specific multi-byte tag. Pick a member directly and return raw bytes.
        bytes_choice = self._direct_bytes_value(field)
        if bytes_choice is not None and self._candidate_ok(ctx, field, bytes_choice):
            return bytes_choice

        signed = self._signed_value(ctx, field, target)
        if signed is not None:
            return signed

        direct = self._direct_value(field)
        if direct is not None:
            # A numeric bound stated through `int.from_bytes(bytes(<f>), 'big'/'little')` means
            # the field is a raw multi-byte integer: serialize the chosen value to bytes of the
            # field's current width and parse THAT back (a decimal string would never parse into
            # a byte field).
            order = self._byte_order(field)
            if order is not None:
                encoded = self._encode_bytes(direct, target, order)
                if encoded is not None and self._candidate_ok(ctx, field, encoded):
                    return encoded
            elif self._candidate_ok(ctx, field, direct):
                return direct

        return self._rejection_value(ctx, field)

    def _signed_value(
        self, ctx: GenerationContext, field: str, target: DerivationTree
    ) -> bytes | None:
        """A value for a field whose every constraint bounds its signed byte value or that
        value's magnitude (`abs(int.from_bytes(bytes(<h>), 'little', signed=True)) <= 4`, BMP's
        height), encoded in the field's width; None for any other shape.
        """
        orders: set[str] = set()
        low, high = None, None  # bounds on the value
        magnitude_low, magnitude_high = 0, None  # bounds on its magnitude
        for constraint in self._fc.constraints:
            shape = _signed_wrapper(_numeric_field_wrapper(constraint, field))
            bound = _numeric_bound(constraint, field) if shape is not None else None
            if shape is None or bound is None:
                return None
            order, is_abs = shape
            orders.add(order)
            lo, hi = bound
            if is_abs:
                if lo is not None:
                    magnitude_low = max(magnitude_low, lo)
                if hi is not None:
                    magnitude_high = (
                        hi if magnitude_high is None else min(magnitude_high, hi)
                    )
            else:
                if lo is not None:
                    low = lo if low is None else max(low, lo)
                if hi is not None:
                    high = hi if high is None else min(high, hi)
        if len(orders) != 1:
            return None
        (order,) = orders
        if magnitude_high is not None:
            low = -magnitude_high if low is None else max(low, -magnitude_high)
            high = magnitude_high if high is None else min(high, magnitude_high)
        if low is None:
            low = (0 if high is None else high) - _RANGE_WINDOW
        if high is None:
            high = low + _RANGE_WINDOW
        candidates = (
            [
                v
                for v in range(low, high + 1)
                if abs(v) >= magnitude_low
                and (magnitude_high is None or abs(v) <= magnitude_high)
            ]
            if high - low <= 4 * _RANGE_WINDOW
            else []
        )
        if not candidates:
            return None
        value = random.choice(candidates)
        try:
            encoded = value.to_bytes(
                len(target.to_bytes()), cast(_ByteOrder, order), signed=True
            )
        except (OverflowError, AttributeError):
            return None
        return encoded if self._candidate_ok(ctx, field, encoded) else None

    def _byte_order(self, field: str) -> str | None:
        """The byte order if the field's domain is stated via `int.from_bytes`, else None."""
        for constraint in self._fc.constraints:
            order = _from_bytes_order(_numeric_field_wrapper(constraint, field))
            if order is not None:
                return order
        return None

    @staticmethod
    def _encode_bytes(value: str, target: DerivationTree, order: str) -> bytes | None:
        """Serialize a decimal candidate to bytes of the field's current width, or None."""
        try:
            width = len(target.to_bytes())
            return int(value).to_bytes(width, cast(_ByteOrder, order))
        except (ValueError, OverflowError, AttributeError):
            return None

    def _direct_bytes_value(self, field: str) -> bytes | None:
        """Pick a member of an intersected `bytes(<field>) in [..]` literal set, or None."""
        allowed: set[bytes] | None = None
        for constraint in self._fc.constraints:
            members = _bytes_membership_set(constraint, field)
            if members is None:
                return (
                    None  # any non-bytes-membership constraint => defer to numeric path
                )
            allowed = members if allowed is None else (allowed & members)
        if not allowed:
            return None
        return random.choice(sorted(allowed))

    # --- direct sampling ---------------------------------------------------------

    def _bounds(
        self, field: str
    ) -> tuple[set[int] | None, int | None, int | None] | None:
        """Gather (allowed_set, real_low, real_high) from the field's constraints.

        Returns None if any constraint has an unrecognized shape (caller falls back to
        rejection). `real_low`/`real_high` are None when unbounded on that side.
        """
        allowed: set[int] | None = None
        low: int | None = None
        high: int | None = None
        for constraint in self._fc.constraints:
            members = _membership_set(constraint, field)
            if members is not None:
                allowed = members if allowed is None else (allowed & members)
                continue
            bound = _numeric_bound(constraint, field)
            if bound is not None:
                lo, hi = bound
                if lo is not None:
                    low = lo if low is None else max(low, lo)
                if hi is not None:
                    high = hi if high is None else min(high, hi)
                continue
            return None
        return allowed, low, high

    def _direct_value(self, field: str) -> str | None:
        """Compute a candidate value by closed-form domain sampling, or None."""
        bounds = self._bounds(field)
        if bounds is None:
            return None
        allowed, low, high = bounds

        if allowed is not None:
            lo = 0 if low is None else low
            hi = _RANGE_WINDOW if high is None else high
            candidates = [v for v in allowed if lo <= v <= hi]
            if not candidates:
                return None
            return str(random.choice(sorted(candidates)))

        if low is not None or high is not None:
            lo = 0 if low is None else max(0, low)
            hi = lo + _RANGE_WINDOW if high is None else high
            if hi < lo:
                return None
            return str(random.randint(lo, hi))

        return None

    def _trial_all(
        self, ctx: GenerationContext, field: str, value: str | bytes | DerivationTree
    ) -> DerivationTree | None:
        """Build a trial tree with EVERY occurrence of `field` set to `value`.

        The DOMAIN constraint is per-occurrence (a bare `<dim>` binds every match), and the
        producer applies a resolved value to ALL occurrences (`set_field`). Verifying against a
        single-node replacement while sibling occurrences keep stale fuzzed values would reject
        a perfectly valid candidate whenever a sibling is still out of domain (e.g. MediaBox's
        two `<dim>`s), forcing a pointless rejection-sampling storm AND leaving the field
        unrepaired. Mirroring `set_field` here makes the check match the real application.
        """
        symbol = NonTerminal(field)
        parsed: DerivationTree | None
        if isinstance(value, DerivationTree):
            parsed = value.deepcopy(copy_parent=False)  # the caller keeps the original
        else:
            parsed = ctx.grammar.parse(value, start=symbol)
        if parsed is None:
            return None
        nodes = ctx.tree.find_all_nodes(symbol)
        if not nodes:
            return ctx.tree
        replacements = [
            (n, parsed if i == 0 else parsed.deepcopy(copy_parent=False))
            for i, n in enumerate(nodes)
        ]
        return ctx.tree.replace_multiple(ctx.grammar, replacements)

    def _candidate_ok(
        self, ctx: GenerationContext, field: str, value: str | bytes | DerivationTree
    ) -> bool:
        """Verify a candidate parses and satisfies the constraints on ALL occurrences."""
        trial = self._trial_all(ctx, field, value)
        return trial is not None and self._satisfies(trial)

    # --- rejection fallback ------------------------------------------------------

    def _rejection_value(
        self, ctx: GenerationContext, field: str
    ) -> DerivationTree | None:
        """Bounded field-local rejection sampling; None if no value found.

        The candidate is the fuzzed tree itself, never its text parsed back: parsing a long
        field whose grammar admits many derivations (TAR's 512-byte blocks) took minutes and
        gigabytes per candidate.
        """
        symbol = NonTerminal(field)
        tally = self.tally
        tries = self._max_tries
        if tally is not None and not tally[1] and tally[0] >= _FRUITLESS_ROUNDS:
            # No draw of this field has ever held: a field that spans the tree, whose
            # constraint reads sizes and offsets that are settled after the fields (ICC's
            # whole profile, drawn 64 times in every draw of every class for nothing). One
            # try a round keeps the door open.
            tries = 1
        for _ in range(tries):
            tree = ctx.grammar.fuzz(symbol)
            if self._candidate_ok(ctx, field, tree):
                if tally is not None:
                    tally[0], tally[1] = 0, tally[1] + 1
                return tree
        if tally is not None:
            tally[0] += 1
        return None

    def _satisfies(self, tree: DerivationTree) -> bool:
        """Whether all of the field's constraints hold on `tree`."""
        return all(c.check(tree) for c in self._fc.constraints)


def _membership_set(constraint: Constraint, field: str) -> set[int] | None:
    """Extract the literal set of `f(<field>) in [..]`, or None if not that shape."""
    if not isinstance(constraint, ExpressionConstraint):
        return None
    if len(constraint.searches) != 1:
        return None
    placeholder, search = next(iter(constraint.searches.items()))
    access = search.get_access_points()
    if not access or access[0].name() != field:
        return None
    expression = constraint.expression
    if " in " not in expression:
        return None
    lhs, _sep, rhs = expression.partition(" in ")
    if lhs.strip().replace(placeholder, _MARK) not in _INVERTIBLE_WRAPPERS:
        return None
    try:
        values = eval(  # noqa: S307 - evaluating a spec-author literal list
            rhs.strip(),
            dict(constraint.global_variables),
            dict(constraint.local_variables),
        )
        return {int(v) for v in values}
    except Exception:
        return None


def _bytes_membership_set(constraint: Constraint, field: str) -> set[bytes] | None:
    """Extract the literal set of `bytes(<field>) in [b'..', ...]`, or None if not that shape.

    The mirror of `_membership_set` for binary discriminants: the wrapper must be `bytes(X)`
    (or bare `X` over a byte field) and every literal must coerce to `bytes`. Returns None for
    any non-bytes membership so the caller falls back to the numeric/rejection path.
    """
    if not isinstance(constraint, ExpressionConstraint):
        return None
    if len(constraint.searches) != 1:
        return None
    placeholder, search = next(iter(constraint.searches.items()))
    access = search.get_access_points()
    if not access or access[0].name() != field:
        return None
    expression = constraint.expression
    if " in " not in expression:
        return None
    lhs, _sep, rhs = expression.partition(" in ")
    if lhs.strip().replace(placeholder, _MARK) not in _INVERTIBLE_WRAPPERS:
        return None
    try:
        values = eval(  # noqa: S307 - evaluating a spec-author literal list
            rhs.strip(),
            dict(constraint.global_variables),
            dict(constraint.local_variables),
        )
        # Only a genuine bytes/bytearray literal set is a binary discriminant. `int`/`str`
        # literals belong to the numeric/string membership path (`bytes(1)` would silently
        # build a zero byte, hijacking integer membership).
        values = list(values)
        if not values or not all(isinstance(v, (bytes, bytearray)) for v in values):
            return None
        members = {bytes(v) for v in values}
    except Exception:
        return None
    return members or None


# A binary numeric field stated as `int.from_bytes(bytes(<f>), 'big'/'little')`. Recognized in
# addition to the decimal `int(X)` wrapper so binary numeric domains (image dimensions) get
# the same closed-form sampling as decimal ones.
_FROM_BYTES = re.compile(
    r"int\.from_bytes\(\s*(?:bytes\(X\)|X)\s*,\s*['\"](big|little)['\"]\s*\)"
)


def _from_bytes_order(wrapper: str | None) -> str | None:
    """Return 'big'/'little' if `wrapper` is an `int.from_bytes` numeric wrapper, else None."""
    if wrapper is None:
        return None
    match = _FROM_BYTES.fullmatch(wrapper)
    return match.group(1) if match else None


# A signed binary numeric field, or its magnitude:
# `abs(int.from_bytes(bytes(<f>), 'little', signed=True))`.
_SIGNED_FROM_BYTES = re.compile(
    r"(abs\(\s*)?int\.from_bytes\(\s*(?:bytes\(X\)|X)\s*,\s*['\"](big|little)['\"]\s*,"
    r"\s*signed\s*=\s*True\s*\)(\s*\))?"
)


def _signed_wrapper(wrapper: str | None) -> tuple[str, bool] | None:
    """`(byte order, is magnitude)` for a signed `int.from_bytes` wrapper, else None."""
    if wrapper is None:
        return None
    match = _SIGNED_FROM_BYTES.fullmatch(wrapper)
    if match is None or bool(match.group(1)) != bool(match.group(3)):
        return None
    return match.group(2), bool(match.group(1))


def _is_numeric_wrapper(wrapper: str) -> bool:
    """True for a wrapper whose value is a single-field integer (decimal or byte-encoded)."""
    return (
        wrapper in _INVERTIBLE_WRAPPERS
        or _from_bytes_order(wrapper) is not None
        or _signed_wrapper(wrapper) is not None
    )


def _numeric_field_wrapper(constraint: Constraint, field: str) -> str | None:
    """The field-side wrapper of a single-field numeric inequality `f(<field>) <op> n`, or None.

    Returns the wrapper string (e.g. `int(X)`, `int.from_bytes(bytes(X), 'big')`) when `field`
    is the sole nonterminal on one side of a `<`/`<=`/`>`/`>=` comparison whose other side is a
    constant; None for any other shape.
    """
    if not isinstance(constraint, ComparisonConstraint):
        return None
    if constraint._operator not in (
        Comparison.GREATER,
        Comparison.GREATER_EQUAL,
        Comparison.LESS,
        Comparison.LESS_EQUAL,
    ):
        return None
    left = _single_nt_side(constraint._left, constraint._left_searches)
    right = _single_nt_side(constraint._right, constraint._right_searches)
    if (
        left is not None
        and left[0] == field
        and _is_numeric_wrapper(left[1])
        and right is None
    ):
        return left[1] if not constraint._right_searches else None
    if (
        right is not None
        and right[0] == field
        and _is_numeric_wrapper(right[1])
        and left is None
    ):
        return right[1] if not constraint._left_searches else None
    return None


def _numeric_bound(
    constraint: Constraint, field: str
) -> tuple[int | None, int | None] | None:
    """Return integer (low, high) bounds from `f(<field>) <op> n`, or None.

    `None` for a bound means unbounded on that side. Returns None entirely if the
    constraint is not a single-field numeric inequality over `field`.
    """
    if (
        not isinstance(constraint, ComparisonConstraint)
        or _numeric_field_wrapper(constraint, field) is None
    ):
        return None

    left = _single_nt_side(constraint._left, constraint._left_searches)
    field_on_left = (
        left is not None and left[0] == field and _is_numeric_wrapper(left[1])
    )
    if field_on_left:
        const_expr = constraint._right
    else:
        const_expr = constraint._left

    try:
        bound = int(
            constraint.eval(
                const_expr,
                constraint.global_variables,
                dict(constraint.local_variables),
            )
        )
    except Exception:
        return None

    op = constraint._operator
    # Normalize so the operator reads `field <op> bound`.
    if not field_on_left:
        op = op.invert()

    if op is Comparison.GREATER:
        return bound + 1, None
    if op is Comparison.GREATER_EQUAL:
        return bound, None
    if op is Comparison.LESS:
        return None, bound - 1
    if op is Comparison.LESS_EQUAL:
        return None, bound
    return None
