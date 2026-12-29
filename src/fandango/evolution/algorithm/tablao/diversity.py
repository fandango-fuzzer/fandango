"""
Value distance between members of one class.

Partition testing decides the class of an input; within the class, candidates can be chosen by
structural novelty alone (new productions and k-paths, `sampler.tree_features`). Once a class
has seen its productions, every candidate then adds nothing, and the first unseen one is
emitted, so the members of a class are spread only as far as the grammar's random choices
spread them. With `use_art` the sampler instead takes the candidate whose values are farthest
from the class's earlier outputs: fixed-size-candidate-set adaptive random testing (Chen,
Leung and Mak 2004) inside one class.

The distance compares terminal values aligned by position in the derivation tree. A tree's
*value profile* maps each terminal to its value, keyed by the chain of up to three nonterminals
above it and its rank among the terminals with that chain (the second byte under
`<row_pixels>`). The sources of a generator count as part of the tree: PNG's pixel rows are
the source of its compressed image data, which alone would hide them. Two profiles differ at a shared key by `|a - b| / 255` for one-byte or
one-character values (capped at 1) and by 0 or 1 for longer values; a key that only one
profile has counts 1. The distance is the mean over the keys of both profiles, in [0, 1].
Inputs of different sizes thus differ on every position one of them lacks, and inputs of
equal structure differ by how far apart their values are.

This is not the byte 4-gram distance the evaluation reports (`harness/metrics.py`): it reads
the tree, not the serialization, compares values numerically and position by position, and
ignores the n-grams that cross field boundaries.

Key entry points:
    value_profile(tree)          -> dict
    profile_distance(a, b)       -> float in [0, 1]
"""

from __future__ import annotations

from typing import Any

from fandango.language.tree import DerivationTree

# Nonterminals above a terminal that name its position (as the k-paths of the novelty
# features).
_CHAIN = 3
# Spread of a one-byte or one-character value.
_SCALE = 255.0


def value_profile(tree: DerivationTree) -> dict[tuple[Any, ...], object]:
    """Terminal values keyed by (nonterminal chain, rank among terminals with that chain), of
    the first `_PROFILE_TERMINALS` terminals in pre-order: a large image holds thousands of pixel
    bytes, and the profiles a class remembers would otherwise fill gigabytes."""
    profile: dict[tuple[Any, ...], object] = {}
    ranks: dict[tuple[str, ...], int] = {}
    stack: list[tuple[DerivationTree, tuple[str, ...]]] = [(tree, ())]
    while stack:
        node, chain = stack.pop()
        symbol = node.symbol
        if symbol.is_non_terminal:
            chain = (node.nonterminal.name(),) + chain[: _CHAIN - 1]
            # A generator's sources hold the values it encodes (PNG's scanlines under the
            # compressed image data), so they are part of the profile.
            stack.extend((source, chain) for source in reversed(node.sources))
            stack.extend((child, chain) for child in reversed(node.children))
            continue
        value: Any = symbol.value()._value
        if isinstance(value, (bytes, str)) and len(value) == 1:
            value = value[0] if isinstance(value, bytes) else ord(value)
        rank = ranks.get(chain, 0)
        ranks[chain] = rank + 1
        profile[(chain, rank)] = value
        if len(profile) >= _PROFILE_TERMINALS:
            break
    return profile


def profile_distance(
    a: dict[tuple[Any, ...], object], b: dict[tuple[Any, ...], object]
) -> float:
    """Mean distance over the union of two profiles' keys (0 for equal values)."""
    if len(a) > len(b):
        a, b = b, a
    if not b:
        return 0.0
    shared = 0
    total = 0.0
    for key, x in a.items():
        y = b.get(key, _MISSING)
        if y is _MISSING:
            continue
        shared += 1
        if x == y:
            continue
        if type(x) is int and type(y) is int:
            total += min(1.0, abs(x - y) / _SCALE)
        else:
            total += 1.0
    unshared = len(a) + len(b) - 2 * shared
    return (total + unshared) / (len(a) + len(b) - shared)


_MISSING = object()
# Terminals a value profile holds (`value_profile`).
_PROFILE_TERMINALS = 512
