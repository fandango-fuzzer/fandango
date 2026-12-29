"""Trees for values whose rule needs no parser, while Tablao works.

Fandango turns a value into a tree of a symbol with its general parser: the value a
generator made, a field a constraint computed, a repair's suggestion. That parser takes its
input a byte at a time, about 50 microseconds each. Where the rule is a sequence of chunks
(`<data> ::= <chunk256>{...} <chunk16>{...} <byte1>{...}`, the way a specification keeps a
long opaque payload in few nodes), the tree can be read off the value: WOFF2's compressed
font data, 2,300 bytes on average, took 112 ms to parse, fourteen times an output, which was
84% of a WOFF2 run.

`direct` gives `Grammar.parse` a way around the parser for two shapes of rule, inside its
block:

- a ladder: a sequence of nonterminals, each alone or repeated, whose own rules are one
  literal or one regular expression of a fixed width. The value is cut from the left, each
  repetition taking as many chunks as fit (the split that the usual counts, n // 256,
  n % 256 // 16, n % 16, ask for). A computed count is the constraints' part, as it is after
  a parse; a count with fixed bounds is kept here.
- a leaf: a rule that is one literal or one regular expression, which the value matches in
  full.

Any other rule, and any value these do not fit, goes to the parser as before. The trees are
the parser's: the same nodes, leaves and repetition origins.

The block also keeps the sources of generated values. Fandango holds beside a generator's
output the trees it was made from, and works them out again, by the inverse generator and the
parser, for every such output in a part of a tree that is replaced. A copy of a PNG that has one
text chunk more replaces the whole file, and the scanlines behind its unchanged image data were
parsed again: 464 bytes under a rule of optional passes took the parser over 10 seconds, and
runs of a minute stood still for half of it. `known` notes the sources of an output's generated
values, and a value noted gets a copy of them in place of a parse. They are also the sources the
value was made from, where a parse gives some derivation of an ambiguous rule.
"""

from __future__ import annotations

import contextlib
import importlib
import math
from collections.abc import Callable, Iterator
from typing import Any

from cachetools import LRUCache

from fandango.evolution.algorithm.tablao.caches import FitnessCache, parsed_cache
from fandango.evolution.algorithm.tablao.fold import regex_width
from fandango.language.grammar import ParsingMode
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.concatenation import Concatenation
from fandango.language.grammar.nodes.node import Node
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.repetition import Repetition
from fandango.language.grammar.nodes.terminal import TerminalNode
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.symbols.terminal import Terminal, _compile
from fandango.language.tree import DerivationTree
from fandango.language.tree_value import TreeValueType

# Python's own parser of regular expressions has no types.
_regex_parser: Any = importlib.import_module("re._parser")

# A value's type, a test of one chunk of it, and the chunk's width (None: any).
_Check = tuple[type, Callable[[Any], bool], int | None]
# A ladder's step: the chunk's symbol, its check, and its repetition with the fewest and the
# most chunks it takes (None, 1, 1 for a nonterminal that stands alone).
_Step = tuple[NonTerminal, _Check, Repetition | None, int, int | float]

# `Grammar.parse` as it was before the first open block, and the blocks open.
_parser: Callable[..., DerivationTree | None] | None = None
_open = 0
# `Grammar.derive_sources` likewise, and per generator and value it made the generator (held so
# that its id stays its own) and the value's sources. Bounded by the nodes of the sources.
_deriver: Callable[..., list[DerivationTree]] | None = None
_SOURCE_NODES = 100_000
_sources: LRUCache[Any, Any] = LRUCache(
    _SOURCE_NODES, getsizeof=lambda kept: 1 + sum(int(tree.size()) for tree in kept[1])
)


@contextlib.contextmanager
def direct() -> Iterator[None]:
    """Build the trees of ladders and leaves without the parser inside the block.

    `Grammar.parse` is the class's, so the blocks count themselves, as `collector.paced`
    does: the first one opened puts the direct way in and the last one closed takes it out.
    """
    global _parser, _deriver, _open
    if _open == 0:
        _parser = Grammar.parse
        Grammar.parse = _parse  # type: ignore[method-assign]
        _deriver = Grammar.derive_sources
        Grammar.derive_sources = _derive_sources  # type: ignore[method-assign]
    _open += 1
    try:
        yield
    finally:
        _open -= 1
        if _open == 0:
            if Grammar.parse is _parse:
                Grammar.parse = _parser  # type: ignore[method-assign,assignment]
            _parser = None
            if Grammar.derive_sources is _derive_sources:
                Grammar.derive_sources = _deriver  # type: ignore[method-assign,assignment]
            _deriver = None
            _sources.clear()


