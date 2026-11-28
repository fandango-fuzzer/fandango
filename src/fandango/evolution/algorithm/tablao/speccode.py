"""The lines and branches of a specification's own code that an output runs.

A specification holds Python: the helper functions its constraints call (a checksum, a
bound read from a header, a rule on how chunks may follow each other). An output whose
constraints are checked runs some of that code, and two outputs with the same derivation
can run different parts of it: a frame rectangle that lies inside the image takes one
branch of the rule that checks it, the first frame another.

`SpecCode` records, for the check of one output, the lines and the branches of the helper
functions that ran, as goals beside the options and iteration counts of `goals.py`: an
output that runs a line no output ran brings something new. It uses `sys.monitoring`
(Python 3.12): each place reports once and is then switched off until the next output's
check begins, so a loop over a thousand bytes costs one report. Recording added nothing
measurable to a check of a PNG or an ICC output, and a tenth of a millisecond to one of an
XML output.

Only functions defined by the specification's own code are watched, and only inside
`watched()`. The expressions written in `where` clauses are compiled anew when they are
evaluated and are not followed. Without `sys.monitoring`, or with its slot taken by
another tool, nothing is recorded and every output runs the empty set.
"""

from __future__ import annotations

import contextlib
import sys
import types
from collections.abc import Iterator
from typing import Any

from fandango.evolution.algorithm.tablao.goals import Goal
from fandango.language.grammar.grammar import Grammar

# One of the two slots of `sys.monitoring` that are free for any tool.
_TOOL = 3
_monitoring: Any = getattr(sys, "monitoring", None)
# Whether the slot is ours, the name of each code object watched, and the places of the
# check that is being recorded (None between checks).
_ready: bool | None = None
_names: dict[types.CodeType, str] = {}
_now: set[Goal] | None = None


def _line(code: types.CodeType, number: int) -> Any:
    if _now is not None:
        _now.add(("l", _names.get(code, ""), number, 0))
    return _monitoring.DISABLE


def _branch(code: types.CodeType, source: int, destination: int) -> Any:
    if _now is not None:
        _now.add(("b", _names.get(code, ""), source, destination))
    return _monitoring.DISABLE


def _slot() -> bool:
    """Take the monitoring slot, once for the process; False if there is none to take."""
    global _ready
    if _ready is None:
        _ready = False
        if _monitoring is not None:
            try:
                _monitoring.use_tool_id(_TOOL, "tablao")
                _monitoring.register_callback(_TOOL, _monitoring.events.LINE, _line)
                _monitoring.register_callback(_TOOL, _monitoring.events.BRANCH, _branch)
                _ready = True
            except ValueError:
                pass  # another tool has the slot
    return _ready


class SpecCode:
    """The helper functions of a specification, and what a check of an output runs of them."""

    def __init__(self, grammar: Grammar, enabled: bool = True) -> None:
        """`enabled=False` watches nothing (an ablation): no check records a line or branch."""
        found: set[types.CodeType] = set()

        def add(code: types.CodeType) -> None:
            # A specification's code is run from its text, not from a file.
            if code in found or code.co_filename != "<string>":
                return
            found.add(code)
            for constant in code.co_consts:
                if isinstance(constant, types.CodeType):
                    add(constant)

        for scope in grammar.get_spec_env():
            for value in list(scope.values()):
                code = getattr(getattr(value, "__func__", value), "__code__", None)
                if isinstance(code, types.CodeType):
                    add(code)
        self._codes = sorted(found, key=lambda code: (code.co_firstlineno, code.co_name)) if enabled else []
        self._open = 0

    @property
    def active(self) -> bool:
        """Whether checks are being recorded now."""
        return self._open > 0

    @contextlib.contextmanager
    def watched(self) -> Iterator[None]:
        """Watch the specification's helper functions inside the block."""
        if not self._codes or not _slot():
            yield
            return
        events = _monitoring.events.LINE | _monitoring.events.BRANCH
        if self._open == 0:
            for code in self._codes:
                _names[code] = f"{code.co_qualname}:{code.co_firstlineno}"
                _monitoring.set_local_events(_TOOL, code, events)
        self._open += 1
        try:
            yield
        finally:
            self._open -= 1
            if self._open == 0:
                for code in self._codes:
                    _monitoring.set_local_events(_TOOL, code, 0)
                    _names.pop(code, None)

    def begin(self) -> None:
        """Start recording the check of one output: every place reports again."""
        global _now
        if self._open:
            _now = set()
            _monitoring.restart_events()

    def end(self) -> frozenset[Goal]:
        """The lines and branches that ran since `begin`."""
        global _now
        ran, _now = _now, None
        return frozenset(ran) if ran else frozenset()
