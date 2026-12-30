"""Random strings that match a regular expression, compiled once per pattern.

`getone(pattern)` returns what `exrex.getone(pattern)` returns and draws the same random
numbers in the same order, so a seeded run gives the same strings. exrex parses the pattern
and rebuilds every character class on each call; here both happen once per pattern.
"""

from collections.abc import Callable
from random import choice, randint
from typing import Any

import exrex
from exrex import CATEGORIES, IS_PY36_OR_GREATER

# exrex has no types.
_EXREX: Any = exrex
# The operation codes of parsed patterns, as exrex names them.
_OPS: Any = _EXREX.sre_parse

_Step = str | Callable[[dict[Any, Any]], str]
# Lists are annotated without their element type on purpose: Fandango's test runs check
# such annotations on a random element, and that draw would change what a seeded run makes.


class _Unsupported(Exception):
    pass


def _compile(items: list[Any], limit: int) -> _Step:
    """What `exrex._randone(items, limit, grouprefs)` returns: a constant, or a function of
    the group references that makes the same draws in the same order."""
    steps = []
    for op, arg in items:
        if op == _OPS.IN:
            steps.append(_one_of(_EXREX._in(arg)))
        elif op == _OPS.LITERAL:
            steps.append(chr(arg))
        elif op == _OPS.CATEGORY:
            steps.append(_one_of(CATEGORIES.get(arg, [""])))
        elif op == _OPS.ANY:
            steps.append(_one_of(CATEGORIES["category_any"]))
        elif op in (_OPS.MAX_REPEAT, _OPS.MIN_REPEAT):
            low, high = arg[0], arg[1]
            if high + 1 - low >= limit:
                high = low + limit - 1
            steps.append(_repeat(low, high, _compile(list(arg[2]), limit)))
        elif op == _OPS.BRANCH:
            steps.append(_branch([_compile(list(b), limit) for b in arg[1]]))
        elif op in (_OPS.SUBPATTERN, _OPS.ASSERT):
            inner = arg[3] if IS_PY36_OR_GREATER and op == _OPS.SUBPATTERN else arg[1]
            steps.append(_group(arg[0], _compile(list(inner), limit)))
        elif op in (_OPS.AT, _OPS.ASSERT_NOT):
            continue
        elif op == _OPS.NOT_LITERAL:
            chars = list(CATEGORIES["category_any"])
            if chr(arg) in chars:
                chars.remove(chr(arg))
            steps.append(_one_of(chars))
        elif op == _OPS.GROUPREF:
            steps.append(_reference(arg))
        else:
            raise _Unsupported(op)
    merged = steps[:1]
    for step in steps[1:]:
        if isinstance(step, str) and isinstance(merged[-1], str):
            merged[-1] += step
        else:
            merged.append(step)
    if not merged:
        return ""
    if len(merged) == 1:
        return merged[0]

    def sequence(groups: dict[Any, Any]) -> str:
        return "".join([s if isinstance(s, str) else s(groups) for s in merged])

    return sequence


def _one_of(chars: list[Any]) -> _Step:
    def one(groups: dict[Any, Any]) -> str:
        picked: str = choice(chars)
        return picked

    one.chars = chars  # type: ignore[attr-defined]
    return one


def _repeat(low: int, high: int, body: _Step) -> _Step:
    chars = getattr(body, "chars", None)
    if chars is not None:

        def repeat(groups: dict[Any, Any]) -> str:
            return "".join([choice(chars) for _ in range(randint(low, high))])
    elif isinstance(body, str):

        def repeat(groups: dict[Any, Any]) -> str:
            return body * randint(low, high)
    else:

        def repeat(groups: dict[Any, Any]) -> str:
            return "".join([body(groups) for _ in range(randint(low, high))])

    return repeat


def _branch(alternatives: list[Any]) -> _Step:
    def branch(groups: dict[Any, Any]) -> str:
        picked = choice(alternatives)
        return picked if isinstance(picked, str) else picked(groups)

    return branch


def _group(name: object, body: _Step) -> _Step:
    def group(groups: dict[Any, Any]) -> str:
        made = body if isinstance(body, str) else body(groups)
        if name:
            groups[name] = made
        return made

    return group


def _reference(name: object) -> _Step:
    def reference(groups: dict[Any, Any]) -> str:
        made: str = groups[name]
        return made

    return reference


_SAMPLERS: dict[tuple[str, int], Callable[[], str]] = {}


def getone(pattern: str, limit: int = 20) -> str:
    """A random string that matches `pattern`: `exrex.getone(pattern, limit)`, compiled."""
    sampler = _SAMPLERS.get((pattern, limit))
    if sampler is None:
        try:
            compiled = _compile(_EXREX.parse(pattern), limit)
        except _Unsupported:

            def sampler() -> str:
                made: str = _EXREX.getone(pattern, limit)
                return made
        else:
            if isinstance(compiled, str):

                def sampler() -> str:
                    return compiled
            else:

                def sampler() -> str:
                    return compiled({})

        _SAMPLERS[(pattern, limit)] = sampler
    return sampler()


def sample(items: list[Any]) -> str | None:
    """A random string that matches the parsed items of a pattern, whose repetitions take any
    count they allow; None if the sampler does not know an operation in them."""
    try:
        compiled = _compile(items, 1 << 32)
    except _Unsupported:
        return None
    return compiled if isinstance(compiled, str) else compiled({})
