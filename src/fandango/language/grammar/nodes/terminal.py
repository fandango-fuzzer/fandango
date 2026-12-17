import functools
import random
import re
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, Optional

import exrex

import fandango.language.grammar.nodes as nodes
from fandango.errors import FandangoValueError
from fandango.language.grammar.has_settings import HasSettings
from fandango.language.grammar.nodes.node import Node, NodeType
from fandango.language.symbols import Symbol, Terminal
from fandango.language.tree import DerivationTree
from fandango.language.tree_value import TreeValueType
from fandango.logger import LOGGER

if TYPE_CHECKING:
    import fandango.language.grammar.node_visitors

_SP: Any = exrex.sre_parse  # type: ignore[attr-defined]
_CATS: dict[Any, Any] = exrex.CATEGORIES
_ANY_STR: tuple[str, ...] = tuple(_CATS["category_any"])


def _const_str(s: str) -> Callable[[], str]:
    def _sample() -> str:
        return s

    return _sample


def _sample_in(av: Any, lo: int, hi: int) -> Callable[[], str]:
    neg = False
    intervals: list[tuple[int, int]] = []
    singles: list[int] = []
    for op, val in av:
        if op == _SP.NEGATE:
            neg = True
        elif op == _SP.RANGE:
            intervals.append(val)
        elif op == _SP.LITERAL:
            singles.append(val)
        elif op == _SP.CATEGORY:
            singles.extend(ord(c) for c in _CATS.get(val, ()))

    _ri, _chs, _ch, _chr = random.randint, random.choices, random.choice, chr
    if neg:
        excl = set(singles)
        pool = tuple(
            c
            for c in _ANY_STR
            if ord(c) not in excl and not any(a <= ord(c) <= b for a, b in intervals)
        )
    else:
        span = len(singles) + sum(b - a + 1 for a, b in intervals)
        if span == 0:
            return _const_str("")
        if span <= 512:
            chars = [chr(c) for c in singles]
            for a, b in intervals:
                chars.extend(chr(c) for c in range(a, b + 1))
            pool = tuple(chars)
        else:
            ivs = tuple(intervals + [(c, c) for c in singles])
            wts = tuple(b - a + 1 for a, b in ivs)

            def _sample_intervals() -> str:
                k = lo if lo == hi else _ri(lo, hi)
                return "".join(_chr(_ri(a, b)) for a, b in _chs(ivs, weights=wts, k=k))

            return _sample_intervals

    if not pool:
        return _const_str("")
    if lo == 1 and hi == 1:

        def _sample_one() -> str:
            return _ch(pool)

        return _sample_one

    def _sample_many() -> str:
        return "".join(_chs(pool, k=lo if lo == hi else _ri(lo, hi)))

    return _sample_many


def _repeat_fn(fn: Callable[[], str], lo: int, hi: int) -> Callable[[], str]:
    _ri = random.randint

    def _sample() -> str:
        return "".join(fn() for _ in range(lo if lo == hi else _ri(lo, hi)))

    return _sample


def _branch_fn(brs: tuple[Callable[[], str], ...]) -> Callable[[], str]:
    _ch = random.choice

    def _sample() -> str:
        return _ch(brs)()

    return _sample


def _seq_fn(pts: tuple[Callable[[], str], ...]) -> Callable[[], str]:
    def _sample() -> str:
        return "".join(fn() for fn in pts)

    return _sample


