"""Input and grammar diversity of a directory of pickled Fandango outputs.

    python scripts/diversity.py SPEC.fan DIR [DIR ...]

Each DIR holds `*.pickle` files written by `fandango fuzz --format pickle`. Per DIR it reports:

  samples      number of pickles read (one cut short by the end of a run is left out)
  unique_out   distinct output byte strings
  unique_str   distinct derivation structures (the tree with terminal values removed)
  nt_cov       nonterminals reachable from <start> that occur in some sample
  edge_cov     grammar edges parent -> child nonterminal (reachable from <start>) that occur
  max_share    share of samples taken by the most frequent structure
  valid        share of samples that satisfy every hard constraint of SPEC
"""

import collections
import glob
import hashlib
import json
import os
import pickle
import sys

from fandango.constraints.constraint import Constraint
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.parse.parse import parse
from fandango.language.symbols.non_terminal import NonTerminal


def grammar_targets(spec: str):
    """Nonterminals and parent -> child edges reachable from <start>, and the constraints."""
    with open(spec) as fp:
        grammar, constraints = parse(fp, use_cache=False)
    children: dict[str, set[str]] = {}
    for symbol, node in grammar.rules.items():
        found, todo = set(), [node]
        while todo:
            n = todo.pop()
            if isinstance(n, NonTerminalNode):
                found.add(n.symbol.name())
            else:
                todo.extend(n.children())
        children[symbol.name()] = found
    reachable, stack = set(), ["<start>"]
    while stack:
        name = stack.pop()
        if name in reachable or name not in children:
            continue
        reachable.add(name)
        stack.extend(children[name])
    edges = {(p, c) for p in reachable for c in children[p] if c in reachable}
    hard = [c for c in constraints if isinstance(c, Constraint)]
    return reachable, edges, hard


def walk(tree, nts: set[str], edges: set[tuple[str, str]]) -> str:
    """Collect nonterminals and edges of `tree`; return a structure signature."""
    parts = []
    stack = [(tree, None, False)]
    while stack:
        node, parent, closing = stack.pop()
        if closing:
            parts.append(")")
            continue
        if isinstance(node.symbol, NonTerminal):
            name = node.symbol.name()
            nts.add(name)
            if parent is not None:
                edges.add((parent, name))
            parts.append("(" + name)
            stack.append((node, None, True))
            for child in reversed(node.children):
                stack.append((child, name, False))
        else:
            parts.append("t")
    return hashlib.sha1("".join(parts).encode()).hexdigest()


def measure(spec_targets, directory: str) -> dict:
    reachable, grammar_edges, hard = spec_targets
    nts, edges, outputs, shapes = set(), set(), set(), collections.Counter()
    valid = samples = 0
    files = sorted(glob.glob(os.path.join(directory, "**", "*.pickle"), recursive=True))
    for path in files:
        try:
            with open(path, "rb") as fp:
                tree = pickle.load(fp)
        except (EOFError, pickle.UnpicklingError):
            # The file a run was writing when its time ran out.
            print(f"{path}: cut short, not counted", file=sys.stderr)
            continue
        samples += 1
        shapes[walk(tree, nts, edges)] += 1
        outputs.add(hashlib.sha1(tree.to_bytes()).hexdigest())
        valid += all(c.check(tree) for c in hard)
    n = max(samples, 1)
    return {
        "dir": directory,
        "samples": samples,
        "unique_out": len(outputs),
        "unique_str": len(shapes),
        "nt_cov": round(len(nts & reachable) / max(len(reachable), 1), 4),
        "edge_cov": round(len(edges & grammar_edges) / max(len(grammar_edges), 1), 4),
        "max_share": round(max(shapes.values(), default=0) / n, 4),
        "valid": round(valid / n, 4),
        "grammar_nts": len(reachable),
        "grammar_edges": len(grammar_edges),
    }


if __name__ == "__main__":
    sys.setrecursionlimit(100000)
    targets = grammar_targets(sys.argv[1])
    for d in sys.argv[2:]:
        print(json.dumps(measure(targets, d)))
