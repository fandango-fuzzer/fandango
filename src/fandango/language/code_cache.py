"""Compiled Python expressions from a specification, kept so that each is compiled once.

`eval` of a string compiles it on every call, which costs more than evaluating most
constraint and generator expressions.
"""

import functools
from types import CodeType


@functools.lru_cache(maxsize=4096)
def compiled_expression(text: str) -> CodeType:
    """The code `eval(text, ...)` runs: like `eval`, leading spaces and tabs are ignored and
    the code is named "<string>"."""
    return compile(text.lstrip(" \t"), "<string>", "eval")