@functools.lru_cache(maxsize=None)
def _compile_regex_sampler(pattern: str, limit: int = 20) -> Callable[[], str]:
    parsed = exrex.parse(pattern)  # type: ignore[no-untyped-call]

    def compile_seq(seq: Any) -> Callable[[], str]:
        parts: list[Callable[[], str]] = []
        lit: list[int] = []

        def flush() -> None:
            if lit:
                parts.append(_const_str("".join(chr(c) for c in lit)))
                lit.clear()

        for op, av in seq:
            if op == _SP.LITERAL:
                lit.append(av)
                continue
            flush()
            if op == _SP.IN:
                parts.append(_sample_in(av, 1, 1))
            elif op == _SP.ANY:
                parts.append(_sample_in([(_SP.NEGATE, None)], 1, 1))
            elif op == _SP.CATEGORY:
                parts.append(_sample_in([(_SP.CATEGORY, av)], 1, 1))
            elif op == _SP.NOT_LITERAL:
                parts.append(_sample_in([(_SP.NEGATE, None), (_SP.LITERAL, av)], 1, 1))
            elif op in (_SP.MAX_REPEAT, _SP.MIN_REPEAT):
                lo, hi, sub = av
                hi = min(hi, lo + limit - 1) if hi + 1 - lo >= limit else hi
                sub_list = list(sub)
                if len(sub_list) == 1 and sub_list[0][0] in (
                    _SP.IN,
                    _SP.ANY,
                    _SP.CATEGORY,
                ):
                    s_op, s_av = sub_list[0]
                    cs = (
                        s_av
                        if s_op == _SP.IN
                        else (
                            [(_SP.NEGATE, None)]
                            if s_op == _SP.ANY
                            else [(_SP.CATEGORY, s_av)]
                        )
                    )
                    parts.append(_sample_in(cs, lo, hi))
                else:
                    parts.append(_repeat_fn(compile_seq(sub_list), lo, hi))
            elif op == _SP.BRANCH:
                parts.append(_branch_fn(tuple(compile_seq(list(b)) for b in av[1])))
            elif op in (_SP.SUBPATTERN, _SP.ASSERT):
                parts.append(
                    compile_seq(list(av[3] if op == _SP.SUBPATTERN else av[1]))
                )
            elif op in (_SP.AT, _SP.ASSERT_NOT):
                continue
            else:
                raise NotImplementedError

        flush()
        if not parts:
            return _const_str("")
        if len(parts) == 1:
            return parts[0]
        return _seq_fn(tuple(parts))

    try:
        return compile_seq(parsed)
    except NotImplementedError:

        def _fallback() -> str:
            res: str = exrex.getone(pattern, limit)  # type: ignore[no-untyped-call]
            return res

        return _fallback


class TerminalNode(Node):
    def __init__(
        self,
        symbol: Terminal,
        grammar_settings: Sequence[HasSettings],
    ):
        self.symbol = symbol
        self._regex_sampler: Optional[Callable[[], str | bytes]] = None
        self._regex_pattern_str: str = ""
        self._regex_is_bytes: bool = False
        super().__init__(
            NodeType.TERMINAL, grammar_settings, distance_to_completion=1.0
        )

    def to_symbol(self) -> Symbol:
        return self.symbol

    def _get_regex_sampler(self) -> Callable[[], str | bytes]:
        if self._regex_sampler is not None:
            return self._regex_sampler
        if self.symbol.is_type(TreeValueType.BYTES):
            pat = self.symbol.value().to_string("latin-1")
            self._regex_is_bytes = True
            fn = _compile_regex_sampler(pat)

            def _bytes_sampler() -> bytes:
                return fn().encode("latin-1")

            self._regex_sampler = _bytes_sampler
        elif self.symbol.is_type(TreeValueType.STRING):
            pat = str(self.symbol.value())
            self._regex_is_bytes = False
            self._regex_sampler = _compile_regex_sampler(pat)
        else:
            raise FandangoValueError(f"Unsupported type: {self.symbol.value().type_}")
        self._regex_pattern_str = pat
        return self._regex_sampler

    def fuzz(
        self,
        parent: DerivationTree,
        grammar: "fandango.language.grammar.grammar.Grammar",
        max_nodes: int = 100,
        in_message: bool = False,
    ) -> None:
        repetitions = 1
        # Gmutator mutation (1a)
        if random.random() < self.settings.get("terminal_should_repeat"):
            if random.random() < 0.5:
                repetitions = 0
                return  # nop, don't add a node
            else:
                repetitions = nodes.MAX_REPETITIONS
        for _ in range(repetitions):
            if not self.symbol.is_regex:
                parent.add_child(DerivationTree(self.symbol))
            else:
                sampler = self._get_regex_sampler()
                invert_prob = self.settings.get("invert_regex")
                if invert_prob and random.random() < invert_prob:
                    pattern = self._regex_pattern_str
                    instance: Optional[str | bytes] = None
                    for _ in range(self.settings.get("max_out_of_regex_tries")):
                        attempt = exrex.getone(".*")  # type: ignore[no-untyped-call]
                        assert isinstance(attempt, str)
                        if not re.match(pattern, attempt):
                            instance = (
                                attempt.encode("latin-1")
                                if self._regex_is_bytes
                                else attempt
                            )
                            break
                    if instance is None:
                        LOGGER.warning(
                            f"Failed to generate a non-matching regex: {pattern}, falling back to matching regex"
                        )
                        instance = sampler()
                else:
                    instance = sampler()
                parent.add_child(DerivationTree(Terminal(instance)))

    def accept(
        self,
        visitor: "fandango.language.grammar.node_visitors.node_visitor.NodeVisitor[fandango.language.grammar.node_visitors.node_visitor.AggregateType, fandango.language.grammar.node_visitors.node_visitor.ResultType]",
    ) -> Any:  # should be ResultType, beartype falls on its face
        return visitor.visitTerminalNode(self)

    def format_as_spec(self) -> str:
        return self.symbol.format_as_spec()

    def __repr__(self) -> str:
        return f"TerminalNode({self.symbol!r})"
