"""Fitness caches that hold few entries and few tree nodes.

Fandango caches a constraint's fitness under the hash of the tree it was computed on, 10,000
entries per constraint. A fitness that failed names the nodes it failed on, and a node keeps
its whole tree alive through its parents, so every such entry holds one candidate. On PDF the
caches of its nested constraints grew past 7 GB. Bounded by entries alone they still grow with
the candidates: a ZLIB run, whose candidates reach tens of thousands of nodes, took 9 GB in 27
minutes, most of it in six caches of constraints that inference had made and that had kept
Fandango's bound.

`FitnessCache` counts an entry as the nodes of the tree it keeps, and `shrink_caches` gives
one to every constraint it reaches. Tablao's search revisits few trees, and those at once:
with 64 entries a constraint's cache was hit as often as with 2 (13% on BMP, 27% on TGA). Each
class has its own copy of each constraint (538 caches on BMP), and after 45 seconds BMP held
1.4 GB with 64 entries in each and 0.7 GB with 2. `parsed_cache` bounds what a class's parser
remembers in the same way.
"""

from __future__ import annotations

from typing import Any

from cachetools import LRUCache

from fandango.constraints.base import GeneticBase
from fandango.language.tree import DerivationTree

# Entries and tree nodes a constraint's cache may hold.
CACHE_ENTRIES = 4
CACHE_NODES = 100_000
# Trees, and their nodes, the parser of one grammar may remember.
PARSED_ENTRIES = 1_000
PARSED_NODES = 10_000


def kept_nodes(value: Any) -> int:
    """The nodes of the tree a cached fitness keeps alive, or 1 if it keeps none.

    `value` is a constraint's fitness, the evaluator's (fitness, failing trees, suggestion) or
    a parsed tree.
    """
    if isinstance(value, DerivationTree):
        return int(value.size())
    trees = (
        value[1] if isinstance(value, tuple) else getattr(value, "failing_trees", None)
    )
    if not trees:
        return 1
    node = trees[0].tree
    while node.parent is not None:
        node = node.parent
    return int(node.size())


class FitnessCache(LRUCache[Any, Any]):
    """The least recently used fitnesses, at most `entries` of them keeping at most `nodes`
    tree nodes between them. A fitness that keeps more than that on its own is not kept."""

    def __init__(self, entries: int = CACHE_ENTRIES, nodes: int = CACHE_NODES) -> None:
        super().__init__(maxsize=nodes, getsizeof=kept_nodes)
        self._entries = entries

    def __setitem__(self, key: Any, value: Any) -> None:
        try:
            super().__setitem__(key, value)
        except ValueError:
            # Larger than the cache: computed again if the tree comes back.
            self.pop(key, None)
            return
        while len(self) > self._entries:
            self.popitem()


def parsed_cache() -> FitnessCache:
    """A cache for the trees of one grammar's parser. Fandango's keeps 10,000 of any size, and
    every class has a parser: on TGA they held 235,000 nodes after 30 seconds, more with every
    output."""
    return FitnessCache(PARSED_ENTRIES, PARSED_NODES)


def shrink_caches(constraints: Any) -> None:
    """Give every constraint reachable from `constraints`, nested ones included, a
    `FitnessCache` in place of Fandango's; one that has it keeps its entries."""
    seen: set[int] = set()
    pending = [constraints]
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, (list, tuple, set, frozenset)):
            pending.extend(item)
        elif isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, GeneticBase):
            cache = getattr(item, "cache", None)
            if isinstance(cache, LRUCache) and not isinstance(cache, FitnessCache):
                item.cache = FitnessCache()  # type: ignore[attr-defined]
            pending.extend(vars(item).values())
