"""The pace of Python's cyclic garbage collector while Tablao works.

A node of a derivation tree refers to its parent, so a tree is a cycle and reference counting
frees none: every candidate a search discards waits for the collector. Python collects its
youngest generation every 700 allocations, and what survives two such collections moves to
the oldest. A candidate takes far more allocations than that to build, so every candidate
reached the oldest generation, and each collection of it walks all the outputs the run has
made so far. With the default pace those collections took 245 of 722 seconds on ZLIB, 82 of
360 on ICC, and between a tenth and a quarter of the time on JPG, PNG and PHP.

`paced` collects the youngest generation every `YOUNG` allocations instead. Most candidates
are then freed young, and the oldest generation is collected twenty to thirty times less
often: on ICC the collector's share of the time fell from 25% to 9%, on ZLIB from 37% to 14%,
and ZLIB made 1,534 outputs in ten minutes against 1,152. Garbage waits longer, which costs
memory (1.0 GB against 0.5 GB at the peak on ZLIB). 20,000 and 50,000 allocations left the
share at 14 to 16%; 200,000 and 1,000,000 gained no more and took more memory.
"""

from __future__ import annotations

import contextlib
import gc
import os
from collections.abc import Iterator

# Allocations between two collections of the youngest generation (0: Python's own pace).
YOUNG = int(os.environ.get("TABLAO_YOUNG", 100_000))


class _Pace:
    """What the open blocks of `paced` share."""

    before: tuple[int, int, int] | None = (
        None  # the thresholds to go back to, if changed
    )
    blocks = 0  # how many are open


_pace = _Pace()


@contextlib.contextmanager
def paced() -> Iterator[None]:
    """Collect the youngest generation every `YOUNG` allocations inside the block.

    The thresholds are the process's, so the blocks count themselves: the first one opened
    sets the pace and the last one closed puts back what was there, in whatever order they
    close (two generators can be open at a time). A pace that is slower already, or one that
    was changed inside the block, is left alone.
    """
    if _pace.blocks == 0:
        now = gc.get_threshold()
        if 0 < now[0] < YOUNG:
            _pace.before = now
            gc.set_threshold(YOUNG, now[1], now[2])
    _pace.blocks += 1
    try:
        yield
    finally:
        _pace.blocks -= 1
        if _pace.blocks == 0 and _pace.before is not None:
            if gc.get_threshold()[0] == YOUNG:
                gc.set_threshold(*_pace.before)
            _pace.before = None
