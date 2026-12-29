"""
Quantified (recursive) def-use enforcement.

Scalar def-use (`str(<use>) == str(<decl>)`) is fixed by the REFERENCE resolver. The
recursive case, in which every element of a *nested, repeated* structure must match its own
partner (e.g. each XML element's close tag equals its open tag), is expressed as a quantified
constraint `forall <e> in <elem>: str(<e>.<open>.<tag>) == str(<e>.<close>.<tag>)`. Such a
constraint exposes no top-level access points (its references are scoped inside the body), so
before the fix its fields were never classified and the coupling went unenforced (a fuzzer
emits mismatched tags almost always).

The fix routes a quantified constraint's body fields to the ResidualSolver, whose
suggestion-repair applies the quantifier's aggregated per-binding equality fixes. These tests
pin that matched tags hold at arbitrary nesting depth, and that the negative control (a
mismatch) is genuinely rejected.
"""

from __future__ import annotations

import random

from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.tablao.sampler import PartitionSampler
from fandango.language.parse.parse import parse

# A minimal recursive matched-delimiter grammar: <elem> nests, and each element's close tag
# must equal its open tag. `<open>`/`<close>` wrap a shared `<tag>` so the def-use is a clean
# per-element coupling (the XML well-formedness shape, distilled).
SPEC = r"""
<start> ::= <elem>
<elem>  ::= <open> <body> <close>
<open>  ::= "<" <tag> ">"
<close> ::= "</" <tag> ">"
<body>  ::= "" | <elem>
<tag>   ::= "a" | "b" | "c" | "d"
where forall <e> in <elem>:
    str(<e>.<open>.<tag>) == str(<e>.<close>.<tag>)
"""


def _hard(constraints):
    return [c for c in constraints if isinstance(c, Constraint)]


def _matched(s: str) -> bool:
    """Structurally verify every open tag is closed by the same tag (a stack check)."""
    stack: list[str] = []
    i = 0
    while i < len(s):
        if s.startswith("</", i):
            j = s.index(">", i)
            name = s[i + 2 : j]
            if not stack or stack.pop() != name:
                return False
            i = j + 1
        elif s[i] == "<":
            j = s.index(">", i)
            stack.append(s[i + 1 : j])
            i = j + 1
        else:
            i += 1
    return not stack


def test_recursive_tags_match_at_every_depth():
    """Every emitted nested document has all open/close tags matched, and satisfies the spec."""
    random.seed(0)
    grammar, constraints = parse(SPEC, use_stdlib=True, use_cache=False)
    hard = _hard(constraints)
    trees = list(PartitionSampler(grammar, constraints).generate(200))
    assert len(trees) == 200
    # The constraint itself must hold (engine's own check) ...
    assert all(all(c.check(t) for c in hard) for t in trees)
    # ... and an independent structural stack-check must agree (results not vacuous).
    saw_nested = False
    for t in trees:
        s = str(t)
        assert _matched(s), f"unmatched tags: {s!r}"
        if s.count("<") > 2:  # at least one level of nesting
            saw_nested = True
    assert saw_nested, "expected some nested documents across 200 outputs"


def test_mismatched_tags_rejected():
    """Negative control: a hand-built mismatched document fails the constraint."""
    grammar, constraints = parse(SPEC, use_stdlib=True, use_cache=False)
    hard = _hard(constraints)
    bad = grammar.parse("<a></b>")
    assert bad is None or not all(c.check(bad) for c in hard)


def test_recursive_defuse_reproducible_under_seed():
    """Same seed -> identical matched-tag outputs (residual repair stays deterministic)."""

    def run():
        random.seed(7)
        grammar, constraints = parse(SPEC, use_stdlib=True, use_cache=False)
        return [str(t) for t in PartitionSampler(grammar, constraints).generate(40)]

    assert run() == run()
