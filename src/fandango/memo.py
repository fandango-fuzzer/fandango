"""A bounded memo for per-tree caches.

The constraints, the evaluator and the grammar memoize what they compute for a tree, keyed by
its hash. Unbounded, these memos keep every tree a run ever checked alive through the failing
trees and k-paths they hold, so a long run grows by up to hundreds of kilobytes per output. A
`BoundedMemo` keeps the `size` most recently used entries; an entry it drops is computed again
when it is next needed.

A constraint's entry holds the failing trees of the tree it checked, and each failing tree
reaches the whole tree through its parents, so every entry keeps one candidate alive. With
some hundred constraint memos of 128 entries, Tablao kept thousands of candidates, several
gigabytes on BMP and PNG; the constraints keep `CONSTRAINT_MEMO_SIZE` entries instead.
"""

from collections import OrderedDict
from typing import Any

# Entries kept per memo.
MEMO_SIZE = 128
# Entries kept per constraint memo (`Constraint.cache`, `SoftValue.cache`).
CONSTRAINT_MEMO_SIZE = 8


class BoundedMemo(OrderedDict[Any, Any]):
    """A mapping that keeps its `size` most recently used entries."""

    def __init__(self, size: int = MEMO_SIZE) -> None:
        super().__init__()
        self.size = size

    def __getitem__(self, key: Any) -> Any:
        value = super().__getitem__(key)
        self.move_to_end(key)
        return value

    def __setitem__(self, key: Any, value: Any) -> None:
        super().__setitem__(key, value)
        self.move_to_end(key)
        if len(self) > self.size:
            self.popitem(last=False)