def _source_key(grammar: Grammar, node: DerivationTree) -> tuple[int, Any] | None:
    """What the sources of `node` are kept under, or None if its value has no bytes."""
    try:
        return id(grammar.generators[node.symbol]), node.to_bytes()  # type: ignore[index]
    except Exception:
        return None


def known(grammar: Grammar, tree: DerivationTree) -> None:
    """Note the sources of the generated values in `tree`, an output that holds."""
    if not grammar.generators or _open == 0:
        return
    pending = [tree]
    while pending:
        node = pending.pop()
        if node.sources and node.symbol in grammar.generators:
            key = _source_key(grammar, node)
            if key is not None:
                with contextlib.suppress(ValueError):  # larger than all that is kept
                    _sources[key] = (
                        grammar.generators[node.symbol],  # type: ignore[index]
                        node.sources,
                    )
        pending.extend(node.children)


def _derive_sources(self: Grammar, tree: DerivationTree) -> list[DerivationTree]:
    assert _deriver is not None
    kept = None
    if _sources and tree.symbol in self.generators and self.is_use_generator(tree):
        kept = _sources.get(_source_key(self, tree))
    if kept is None:
        return _deriver(self, tree)
    sources = [source.deepcopy(copy_parent=False) for source in kept[1]]
    for source in sources:
        source._parent = tree
    return sources


def _parse(
    self: Grammar,
    word: Any,
    start: str | NonTerminal = "<start>",
    mode: ParsingMode = ParsingMode.COMPLETE,
    hookin_parent: DerivationTree | None = None,
    include_controlflow: bool = False,
) -> DerivationTree | None:
    if (
        mode is ParsingMode.COMPLETE
        and not include_controlflow
        and type(word) in (bytes, str)
    ):
        tree = built(self, word, start)
        if tree is not None:
            return tree
    assert _parser is not None
    compiled = self._parser
    if not isinstance(compiled._cache, FitnessCache):
        compiled._cache = parsed_cache()
    return _parser(self, word, start, mode, hookin_parent, include_controlflow)


def built(
    grammar: Grammar, word: bytes | str, start: str | NonTerminal
) -> DerivationTree | None:
    """The tree of `word` as `start`, if the rule of `start` is a ladder or a leaf that
    `word` fits; None otherwise."""
    if not word:
        return None
    symbol = NonTerminal(start) if isinstance(start, str) else start
    shapes = grammar.__dict__.setdefault("_direct_shapes", {})
    if symbol not in shapes:
        shapes[symbol] = _shape(grammar, symbol)
    shape = shapes[symbol]
    if shape is None:
        return None
    if isinstance(shape, tuple):
        kind, check, _width = shape
        if type(word) is not kind or not check(word):
            return None
        return DerivationTree(symbol, [DerivationTree(Terminal(word))])
    children = _cut(shape, word)
    return None if children is None else DerivationTree(symbol, children)


def _cut(steps: list[_Step], word: bytes | str) -> list[DerivationTree] | None:
    """The children of a ladder for `word`: each step's chunks from the left, as many as
    fit; None if a chunk fails its check, a step gets too few, or bytes are left over."""
    children: list[DerivationTree] = []
    at, size = 0, len(word)
    for symbol, (kind, check, width), repetition, low, high in steps:
        if type(word) is not kind:
            return None
        assert width is not None
        count = 0
        origin = None
        if repetition is not None:
            # The parser numbers each derivation of a repetition; so do we.
            repetition.iteration += 1
            origin = (repetition.id, repetition.iteration)
        while count < high and at + width <= size:
            chunk = word[at : at + width]
            if not check(chunk):
                break
            children.append(
                DerivationTree(
                    symbol,
                    [DerivationTree(Terminal(chunk))],
                    origin_repetitions=None if origin is None else [(*origin, count)],
                )
            )
            at += width
            count += 1
        if count < low:
            return None
    return children if at == size else None


def _shape(grammar: Grammar, symbol: NonTerminal) -> _Check | list[_Step] | None:
    """A leaf's check, a ladder's steps, or None for the rule of `symbol`."""
    rule = grammar.rules.get(symbol)
    if rule is None:
        return None
    if isinstance(rule, TerminalNode):
        return _check(rule.symbol)
    steps: list[_Step] = []
    for part in rule.nodes if isinstance(rule, Concatenation) else [rule]:
        step = _step(grammar, part)
        if step is None:
            return None
        steps.append(step)
    return steps


def _step(grammar: Grammar, part: Node) -> _Step | None:
    repetition = part if isinstance(part, Repetition) else None
    inner = repetition.node if repetition is not None else part
    if not isinstance(inner, NonTerminalNode) or inner.symbol in grammar.generators:
        return None
    rule = grammar.rules.get(inner.symbol)
    check = _check(rule.symbol) if isinstance(rule, TerminalNode) else None
    if check is None or not check[2]:
        return None  # no terminal of its own, or one without a fixed width
    if repetition is None:
        return inner.symbol, check, None, 1, 1
    if repetition.bounds_constraint is not None:
        return inner.symbol, check, repetition, 0, math.inf
    return inner.symbol, check, repetition, repetition.min, repetition.max


def lookarounds(grammar: Grammar) -> dict[NonTerminal, _Check]:
    """The symbols whose rule is one regular expression with a lookaround or an anchor,
    each with the check of a value against it.

    Fandango draws a regular expression's strings without its lookarounds: a negative one
    is passed over, a positive one is written out, an anchor is dropped
    (`regex_sampler.py`). A string drawn that way can miss the expression it was drawn
    from. PHP's identifier is a label that is not a reserved word, said with a negative
    lookahead; 3 of 400,000 draws are reserved words (`As`, `gOTo`, `Do`), and an output
    that holds one meets every constraint and does not parse. An empty negative lookahead
    (`(?!)`, which a specification puts before an alternative to weigh the others) changes
    nothing that is drawn, and is no lookaround here.
    """
    found: dict[NonTerminal, _Check] = {}
    for symbol, rule in grammar.rules.items():
        if not isinstance(rule, TerminalNode) or not rule.symbol.is_regex:
            continue
        check = _check(rule.symbol)
        if check is None:
            continue
        value = rule.symbol._value
        text = value.to_bytes() if check[0] is bytes else value.to_string()
        try:
            if _looks_around(list(_regex_parser.parse(text))):
                found[symbol] = check
        except Exception:
            continue
    return found


def _looks_around(items: list[Any]) -> bool:
    """Whether a parsed pattern holds an anchor or a lookaround that is not empty."""
    ops: Any = _regex_parser
    for op, argument in items:
        if op == ops.AT or op == ops.ASSERT:
            return True
        if op == ops.ASSERT_NOT:
            if list(argument[1]):
                return True
        elif op == ops.SUBPATTERN:
            if _looks_around(list(argument[3])):
                return True
        elif op == ops.BRANCH:
            if any(_looks_around(list(branch)) for branch in argument[1]):
                return True
        elif op in (ops.MAX_REPEAT, ops.MIN_REPEAT) or op == getattr(
            ops, "POSSESSIVE_REPEAT", None
        ):
            if _looks_around(list(argument[2])):
                return True
        elif op == getattr(ops, "ATOMIC_GROUP", None):
            if _looks_around(list(argument)):
                return True
    return False


def _check(terminal: Terminal) -> _Check | None:
    """The type of value a terminal takes as it is, the test that a value is the whole of
    it, and its width if that is fixed; None for bits and for a terminal whose pattern
    this module cannot read."""
    value = terminal._value
    if value.is_type(TreeValueType.BYTES):
        kind: type = bytes
        text: bytes | str = value.to_bytes()
    elif value.is_type(TreeValueType.STRING):
        kind, text = str, value.to_string()
    else:
        return None
    if not terminal.is_regex:
        return (kind, text.__eq__, len(text)) if text else None
    try:
        low, high = regex_width(text)
        pattern = _compile(text)
    except Exception:
        return None
    return (
        kind,
        lambda chunk: pattern.fullmatch(chunk) is not None,
        (low if low == high and low > 0 else None),
    )
