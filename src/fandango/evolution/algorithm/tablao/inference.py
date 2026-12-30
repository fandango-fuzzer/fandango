"""
Infer classes from a specification without hand-written `or`s.

Classes taken only from the top-level disjunctions a specification author writes miss every
partition that is not written as an `or`, and the author has to know which partition the
technique needs. Inference derives the partition from the specification itself:

  1. Structural classes. A nonterminal that every input holds exactly once and whose rule is a
     choice between alternatives (PNG's `<interlace> ::= b'\x00' | b'\x01'`,
     `<top> ::= <object> | <array>`) is split into one grammar specialization per alternative
     while the number of feasible classes stays within a budget: structural choices first,
     outermost first, then literal-value enumerations, smallest first (`_split_priority`); with `values=True` a choice
     that selects a value rather than a structure (an argument in 1, 2, 4 or 8 bytes, an
     optional space before '>') ranks as an enumeration (`value_choices`). A symbol is split
     only if its alternatives derive disjoint strings: sample values of each alternative must
     not parse under another alternative. Ambiguous value choices such as PNG's
     `<pixel> ::= b'\x00' | <byte>{1,4}` (which both derive `\x00`) are left unsplit, so
     structural classes are disjoint.
     A choice an input can hold other than exactly once (TAR's member kind) is split once no
     such choice is left: one class per alternative that the first occurrence takes, and one
     class for the rest, inputs with none or with a first alternative the budget left without
     a class (`repeated_symbols`). The other occurrences
     are left as the grammar draws them, so the class's inputs keep their mix. The producer
     gives the first occurrence the class's alternative and draws again until a tree is a
     member (`_requirement`). With `homogeneous=True` a class holds the inputs whose every
     occurrence takes one alternative instead (all members of one kind, all characters of a
     string unescaped), built from the grammar specialized to it, and the rest holds the
     inputs that mix them; the choices inside the fixed alternative then become categories.
  2. Constraint modes. The DNF modes of the hard constraints, with parenthesized `or`s and
     membership sets (`f(<x>) in [v1, ..., vk]`) also split (`ConstraintAnalyzer(normalize=True)`).
  3. Feasibility. Each mode is partially evaluated inside each structure (`fold.py`). A mode that
     folds to False cannot hold there and is dropped (PNG's empty palette with the indexed-colour
     mode), so validity rules that already determine a choice add no classes; the class budget
     counts only the pairs that remain. Folding also turns a coupling such as tga.fan's
     `len(<row1_pixels>) == f(<row1_header>, <depth>)` into a constant length the planner fills
     constructively. Only the final classes get a constructive trial; a class none of whose
     trial draws satisfies its mode is dropped, unless it has residual fields: their search
     may fail in every one of a few draws, so such a class is kept, and the sampler retires it
     if it yields no valid input.

Pairwise selection (`pairwise=True`) changes step 1 where the product of the categories exceeds
the budget: a category that does not fit is added so that each pair of its choices with an
earlier category's choices occurs in some class (`_pairwise_selection`); without it, the
category is left unsplit. The choices a structure selects no class for share one rest class
(`restrict`), so the classes still cover every input; a category without room for the rest
classes is left unsplit.

Presence categories (`use_presence=True`): a specification that bounds its nesting unrolls a
recursion into kin choices, one per level (JSON's `<value2>` to `<value4>`). The deepest level
an input holds a container of is a category (`presence_chains`), split with the outermost
choices: each class is the grammar without the deeper levels' containers (`absent`), and its
producer grafts a container of its own level into a skeleton that lacks one (`Presence`).
Parallel slots of one structure (sections alike up to their names) hold levels in the same
way, and the richest level some slot takes is a category (`use_slots=True`, `slot_chains`).
Whether some value takes a marked form that every level of the nesting offers (a line break
inside an array) is a category of two classes, none of them or some, split after the levels
(`use_forms=True`, `form_chains`). An optional part of a split repeated choice's
first occurrence (TAR's ustar prefix, a GNU member's long-name header) is absent or present in
a class, and a small enumeration it holds once (TAR's device type flag) takes one of its values
(`use_optional=True`, `_optional_parts`).

Family categories (`use_families=True`): a specification that numbers sibling copies of one
structure (entries `<entry1>` to `<entry4>`, written out so that a constraint relates the
fields of one entry) holds a choice once per copy, which is neither a single choice nor a
repetition. The copies of a choice are one family (`families`), split as a homogeneous
repeated choice is: one class per alternative that every copy present takes, and one class
whose copies mix alternatives.

Constraint modes need not be mutually exclusive. A class holds its structure's inputs that
satisfy its mode and no earlier mode of the same structure (first match): every earlier mode is
recorded in `excluded`, and the generator never emits an input in an excluded mode as a member
of the later class, so the classes partition the generated inputs. Overlaps seen on the trial
outputs are reported.
"""

from __future__ import annotations

import itertools
import math
import random
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, cast

from fandango.constraints.constraint import Constraint
from fandango.constraints.soft import SoftValue
from fandango.errors import FandangoFailedError
from fandango.evolution.algorithm.tablao.analyzer import ConstraintAnalyzer, Mode
from fandango.evolution.algorithm.tablao.decompose import MAX_ENUMERATION
from fandango.evolution.algorithm.tablao.fold import (
    _min_occurrences,
    _reads,
    fold_mode,
)
from fandango.evolution.algorithm.tablao.lift import copied_node, copied_rules, lift
from fandango.evolution.algorithm.tablao.plan import GenerationPlan
from fandango.evolution.algorithm.tablao.planner import Planner
from fandango.evolution.algorithm.tablao.producer import Producer
from fandango.evolution.algorithm.tablao.reach import graph as _graph
from fandango.evolution.algorithm.tablao.repairs import RepairCheck
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.concatenation import Concatenation
from fandango.language.grammar.nodes.node import Node
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.repetition import Repetition
from fandango.language.grammar.nodes.terminal import TerminalNode
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.tree import DerivationTree
from fandango.language.tree_value import TreeValueType
from fandango.logger import LOGGER

# The least class budget. The budget grows to the class count of the largest category, so
# that each of its choices can have a class of its own (the each-choice criterion of
# category-partition testing): a category of 37 choices and its rest class need 38. A larger
# budget for every specification is not better: the classes beyond the categories a round
# needs refine layout choices (XML's empty-element spelling) or spread a category's values over
# structures pairwise (WAVE's channel counts), and the first round then repeats lumped values.
DEFAULT_MAX_CLASSES = 32
# Constructive draws for a final class's trial (it stops after `_KEEP` valid outputs). During
# splitting, infeasibility is decided by folding alone, which is exact; random trials there were
# slow (residual search before the fields deciding a coupling are fixed) and could drop a
# feasible structure by chance.
_TRIALS = 32
_KEEP = 4
# Draws that all fail to build (an exception) after which a class with no valid trial is
# dropped.
_FAILED_DRAWS = 4
# Trial draws of a plan with residual fields, each of which runs a residual search: BMP's
# run-length classes, whose line widths only a helper function states, otherwise spent minutes
# in 32 searches that all failed.
_RESIDUAL_TRIALS = 8
# Search steps (local search or re-fuzzing) of a trial draw. A probe only shows a class feasible; a class whose
# draws are built but miss stays as unproven and the sampler retires it if it never yields a
# valid input. A full search per probe (2,000 steps over every quantified constraint) made
# inference take over 20 minutes on large binary formats (JPEG, PDF).
_PROBE_SEARCH_STEPS = 32
# A class with residual fields stops its trials after this many draws that were built but
# miss its mode: it then stays as unproven, as it would after all of them.
_UNPROVEN_DRAWS = 2
# Sample values per alternative parsed under the other alternatives (disjointness check).
_PARSE_SAMPLES = 4
# Parsing a long value recompiles every computed-count repetition it meets, which costs seconds
# per value on PNG-sized specs. The check reads short values only and stops after a budget.
_PARSE_MAX_LEN = 256
_PARSE_BUDGET = 20.0
# Readings of a sample under another alternative that are checked (`_ambiguous_inputs`).
_READINGS = 16
# The product of alternatives bounds a split's class count before folding prunes the infeasible
# ones. A split whose bound is within this factor of the budget is tried, and its exact count
# after pruning decides; TGA's pixel depth doubles a 16-class partition to 32 only once its
# grayscale/colour coupling has removed half of the 64 candidates.
_PRUNE_SLACK = 2
# A split beyond that bound is still tried when folding can prune it, that is when an alive
# mode reads the symbol, and when it needs at most this many specializations per class of the
# budget: BMP's bit count (6 values in 12 structures, 72 candidates) has 30 legal combinations
# with its header versions and compressions.
_SPECIALIZATIONS_PER_CLASS = 4
# A choice between literal values only (`<filter> ::= b'\x00' | ... | b'\x04'`) is treated as
# an enumeration only up to `MAX_ENUMERATION` values (`decompose.py`, which applies the same
# limit to a constraint's membership set). Choices between structurally different alternatives
# are always candidates.
# Random tie orders tried by pairwise selection besides the written order.
_PAIRWISE_ORDERS = 16

Choice = tuple[str, int]  # (nonterminal name, alternative index)
# A class of a repeated choice: (nonterminal name, alternative index, alternatives, the
# alternatives with a class of their own); the index equal to the alternatives is the class of
# the rest (`repeated_symbols`).
Requirement = tuple[str, int, int, frozenset[Any]]
# Fuzzed inputs from which a repeated choice's classes get their natural shares, and the least
# share of them that must hold the choice for it to be split: a class needs at least one
# occurrence, which the producer meets by drawing again (`Producer.produce_one`).
_SHARE_SAMPLES = 64
_PRESENT_MIN = 0.5
# The latest sets of those inputs, each with its grammar (`_share_samples`).
_SAMPLE_SETS = 8
_samples: dict[tuple[Any, ...], tuple[Grammar, list[DerivationTree]]] = {}


@dataclass(frozen=True)
class InputClass:
    """One inferred class: a grammar specialization, a constraint mode, and its plan."""

    label: str
    choices: tuple[Choice, ...]
    mode_index: int
    mode: Mode
    grammar: Grammar
    plan: GenerationPlan
    excluded: tuple[Mode, ...] = ()
    # Positions in the class list of the classes whose modes `excluded` holds, in order.
    earlier: tuple[int, ...] = ()
    # The class's repeated choices, the test of membership they need, and the share of the
    # grammar fuzzer's inputs in them (the natural weight of `sampler.natural_weights`).
    requirements: tuple[Requirement, ...] = ()
    requirement: Callable[[DerivationTree], bool] | None = None
    natural_share: float = 1.0
    # The other choices whose share `natural_share` holds: parts of first occurrences and the
    # presence and family categories.
    shared: frozenset[str] = frozenset()
    # Whether a trial draw was valid. A class with residual fields is kept without one (the
    # residual search may just have failed in its few draws), and the sampler retires it if it
    # yields no valid input either.
    proven: bool = True


@dataclass
class InferenceReport:
    """What inference found, for logs and tables of the partition."""

    constraint_modes: int = 0
    split_symbols: list[str] = field(default_factory=list)
    blocked_symbols: list[str] = field(default_factory=list)
    ambiguous_symbols: list[str] = field(default_factory=list)
    candidates_tried: int = 0
    infeasible: list[str] = field(default_factory=list)
    overlaps: dict[str, int] = field(default_factory=dict)
    classes: list[str] = field(default_factory=list)
    trial_draws: int = 0
    seconds: float = 0.0
    # Categories added by pairwise selection (`pairwise=True`), and the pairs of choices that
    # the budget left without a class.
    pairwise_symbols: list[str] = field(default_factory=list)
    # Repeated choices split (`repeated_symbols`).
    repeated_symbols: list[str] = field(default_factory=list)
    # Presence categories split (`presence_chains`), each named by its levels' containers.
    presence_symbols: list[str] = field(default_factory=list)
    # Family categories split (`families`), each named by its members.
    family_symbols: list[str] = field(default_factory=list)
    uncovered_pairs: int = 0
    # Classes with residual fields kept without a valid trial (`InputClass.proven`).
    unproven: list[str] = field(default_factory=list)
    # Modes added by memberships that folding leaves plain (`members=True`).
    member_modes: int = 0
    # The class budget used (`max_classes`, or the default that the largest category raises).
    budget: int = 0
    # Fields whose rule an enumerating constraint restricted before inference (`use_lift`).
    lifted_symbols: list[str] = field(default_factory=list)
    # Choices that rank as values rather than structures (`values=True`, `value_choices`).
    value_symbols: list[str] = field(default_factory=list)
    # Choices whose hand-unrolled repetition was grouped before inference (`count_groups`).
    count_groups: list[str] = field(default_factory=list)


def _read_symbols(modes_alive: Iterable[Any]) -> set[NonTerminal]:
    """Nonterminals the folded alive modes' constraints read (quantified bodies included)."""
    from fandango.evolution.algorithm.tablao.dependencies import _quantified_referenced

    names = {
        name
        for _index, _mode, folded in modes_alive
        for constraint in folded.constraints
        if isinstance(constraint, Constraint)
        for name in _quantified_referenced(constraint)
    }
    return {NonTerminal(name) for name in names}


def _membership(
    folded: Mode, present: set[NonTerminal]
) -> tuple[int, list[Any]] | None:
    """The first constraint of a folded mode that is a membership in a few literal values
    (`f(<x>) in [v1, ..., vk]`, k <= `MAX_ENUMERATION`) over fields every input holds, as its
    position and one constraint per value; None if there is none."""
    import ast

    from fandango.constraints.expression import ExpressionConstraint
    from fandango.evolution.algorithm.tablao.decompose import split_disjuncts
    from fandango.evolution.algorithm.tablao.fold import _reads

    for position, constraint in enumerate(folded.constraints):
        if not isinstance(constraint, ExpressionConstraint):
            continue
        try:
            node = ast.parse(constraint.expression, mode="eval").body
        except SyntaxError:
            continue
        if not (
            isinstance(node, ast.Compare)
            and len(node.ops) == 1
            and isinstance(node.ops[0], ast.In)
        ):
            continue
        read = _reads(constraint)
        if read is None or not read <= present:
            continue
        parts = split_disjuncts(constraint, MAX_ENUMERATION, constants=True)
        if parts and len(parts) >= 2:
            return position, parts
    return None


def _largest_category(grammar: Grammar, start: NonTerminal, use_repeated: bool) -> int:
    """The most classes one category can take: the alternatives of a choice that occurs once,
    or those of a repeated choice and its rest class."""
    sizes = [
        len(cast(Alternative, grammar.rules[s]).alternatives)
        for s in splittable_symbols(grammar, start)
    ]
    if use_repeated:
        sizes += [
            len(cast(Alternative, grammar.rules[s]).alternatives) + 1
            for s in repeated_symbols(grammar, start)
        ]
    return max(sizes, default=0)


def _distinct(
    alive: list[tuple[int, Mode, Mode]], names: frozenset[str]
) -> list[tuple[int, Mode, Mode]]:
    """The (index, mode, folded mode) triples without those that add no input to a structure
    whose inputs hold only fields among `names`.

    An input belongs to the first mode it satisfies. A mode that folds to all the constraints
    of an earlier one, or more, holds only on inputs of that one, so its class is empty. A
    constraint that reads a field the structure lacks holds on all its inputs: AR's padding
    rules give 64 modes, of which an archive without padded members tells none apart.
    """
    found: list[tuple[int, Mode, Mode]] = []
    kept: list[frozenset[str]] = []
    texts: dict[int, str | None] = {}

    def text(constraint: Any) -> str | None:
        if id(constraint) not in texts:
            read = _reads(constraint) if isinstance(constraint, Constraint) else None
            texts[id(constraint)] = (
                constraint.format_as_spec()
                if read is None or {s.name() for s in read} <= names
                else None
            )
        return texts[id(constraint)]

    for index, mode, folded in alive:
        reads = frozenset(t for c in folded.constraints if (t := text(c)) is not None)
        if not any(earlier <= reads for earlier in kept):
            kept.append(reads)
            found.append((index, mode, folded))
    return found


def _satisfies(
    mode: Mode,
    tree: DerivationTree,
    known: dict[tuple[int, int], bool] | None = None,
) -> bool:
    """Whether `tree` satisfies the constraints of `mode`. The modes of a specification share
    most of their constraints: `known` keeps, by identity, what each gave on each tree, and is
    to be dropped before the modes or the trees are."""
    for c in mode.constraints:
        if not isinstance(c, Constraint):
            continue
        holds = known.get((id(c), id(tree))) if known is not None else None
        if holds is None:
            try:
                holds = bool(c.check(tree))
            except Exception:
                holds = False
            if known is not None:
                known[id(c), id(tree)] = holds
        if not holds:
            return False
    return True


def _node_profile(
    grammar: Grammar, node: Node, memo: dict[Any, Any], stack: frozenset[Any]
) -> dict[NonTerminal, float]:
    """Upper bound on how often each nonterminal occurs in one derivation of `node`."""
    if isinstance(node, NonTerminalNode):
        symbol = node.symbol
        profile = {symbol: 1.0}
        for inner, count in _symbol_profile(grammar, symbol, memo, stack).items():
            profile[inner] = profile.get(inner, 0.0) + count
        return profile
    if isinstance(node, Alternative):
        profile = {}
        for alternative in node.alternatives:
            for symbol, count in _node_profile(
                grammar, alternative, memo, stack
            ).items():
                profile[symbol] = max(profile.get(symbol, 0.0), count)
        return profile
    if isinstance(node, Repetition):
        times = math.inf if node._max is None else float(node._max)
        return {
            symbol: count * times
            for symbol, count in _node_profile(grammar, node.node, memo, stack).items()
        }
    profile = {}
    for child in node.children():
        for symbol, count in _node_profile(grammar, child, memo, stack).items():
            profile[symbol] = profile.get(symbol, 0.0) + count
    return profile


def _generator_sources(grammar: Grammar, symbol: NonTerminal) -> list[NonTerminal]:
    """Source nonterminals of `symbol`'s `:=` generator (part of every derivation of it)."""
    generator = grammar.generators.get(symbol)
    if generator is None:
        return []
    return [node.symbol for node in generator.nonterminals.values()]


def _symbol_profile(
    grammar: Grammar, symbol: NonTerminal, memo: dict[Any, Any], stack: frozenset[Any]
) -> dict[NonTerminal, float]:
    if symbol not in grammar.rules:
        return {}
    if symbol in stack:
        return {symbol: math.inf}  # recursion: unbounded occurrences
    if symbol not in memo:
        inner = stack | {symbol}
        profile = _node_profile(grammar, grammar.rules[symbol], memo, inner)
        # Generator sources are derived alongside the symbol (PNG's `<scanline>` under
        # `<idat_data> := zlib.compress(...)`). A source already on the path is the other half
        # of a bidirectional pair (`<scanline> := zlib.decompress(<idat_data>)`), not recursion.
        for source in _generator_sources(grammar, symbol):
            if source in inner:
                continue
            profile[source] = profile.get(source, 0.0) + 1.0
            for nested, count in _symbol_profile(grammar, source, memo, inner).items():
                profile[nested] = profile.get(nested, 0.0) + count
        memo[symbol] = profile
    known: dict[NonTerminal, float] = memo[symbol]
    return known


def _most(grammar: Grammar, start: NonTerminal) -> dict[NonTerminal, float]:
    """`_symbol_profile` of `start`, worked out once per grammar. Not to be changed."""
    kept = _graph(grammar).most
    if start not in kept:
        kept[start] = _symbol_profile(grammar, start, {}, frozenset())
    return kept[start]


def _depths(grammar: Grammar, start: NonTerminal) -> dict[NonTerminal, int]:
    """Breadth-first nonterminal depth from the start symbol (reachable symbols only)."""
    depth = {start: 0}
    frontier = [start]
    while frontier:
        nxt = []
        for symbol in frontier:
            if symbol not in grammar.rules:
                continue
            stack = [grammar.rules[symbol]]
            while stack:
                node = stack.pop()
                if isinstance(node, NonTerminalNode) and node.symbol not in depth:
                    depth[node.symbol] = depth[symbol] + 1
                    nxt.append(node.symbol)
                stack.extend(node.children())
            for source in _generator_sources(grammar, symbol):
                if source not in depth:
                    depth[source] = depth[symbol] + 1
                    nxt.append(source)
        frontier = nxt
    return depth


def _literal_text(node: Node) -> bytes | str | None:
    """The single string a literal node derives (None if it is not literal, or if it is a
    bit, which is no string of its own)."""
    if isinstance(node, TerminalNode):
        if node.symbol.is_regex:
            return None
        value = node.symbol._value
        if value.is_type(TreeValueType.TRAILING_BITS_ONLY):
            return None
        return (
            value.to_bytes()
            if value.is_type(TreeValueType.BYTES)
            else value.to_string()
        )
    noted = getattr(node, "literal", None)
    if noted is not None:
        return _literal_text(noted)
    if not _is_literal(node):
        return None
    parts: list[Any] = [_literal_text(child) for child in node.children()]
    if any(part is None for part in parts) or len({type(part) for part in parts}) != 1:
        return None
    text: bytes | str = parts[0][:0].join(parts)
    return text


def _is_literal(node: Node) -> bool:
    """Whether a grammar node derives a single fixed string (terminals only, no choice), or
    is a helper noted to derive one (`lift.with_helpers`)."""
    if isinstance(node, TerminalNode):
        return True
    if isinstance(node, NonTerminalNode):
        return getattr(node, "literal", None) is not None
    if isinstance(node, (Alternative, Repetition)):
        return False
    children = node.children()
    return bool(children) and all(_is_literal(child) for child in children)


def _unbounded(grammar: Grammar) -> set[NonTerminal]:
    """The symbols on or below a recursive cycle (a symbol reachable from its own
    alternatives): an input can hold any number of them. `_symbol_profile` cuts a cycle where
    it re-enters, which leaves the symbols below the cycle's entry counted once."""
    graph = _graph(grammar)
    if graph.unbounded is None:
        recursive = [
            symbol
            for symbol in grammar.rules
            if any(
                symbol in graph.reach(child)
                for child in graph.direct[symbol]
                if child in grammar.rules
            )
        ]
        graph.unbounded = frozenset().union(
            *(graph.reach(symbol) for symbol in recursive)
        )
    return set(graph.unbounded)


def _occurrences(grammar: Grammar, start: NonTerminal) -> dict[NonTerminal, float]:
    """The most occurrences of each symbol an input can hold (infinite below recursion)."""
    graph = _graph(grammar)
    occurrences = graph.occurrences.get(start)
    if occurrences is None:
        occurrences = {start: 1.0, **_most(grammar, start)}
        for symbol in _unbounded(grammar):
            occurrences[symbol] = math.inf
        graph.occurrences[start] = occurrences
    return dict(occurrences)


def splittable_symbols(grammar: Grammar, start: NonTerminal) -> list[NonTerminal]:
    """Nonterminals that occur exactly once in every input and choose between alternatives,
    shallowest first (ties in grammar rule order). Literal-value choices count only as small
    enumerations (`MAX_ENUMERATION`). A choice that can be absent is not split: an input without
    it would belong to every specialization."""
    from fandango.evolution.algorithm.tablao.fold import _min_occurrences

    depth = _depths(grammar, start)
    occurrences = _occurrences(grammar, start)
    least = {start: 1.0, **_min_occurrences(grammar, start)}
    order = {symbol: index for index, symbol in enumerate(grammar.rules)}
    candidates = [
        symbol
        for symbol, node in grammar.rules.items()
        if symbol in depth
        and isinstance(node, Alternative)
        and len(node.alternatives) >= 2
        and (
            len(node.alternatives) <= MAX_ENUMERATION
            or not all(_is_literal(alternative) for alternative in node.alternatives)
        )
        and occurrences.get(symbol, 0.0) <= 1.0
        and least.get(symbol, 0.0) >= 1.0
        and symbol not in grammar.generators
    ]
    return sorted(candidates, key=lambda s: (depth[s], order[s]))


def value_turns(
    grammar: Grammar, start: NonTerminal, plan: GenerationPlan
) -> list[NonTerminal]:
    """The small literal enumerations that a class's every input holds once and that inference
    left unsplit there (the budget held no more categories: WAVE's channel count and sample
    rate), outermost first, without those the class's plan computes from other fields. The
    sampler gives them their values in turn within the class, as it gives the classes theirs:
    each value of each such enumeration within as many of the class's inputs as it has values
    (the each-choice criterion of category-partition testing), where chance needs the coupon
    collector's number."""
    from fandango.evolution.algorithm.tablao.classifier import FieldKind

    computed = (FieldKind.DERIVED, FieldKind.REFERENCE, FieldKind.ELEMENT_DERIVE)
    found = []
    for symbol in splittable_symbols(grammar, start):
        alternatives = cast(Alternative, grammar.rules[symbol]).alternatives
        field_class = plan.field_classes.get(symbol.name())
        if (
            len(alternatives) <= MAX_ENUMERATION
            and all(_literal_text(a) is not None for a in alternatives)
            and not (field_class is not None and field_class.kind in computed)
        ):
            found.append(symbol)
    return found


def _least_length(
    grammar: Grammar, node: Node, memo: dict[Any, Any], stack: frozenset[Any]
) -> float:
    """The fewest bytes (characters) a derivation of `node` holds; a regular expression counts
    as one."""
    if isinstance(node, NonTerminalNode):
        symbol = node.symbol
        if symbol not in grammar.rules:
            return 1.0
        if symbol in stack:
            return math.inf
        if symbol not in memo:
            memo[symbol] = _least_length(
                grammar, grammar.rules[symbol], memo, stack | {symbol}
            )
        least: float = memo[symbol]
        return least
    if isinstance(node, TerminalNode):
        text = _literal_text(node)
        return float(len(text)) if text is not None else 1.0
    if isinstance(node, Alternative):
        return min(_least_length(grammar, a, memo, stack) for a in node.alternatives)
    if isinstance(node, Repetition):
        return (
            node.min * _least_length(grammar, node.node, memo, stack)
            if node.min
            else 0.0
        )
    return sum(_least_length(grammar, child, memo, stack) for child in node.children())


def ending(grammar: Grammar) -> set[NonTerminal]:
    """The nonterminals that have a derivation that ends: the least set in which a symbol
    lies once its rule can be derived from terminals and symbols of the set. A symbol
    outside it (one fixed to an alternative that leads back to it) has only derivations
    without end."""
    found: set[NonTerminal] = set()

    def ends(node: Node) -> bool:
        if isinstance(node, NonTerminalNode):
            return node.symbol in found or node.symbol not in grammar.rules
        if isinstance(node, TerminalNode):
            return True
        if isinstance(node, Alternative):
            return any(ends(a) for a in node.alternatives)
        if isinstance(node, Repetition):
            return not node.min or ends(node.node)
        return all(ends(child) for child in node.children())

    changed = True
    while changed:
        changed = False
        for symbol, rule in grammar.rules.items():
            if symbol not in found and ends(rule):
                found.add(symbol)
                changed = True
    return found


def _base(grammar: Grammar, alternatives: list[Node]) -> int | None:
    """The least of a choice's alternatives: the one with the shortest derivation, and among
    literals of one length the smallest value; None if no single one is least. It is the
    boundary value of the choice (an empty part against a present one), whatever order the alternatives are written in."""
    memo: dict[Any, Any] = {}
    sizes = [_least_length(grammar, a, memo, frozenset()) for a in alternatives]
    least = min(sizes)
    candidates = [i for i, size in enumerate(sizes) if size == least]
    if len(candidates) == 1:
        return candidates[0]
    texts = [_literal_text(alternatives[i]) for i in candidates]
    if None in texts:
        return None
    if len({type(text) for text in texts}) > 1:
        # A choice between literals of text and of bytes (`"\x00" | b"\xff"`).
        texts = [t.encode("utf-8") if isinstance(t, str) else t for t in texts]
    values = sorted(cast(Any, zip(texts, candidates, strict=False)))
    return values[0][1] if values[0][0] != values[1][0] else None


def base_turns(
    grammar: Grammar,
    start: NonTerminal,
    plan: GenerationPlan,
    blocked: list[str],
    family_members: dict[NonTerminal, list[NonTerminal]],
    skip: set[NonTerminal] | frozenset[NonTerminal] = frozenset(),
) -> list[tuple[Any, ...]]:
    """The categories inference found but the budget blocked that remain choices in a class, as
    turns within it (`Producer.base_turns`), so that a category the classes cannot hold still
    gets each of its values in as many of the class's turns as it has values, instead of the
    coupon collector's number. A choice every input holds once takes each alternative in turn
    after the class's own draw ("once"); a choice held several times, or a family of copies,
    takes its least alternative (`_base`) at every occurrence in one turn ("base"), the case
    where every name ends in the root label or every part is empty. Choices the plan computes
    from other fields, and those already taking value turns (`skip`), are left out."""
    from fandango.evolution.algorithm.tablao.classifier import FieldKind
    from fandango.evolution.algorithm.tablao.fold import _min_occurrences

    computed = (FieldKind.DERIVED, FieldKind.REFERENCE, FieldKind.ELEMENT_DERIVE)
    occurrences = _occurrences(grammar, start)
    least = {start: 1.0, **_min_occurrences(grammar, start)}
    depth = _depths(grammar, start)
    turns: list[Any] = []
    for name in blocked:
        symbol = NonTerminal(name)
        members = [
            m
            for m in family_members.get(symbol, [symbol])
            if m in grammar.rules
            and m in depth
            and m not in skip
            and isinstance(grammar.rules[m], Alternative)
            and len(cast(Alternative, grammar.rules[m]).alternatives) >= 2
        ]
        if not members:
            continue
        if any(
            plan.field_classes.get(m.name()) is not None
            and plan.field_classes[m.name()].kind in computed
            for m in members
        ):
            continue
        alternatives = cast(Alternative, grammar.rules[members[0]]).alternatives
        if (
            len(members) == 1
            and occurrences.get(members[0], 0.0) <= 1.0
            and least.get(members[0], 0.0) >= 1.0
        ):
            if len(alternatives) <= MAX_ENUMERATION:
                turns.append(("once", tuple(members), None, len(alternatives) + 1))
            continue
        base = _base(grammar, alternatives)
        if base is not None:
            turns.append(("base", tuple(members), base, 2))
    return turns


def repeated_symbols(grammar: Grammar, start: NonTerminal) -> list[NonTerminal]:
    """Choices an input can hold other than exactly once (in a repetition or an optional part)
    between structures: some alternative holds a nonterminal, so value choices (a record's TTL
    digits, a header's octal mode) are not split. Ordered as `splittable_symbols`."""
    return _repeated_choices(grammar, start, _holds_nonterminal)


def _repeated_choices(
    grammar: Grammar, start: NonTerminal, admit: Callable[[Node], bool]
) -> list[NonTerminal]:
    """The choices an input can hold other than exactly once of which `admit` holds for some
    alternative, ordered as `splittable_symbols`."""
    from fandango.evolution.algorithm.tablao.fold import _min_occurrences

    depth = _depths(grammar, start)
    occurrences = _occurrences(grammar, start)
    least = {start: 1.0, **_min_occurrences(grammar, start)}
    order = {symbol: index for index, symbol in enumerate(grammar.rules)}
    candidates = [
        symbol
        for symbol, node in grammar.rules.items()
        if symbol in depth
        and isinstance(node, Alternative)
        and len(node.alternatives) >= 2
        and (
            len(node.alternatives) <= MAX_ENUMERATION
            or not all(_is_literal(alternative) for alternative in node.alternatives)
        )
        and occurrences.get(symbol, 0.0) > 0.0
        and not (occurrences.get(symbol, 0.0) <= 1.0 and least.get(symbol, 0.0) >= 1.0)
        and symbol not in grammar.generators
        and any(admit(alternative) for alternative in node.alternatives)
    ]
    return sorted(candidates, key=lambda s: (depth[s], order[s]))


def _enumerations_below(
    grammar: Grammar, choices: list[NonTerminal], fixed: list[NonTerminal]
) -> list[NonTerminal]:
    """The repeated literal enumerations among `choices` (`_repeated_choices`; at most
    `MAX_ENUMERATION` values) that `grammar` derives from the homogeneous choices `fixed`:
    every occurrence of such a choice takes one alternative there, so a value choice inside it
    (a literal type code under one record form) is a subcategory of that alternative
    (category-partition testing's choices of a category's value), not data."""
    below = set().union(
        *(
            _reachable_from(grammar, symbol) - {symbol}
            for symbol in fixed
            if symbol in grammar.rules
        )
    )
    return [
        symbol
        for symbol in choices
        if symbol in below
        and all(
            _is_literal(a)
            for a in cast(Alternative, grammar.rules[symbol]).alternatives
        )
    ]


def _tokens(grammar: Grammar) -> set[NonTerminal]:
    """The lexical symbols: every derivation is a flat token, a sequence in which only
    character-level symbols repeat (a string, a key's spelling; TAR's octal mode field;
    JSON's string character and escape). A character-level symbol
    derives a bounded string with no repetition over nonterminals and only character-level
    symbols below. A choice between tokens is a choice of spelling or value, not of
    structure."""
    return _lexical(grammar)[0]


def _lexical(grammar: Grammar) -> tuple[set[NonTerminal], Callable[[Node], bool]]:
    """The lexical symbols (`_tokens`), and the test of whether a repetition's body consists of
    character-level symbols and terminals only."""

    def flat(repeatable: Callable[[Node], bool]) -> set[NonTerminal]:
        memo: dict[NonTerminal, bool] = {}

        def lexical(symbol: NonTerminal, stack: frozenset[Any]) -> bool:
            if symbol not in grammar.rules or symbol in grammar.generators:
                return symbol not in grammar.generators
            if symbol in stack:
                return False
            if symbol not in memo:
                ok, nodes = True, [grammar.rules[symbol]]
                while nodes and ok:
                    node = nodes.pop()
                    if isinstance(node, Repetition) and not repeatable(node.node):
                        ok = False
                    elif isinstance(node, NonTerminalNode):
                        ok = lexical(node.symbol, stack | {symbol})
                    else:
                        nodes.extend(node.children())
                memo[symbol] = ok
            return memo[symbol]

        return {symbol for symbol in grammar.rules if lexical(symbol, frozenset())}

    characters = flat(lambda body: not _holds_nonterminal(body))

    def of_characters(node: Node) -> bool:
        if isinstance(node, NonTerminalNode):
            return node.symbol in characters
        return all(of_characters(child) for child in node.children())

    return flat(of_characters), of_characters


def _site(
    grammar: Grammar,
    start: NonTerminal,
    symbol: NonTerminal,
    repetitions: list[NonTerminal] | None = None,
) -> NonTerminal | None:
    """The repetition whose elements a homogeneous choice is judged over: the shallowest
    symbol that occurs exactly once and whose rule repeats an element holding `symbol`
    exactly once (a list of records, `<records> ::= <record>{0,3}`, and not another list
    whose records share their type), first in rule order; None if there is none, then all
    occurrences count. The category is that list's:
    empty, all elements of one alternative, or mixed. `repetitions` are the candidate sites
    in that order (`_repetition_sites`)."""
    from fandango.evolution.algorithm.tablao.fold import _min_occurrences

    if repetitions is None:
        repetitions = _repetition_sites(grammar, start)

    def once(element: NonTerminal) -> bool:
        if element == symbol:
            return True
        most = _most(grammar, element).get(symbol, 0.0)
        return (
            most == 1.0 and _min_occurrences(grammar, element).get(symbol, 0.0) >= 1.0
        )

    return next(
        (
            s
            for s in repetitions
            if isinstance(
                body := cast(Repetition, grammar.rules[s]).node, NonTerminalNode
            )
            and once(body.symbol)
        ),
        None,
    )


def _repetition_sites(grammar: Grammar, start: NonTerminal) -> list[NonTerminal]:
    """The symbols that occur exactly once and whose rule is a bounded repetition of more than
    one element (a list, not an optional part), shallowest first (ties in rule order): the
    candidate sites of `_site`."""
    from fandango.evolution.algorithm.tablao.fold import _min_occurrences

    depth = _depths(grammar, start)
    occurrences = _occurrences(grammar, start)
    least = {start: 1.0, **_min_occurrences(grammar, start)}
    order = {s: index for index, s in enumerate(grammar.rules)}
    sites = [
        s
        for s, node in grammar.rules.items()
        if s in depth
        and isinstance(node, Repetition)
        and node._max is not None
        and node._max >= 2
        and occurrences.get(s, 0.0) <= 1.0
        and least.get(s, 0.0) >= 1.0
    ]
    return sorted(sites, key=lambda s: (depth[s], order[s]))


def _derives_itself(grammar: Grammar, symbol: NonTerminal) -> bool:
    """Whether some alternative of `symbol` derives `symbol` again (a recursive choice)."""
    inner, nodes = set(), [grammar.rules[symbol]]
    while nodes:
        node = nodes.pop()
        if isinstance(node, NonTerminalNode):
            inner.add(node.symbol)
            continue
        nodes.extend(node.children())
    return any(symbol in _reachable_from(grammar, s) for s in inner)


def _holds_nonterminal(node: Node) -> bool:
    if isinstance(node, NonTerminalNode):
        return True
    return any(_holds_nonterminal(child) for child in node.children())


def _derived_fields(
    grammar: Grammar, modes_alive: Iterable[Any]
) -> dict[NonTerminal, frozenset[str]]:
    """The fields that every mode's plan derives (or copies) from choices of the grammar, with
    those choices. Once its choices are split, such a field is no category of its own: its
    value follows from theirs, and splitting it adds only combinations that cannot be built
    (a header flag, set by whether an optional part is present). Until
    then it may be the only field that tells their values apart."""
    from fandango.evolution.algorithm.tablao.classifier import FieldKind

    determined = (FieldKind.DERIVED, FieldKind.REFERENCE, FieldKind.ELEMENT_DERIVE)
    choices = {
        symbol.name()
        for symbol, node in grammar.rules.items()
        if isinstance(node, Alternative) and len(node.alternatives) >= 2
    }
    try:
        plans = Planner(grammar).create_plans(
            [folded for _i, _m, folded in modes_alive]
        )
    except Exception:
        return {}
    found: list[dict[NonTerminal, frozenset[str]]] = [
        {
            NonTerminal(name): frozenset(field_class.sources)
            for name, field_class in plan.field_classes.items()
            if field_class.kind in determined
            and field_class.sources
            and set(field_class.sources) <= choices
        }
        for plan in plans
    ]
    if not found:
        return {}
    derived = {
        symbol: sources
        for symbol, sources in found[0].items()
        if all(other.get(symbol) == sources for other in found[1:])
    }
    # Fields derived from each other (WAVE's bit depth and valid bits) determine neither.
    return {
        symbol: sources
        for symbol, sources in derived.items()
        if not any(
            symbol.name() in derived.get(NonTerminal(source), ()) for source in sources
        )
    }


def _nested(
    grammar: Grammar, depth: dict[Any, Any], split: list[NonTerminal]
) -> set[NonTerminal]:
    """The nonterminals inside the alternatives of the split repeated choices that `grammar`
    derives: a repeated choice there is one of their parts, not a category of the input (a TAR
    member's numeric fields, a PAX member's USTAR member). A choice that `grammar` fixes (a
    homogeneous class) is no longer a choice there: every occurrence takes its alternative, so
    the choices inside it are categories of the input."""
    return set().union(
        *(
            _reachable_from(grammar, s) - {s}
            for s in split
            if s in depth and isinstance(grammar.rules.get(s), Alternative)
        )
    )


def _reachable_from(grammar: Grammar, symbol: NonTerminal) -> set[NonTerminal]:
    """The nonterminals `symbol` derives, itself included."""
    return set(_graph(grammar).reach(symbol))


def _alternative_index(alternatives: list[Node], node: DerivationTree) -> int | None:
    """The alternative of a choice that `node` derives, from its children: the one whose
    nonterminals and literals they match in order, if exactly one does. An optional or repeated
    nonterminal or literal (GNU TAR's `<long_name>? <gnu_file>`) matches as many children as
    its bounds allow, none included, so an alternative is not taken for another one that opens
    with an absent part; a regex, a character set or a repetition of a group ends what is
    compared."""
    children = [child.symbol for child in node.children]
    matches = [
        index
        for index, alternative in enumerate(alternatives)
        if _matches(_items(alternative), children, 0)
    ]
    return matches[0] if len(matches) == 1 else None


def _items(node: Node) -> list[Node]:
    """The parts of an alternative in order, with inline groups (`(<a> <b>)`) flattened, as
    the children of a derivation tree are."""
    if isinstance(node, Concatenation):
        return [item for child in node.children() for item in _items(child)]
    return [node]


def _matches(items: list[Node], children: list[Any], position: int) -> bool:
    """Whether `children[position:]` can derive from `items` (see `_alternative_index`)."""
    if not items:
        return position == len(children)
    item, rest = items[0], items[1:]
    symbol = children[position] if position < len(children) else None
    if isinstance(item, NonTerminalNode) or (
        isinstance(item, TerminalNode) and _is_literal(item)
    ):
        # A literal that stands for a helper matches the helper too (`lift.with_helpers`).
        helper = getattr(item, "helper", None)
        if symbol == item.symbol or (helper is not None and symbol == helper.symbol):
            return _matches(rest, children, position + 1)
        # An empty literal may leave no child.
        return _literal_text(item) in (b"", "") and _matches(rest, children, position)
    if isinstance(item, Alternative):
        return any(
            _matches(_items(option) + rest, children, position)
            for option in item.alternatives
        )
    if isinstance(item, Repetition) and (
        isinstance(item.node, NonTerminalNode)
        or (isinstance(item.node, TerminalNode) and _is_literal(item.node))
    ):
        # As many copies as follow, then fewer, down to the repetition's minimum.
        run = 0
        while (
            position + run < len(children)
            and run < item.max
            and children[position + run] == item.node.symbol
        ):
            run += 1
        return any(
            _matches(rest, children, position + count)
            for count in range(run, item.min - 1, -1)
        )
    if isinstance(item, TerminalNode) and isinstance(symbol, NonTerminal):
        return False
    return True


def _repeated_kind(
    tree: DerivationTree,
    symbol: NonTerminal,
    alternatives: list[Node],
    homogeneous: bool = False,
    site: NonTerminal | None = None,
) -> int:
    """The class of a repeated choice `tree` is in: the alternative its first occurrence (in
    document order) takes, or `len(alternatives)` for no occurrence or an unknown one. A
    homogeneous choice's class is the alternative that every occurrence takes, and the rest
    holds the inputs without an occurrence and those whose occurrences mix alternatives; with
    a `site` (`_site`), the occurrences inside it."""
    if site is not None:
        sites = tree.find_all_nodes(site, exclude_read_only=False)
        tree = sites[0] if sites else DerivationTree(site)
    nodes = tree.find_all_nodes(symbol, exclude_read_only=False)
    if homogeneous:
        kinds = {_alternative_index(alternatives, node) for node in nodes}
        index = kinds.pop() if len(kinds) == 1 else None
    else:
        index = _alternative_index(alternatives, nodes[0]) if nodes else None
    return len(alternatives) if index is None else index


def _recognized(
    grammar: Grammar, symbol: NonTerminal, alternatives: list[Node], index: int
) -> bool:
    """Whether the membership test tells a value of `symbol` drawn from `grammar` (which fixes
    alternative `index`) by its alternative (`_alternative_index`): a homogeneous class whose
    members the test cannot recognize would fail every trial."""
    state = random.getstate()
    try:
        return _alternative_index(alternatives, grammar.fuzz(symbol)) == index
    except Exception:
        return True  # the trials decide
    finally:
        random.setstate(state)


def _share_samples(
    grammar: Grammar, start: NonTerminal, minimum: float | None
) -> list[DerivationTree]:
    """The `_SHARE_SAMPLES` inputs a share is counted on: fuzzed from `start` with the
    producer's budget for a smallest tree of `minimum` nodes (None: the plain budget).

    The estimates restore the random state they start from, so one estimate after another
    of the same grammar draws the same inputs again: PHP's 42 estimates draw 6 different
    sets, and its inputs are dear (8.5 s of 15 s of start-up). A set is kept with the grammar
    and the state it was drawn from, and counted again as it is.
    """
    from fandango.evolution.algorithm.tablao.producer import fuzz_budget

    key = (id(grammar), start, minimum, random.getstate())
    kept = _samples.get(key)
    if kept is not None and kept[0] is grammar:
        return kept[1]
    trees: list[DerivationTree] = []
    for _ in range(_SHARE_SAMPLES):
        try:
            budget = fuzz_budget() if minimum is None else fuzz_budget(minimum)
            trees.append(grammar.fuzz(start, max_nodes=budget))
        except Exception:
            continue
    while len(_samples) >= _SAMPLE_SETS:
        del _samples[next(iter(_samples))]
    _samples[key] = (grammar, trees)
    return trees


def _repeated_shares(
    grammar: Grammar,
    start: NonTerminal,
    symbol: NonTerminal,
    homogeneous: bool = False,
    site: NonTerminal | None = None,
) -> tuple[list[float], float]:
    """The share of the grammar fuzzer's inputs in each class of a repeated choice (one per
    alternative, then the rest), from `_SHARE_SAMPLES` fuzzed inputs, smoothed by half an input
    each, and the share that holds the choice at all. The global random state is restored, so
    inference draws the same values with or without it."""
    from fandango.evolution.algorithm.tablao.producer import minimal_size

    alternatives = cast(Alternative, grammar.rules[symbol]).alternatives
    counts = [0.5] * (len(alternatives) + 1)
    present = drawn = 0
    # The producer's budget, so that the shares are those of the skeletons it fuzzes.
    minimum = minimal_size(grammar.rules.get(start))
    state = random.getstate()
    try:
        for tree in _share_samples(grammar, start, minimum):
            drawn += 1
            present += bool(tree.find_all_nodes(symbol, exclude_read_only=False))
            counts[_repeated_kind(tree, symbol, alternatives, homogeneous, site)] += 1
    finally:
        random.setstate(state)
    total = sum(counts)
    return [count / total for count in counts], present / drawn if drawn else 0.0


def _optional_parts(
    grammar: Grammar, alternative: Node
) -> list[tuple[NonTerminal, object]]:
    """The parts of a repeated choice's alternative that make a category of its first
    occurrence, each with its kind (`_part_value`): a `{0,1}` rule that occurs once in each of
    the alternative's derivations (TAR's ustar prefix, `<prefix_text> ::= <path>?`), "whole",
    and an inline `X?` of the alternative (a GNU member's long-name header,
    `<long_name>? <gnu_file>`), "inline", are absent or present; a small enumeration of literals
    that occurs once (a TAR device's type flag, `<device_type> ::= b'3' | b'4'`), given by its
    alternatives, takes one of its values. The first occurrence is one per input, so each is a
    category of the input."""
    most = _node_profile(grammar, alternative, {}, frozenset())
    least = _node_least(grammar, alternative, {}, frozenset())
    inline = {
        item.node.symbol
        for item in (
            alternative.children()
            if isinstance(alternative, Concatenation)
            else [alternative]
        )
        if isinstance(item, Repetition)
        and item.min == 0
        and item.max == 1
        and isinstance(item.node, NonTerminalNode)
    }
    parts: list[Any] = []
    for symbol, count in most.items():
        rule = grammar.rules.get(symbol)
        if count != 1.0 or symbol in grammar.generators or rule is None:
            continue
        if (
            least.get(symbol, 0.0) >= 1.0
            and isinstance(rule, Repetition)
            and (rule.min == 0 and rule.max == 1 and _holds_nonterminal(rule))
        ):
            parts.append((symbol, "whole"))
        elif least.get(symbol, 0.0) == 0.0 and symbol in inline:
            parts.append((symbol, "inline"))
        elif (
            least.get(symbol, 0.0) >= 1.0
            and isinstance(rule, Alternative)
            and (
                2 <= len(rule.alternatives) <= MAX_ENUMERATION
                and all(_literal_text(a) is not None for a in rule.alternatives)
            )
        ):
            parts.append((symbol, tuple(rule.alternatives)))
    return parts


def _part_values(kind: object) -> int:
    """The number of values a part of the kind takes (`_optional_parts`)."""
    return len(kind) if isinstance(kind, tuple) else 2


def _node_least(
    grammar: Grammar, node: Node, memo: dict[Any, Any], stack: frozenset[Any]
) -> dict[NonTerminal, float]:
    """Lower bound on how often each nonterminal occurs in one derivation of `node`."""
    if isinstance(node, NonTerminalNode):
        profile = {node.symbol: 1.0}
        if node.symbol in grammar.rules and node.symbol not in stack:
            if node.symbol not in memo:
                memo[node.symbol] = _node_least(
                    grammar, grammar.rules[node.symbol], memo, stack | {node.symbol}
                )
            for inner, count in memo[node.symbol].items():
                profile[inner] = profile.get(inner, 0.0) + count
        return profile
    if isinstance(node, Alternative):
        options = [_node_least(grammar, a, memo, stack) for a in node.alternatives]
        common = (
            set.intersection(*(set(option) for option in options)) if options else set()
        )
        return {symbol: min(option[symbol] for option in options) for symbol in common}
    if isinstance(node, Repetition):
        return {
            symbol: count * node.min
            for symbol, count in _node_least(grammar, node.node, memo, stack).items()
            if node.min > 0
        }
    profile = {}
    for child in node.children():
        for symbol, count in _node_least(grammar, child, memo, stack).items():
            profile[symbol] = profile.get(symbol, 0.0) + count
    return profile


def _part_value(occurrence: DerivationTree, part: NonTerminal, kind: object) -> int:
    """The value a part (`_optional_parts`) takes in an occurrence: 1 if an optional part is
    present, else 0; the alternative an enumeration takes, or -1."""
    nodes = occurrence.find_all_nodes(part, exclude_read_only=False)
    if kind == "whole":
        return int(any(node.children for node in nodes))
    if kind == "inline":
        return int(bool(nodes))
    index = _alternative_index(list(cast(Any, kind)), nodes[0]) if nodes else None
    return -1 if index is None else index


def _part_shares(
    grammar: Grammar, symbol: NonTerminal, index: int, part: NonTerminal, kind: object
) -> list[float]:
    """The share of the alternative's fuzzed occurrences in which the part takes each value,
    smoothed by half an occurrence each."""
    from fandango.evolution.algorithm.tablao.producer import fuzz_budget

    counts = [0.5] * _part_values(kind)
    state = random.getstate()
    try:
        for _ in range(_SHARE_SAMPLES // 2):
            occurrence = DerivationTree(symbol)
            try:
                cast(Alternative, grammar.rules[symbol]).alternatives[index].fuzz(
                    occurrence, grammar, fuzz_budget()
                )
            except Exception:
                continue
            value = _part_value(occurrence, part, kind)
            if value >= 0:
                counts[value] += 1
    finally:
        random.setstate(state)
    return [count / sum(counts) for count in counts]


def _requirement(
    rules: dict[str, list[Node]],
    requirements: tuple[Requirement, ...],
    homogeneous: dict[str, NonTerminal | None] | None = None,
    presences: tuple[Presence, ...] = (),
    parts: tuple[Any, ...] = (),
    mixtures: tuple[Any, ...] = (),
) -> Callable[[DerivationTree], bool]:
    """Membership in a class of repeated choices: the alternative the first occurrence takes;
    for the rest, no occurrence or a first occurrence whose alternative the budget left
    without a class. The other occurrences are not constrained, so a class's inputs keep the
    mix of the grammar's own. The test carries, as `first`, each symbol and the alternative the
    producer gives its first occurrence (`Producer._produce`), and, as `presences`, the
    presence categories the class is in (`Presence`), whose levels the producer grafts. A choice
    in `homogeneous` takes its class's alternative at every occurrence, which the class's
    grammar already fixes, so its test asks for one occurrence at least, inside its site if it
    has one (`_repeated_kind`). A part of a first occurrence, (choice, part, kind, value), takes
    its value in it (`_optional_parts`); `within` holds the tests of each first occurrence.
    `rules` holds each choice's alternatives. A family's mixed class, given as its members and
    their alternatives (`mixtures`), holds the inputs whose members take more than one
    alternative (`_family_kind`); the producer redraws a member of a skeleton that does not
    mix them (`Producer._mix`)."""
    homogeneous = homogeneous or {}

    def member(tree: DerivationTree) -> bool:
        if not all(presence.holds(tree) for presence in presences):
            return False
        for name, index, alternatives, kept in requirements:
            kind = _repeated_kind(
                tree,
                NonTerminal(name),
                rules[name],
                name in homogeneous,
                homogeneous.get(name),
            )
            if index < alternatives:
                if kind != index:
                    return False
            elif kind in kept:
                return False
        for name, part, kind, value in parts:
            nodes = tree.find_all_nodes(NonTerminal(name), exclude_read_only=False)
            if not nodes or _part_value(nodes[0], part, kind) != value:
                return False
        return all(_family_kind(tree, mixture) == -1 for mixture in mixtures)

    marked: Any = member
    marked.first = [
        (NonTerminal(name), index)
        for name, index, alternatives, _kept in requirements
        if index < alternatives and name not in homogeneous
    ]
    marked.presences = presences
    marked.mixtures = mixtures
    marked.within = {}
    for name, part, kind, value in parts:
        marked.within.setdefault(NonTerminal(name), []).append(
            lambda occurrence, part=part, kind=kind, value=value: (
                _part_value(occurrence, part, kind) == value
            )
        )
    return member


# The split rank of an enumeration the constraints test in their cases (`_split_priority`):
# after the structural choices of its depth, which have fewer alternatives than this.
_TESTED = 1 << 20


def _split_priority(
    grammar: Grammar,
    symbol: NonTerminal,
    depth: int,
    order: dict[NonTerminal, int],
    tested: dict[NonTerminal, int] | None = None,
    values: frozenset[NonTerminal] | set[NonTerminal] = frozenset(),
) -> tuple[int, int, int, int]:
    """Split order: structural choices first, outermost first (a parent's choice decides which
    nested choices exist); then literal-value enumerations, smallest first, so that as many
    categorical dimensions as possible fit the class budget (category-partition testing).
    WAVE's two-way channel count and four-way sample width come before its six sample rates.

    An enumeration that the constraints test in their cases (`tested`, `_case_tests`: TGA's
    image type in `(1, 9)`, `(2, 10)` and `(9, 10, 11)`) selects the constraints that hold,
    as a structural choice does, so it ranks with the structural choices of its depth, after
    them, the most tested first. A specification that groups its values under helper choices
    and one that lists them flat then split the same field first.

    A choice that selects a value rather than a structure (`values`, `value_choices`: CBOR's
    argument in 1, 2, 4 or 8 bytes, XML's optional space before '>') ranks as a literal
    enumeration does."""
    alternatives = cast(Alternative, grammar.rules[symbol]).alternatives
    rank = order.get(symbol, len(order))
    if symbol in values or all(
        _is_literal(alternative) for alternative in alternatives
    ):
        tests = (tested or {}).get(symbol, 0)
        if tests:
            return (0, depth, _TESTED - tests, rank)
        return (1, len(alternatives), depth, rank)
    return (0, depth, len(alternatives), rank)


def _lexeme(
    grammar: Grammar,
    node: Node,
    of_characters: Callable[[Node], bool],
    seen: frozenset[Any],
) -> str | None:
    """How `node` derives as a flat lexeme: "V" if it holds value bytes (a regular expression,
    or a repetition of characters, `_lexical`), "" if it derives one literal string, and None
    if it holds a choice, a generated field or a repetition of anything else."""
    if isinstance(node, TerminalNode):
        return "V" if node.symbol.is_regex else ""
    if isinstance(node, NonTerminalNode):
        symbol = node.symbol
        if (
            symbol in grammar.generators
            or symbol in seen
            or symbol not in grammar.rules
        ):
            return None
        return _lexeme(grammar, grammar.rules[symbol], of_characters, seen | {symbol})
    if isinstance(node, Alternative):
        return None
    if isinstance(node, Repetition):
        return "V" if of_characters(node.node) else None
    parts = [_lexeme(grammar, child, of_characters, seen) for child in node.children()]
    if None in parts:
        return None
    return "V" if "V" in parts else ""


def _structures_held(node: Node, lexical: set[NonTerminal]) -> frozenset[NonTerminal]:
    """The nonterminals other than lexical tokens that `node` holds directly."""
    found, stack = set(), [node]
    while stack:
        item = stack.pop()
        if isinstance(item, NonTerminalNode):
            if item.symbol not in lexical:
                found.add(item.symbol)
            continue
        stack.extend(item.children())
    return frozenset(found)


def value_choices(
    grammar: Grammar, constraints: Iterable[Any], start: NonTerminal
) -> set[NonTerminal]:
    """The choices `start` derives that select a value of the input, not a structure
    (`_split_priority`).

    A choice selects a structure only when its alternatives hold different structures. It
    selects a value when every alternative is a flat lexeme, literals and value bytes with no
    choice inside (CBOR's argument in the initial byte or in 1, 2, 4 or 8 more, a float's
    precision, XML's `b'>' | <s> b'>'`, which is `<s>? b'>'`, literals written through helper
    rules), or when its alternatives hold one structure in different numbers or spellings: two
    or more hold the same nonterminals besides lexical tokens and no other holds any (an array
    of one to four items, tags 2 and 3 around a byte string). Such a value is a category of its
    own only when a hard constraint ties it to another field, as a table's length is tied to
    the header flag that states it: a choice is no value when a constraint names a field it derives
    (or itself) and one that is neither below nor above it. A constraint inside the choice (a
    string's length and its data) or over the whole input relates nothing outside."""
    from fandango.evolution.algorithm.tablao.dependencies import _quantified_referenced

    lexical, of_characters = _lexical(grammar)
    reachable = _reachable_from(grammar, start)
    found: set[NonTerminal] = set()
    for symbol, rule in grammar.rules.items():
        if (
            symbol not in reachable
            or not isinstance(rule, Alternative)
            or len(rule.alternatives) < 2
            or symbol in grammar.generators
            or all(_is_literal(a) for a in rule.alternatives)
        ):
            continue
        shapes = [
            _lexeme(grammar, a, of_characters, frozenset({symbol}))
            for a in rule.alternatives
        ]
        held = [_structures_held(a, lexical) for a in rule.alternatives]
        nonempty = [h for h in held if h]
        if None not in shapes or (len(nonempty) >= 2 and len(set(nonempty)) == 1):
            found.add(symbol)
    named = [
        {NonTerminal(name) for name in _quantified_referenced(constraint)}
        for constraint in constraints
        if isinstance(constraint, Constraint)
    ]
    reach: dict[NonTerminal, set[NonTerminal]] = {}

    def below(symbol: NonTerminal) -> set[NonTerminal]:
        if symbol not in reach:
            reach[symbol] = _reachable_from(grammar, symbol)
        return reach[symbol]

    coupled = {
        symbol
        for symbol in found
        if any(
            fields & below(symbol)
            and any(symbol not in below(f) for f in fields - below(symbol))
            for fields in named
        )
    }
    return found - coupled


def _count_shape(node: Node) -> tuple[NonTerminal, NonTerminal | None, int] | None:
    """(header, element, n) if `node` is `<H>`, `<H> <X>` or `<H> <X>{n}`, else None."""
    if isinstance(node, NonTerminalNode):
        return (node.symbol, None, 0)
    if (
        isinstance(node, Concatenation)
        and len(node.nodes) == 2
        and isinstance(node.nodes[0], NonTerminalNode)
    ):
        tail = node.nodes[1]
        if isinstance(tail, NonTerminalNode):
            return (node.nodes[0].symbol, tail.symbol, 1)
        if (
            isinstance(tail, Repetition)
            and isinstance(tail.node, NonTerminalNode)
            and tail.internal_max is not None
            and tail.min == tail.internal_max
        ):
            return (node.nodes[0].symbol, tail.node.symbol, tail.min)
    return None


def count_groups(grammar: Grammar) -> tuple[Grammar, dict[str, tuple[int, int, int]]]:
    """The grammar with each hand-unrolled repetition grouped into one alternative.

    A choice whose alternatives include one element repeated 0, 1, ..., m times, each behind a
    header of its count (`<h0> | <h1> <item> | ... | <h4> <item>{4} | <long>`, a header
    being a literal choice of one shape), chooses a count, not a structure, among
    them: they become the alternatives of a helper choice that takes their place, so inference
    splits the choice by structure (the counted arrays against the long one) and the count is
    drawn inside the class, as a bounded repetition's is. This is to repetition what
    `presence_chains` is to a hand-unrolled recursion.

    Also returns, per grouped choice, (position of the helper, alternatives grouped, alternatives
    before), so that the natural weights still give each of them the fuzzer's share."""
    rules = None
    grouped: dict[str, tuple[int, int, int]] = {}

    def signature(header: NonTerminal) -> tuple[int, bool]:
        rule = grammar.rules.get(header)
        options = getattr(rule, "alternatives", None) or [rule]
        return (len(options), all(_is_literal(option) for option in options))

    for symbol, rule in list(grammar.rules.items()):
        if not isinstance(rule, Alternative) or len(rule.alternatives) < 4:
            continue
        shapes: list[Any] = [
            _count_shape(alternative) for alternative in rule.alternatives
        ]
        elements = {
            shape[1] for shape in shapes if shape is not None and shape[1] is not None
        }
        if len(elements) != 1:
            continue
        element = elements.pop()
        counted = [
            i
            for i, shape in enumerate(shapes)
            if shape is not None and shape[1] == element
        ]
        signatures = {signature(shapes[i][0]) for i in counted}
        if len(signatures) != 1 or not next(iter(signatures))[1]:
            continue
        bare = [
            i
            for i, shape in enumerate(shapes)
            if shape is not None
            and shape[1] is None
            and signature(shape[0]) in signatures
        ]
        members = sorted(counted + bare[:1])
        counts = sorted(shapes[i][2] for i in members)
        headers = {shapes[i][0] for i in members}
        if (
            len(members) < 3
            or counts != list(range(counts[0], counts[0] + len(counts)))
            or len(headers) != len(members)
            or len(members) == len(rule.alternatives)
        ):
            continue
        if rules is None:
            rules = copied_rules(grammar.rules)
        rule = cast(Alternative, rules[symbol])
        helper = NonTerminal(f"<{symbol.name()[1:-1]}_counted>")
        rules[helper] = Alternative(
            [rule.alternatives[i] for i in members],
            rule._grammar_settings,
            id=rule.id + "_counted",
        )
        alternatives: list[Any] = []
        for i, alternative in enumerate(rule.alternatives):
            if i == members[0]:
                alternatives.append(NonTerminalNode(helper, rule._grammar_settings))
            elif i not in members:
                alternatives.append(alternative)
        rules[symbol] = Alternative(alternatives, rule._grammar_settings, id=rule.id)
        grouped[symbol.name()] = (members[0], len(members), len(rule.alternatives))
    return (grammar if rules is None else _copy(grammar, rules)), grouped


def _case_tests(constraints: Iterable[Any]) -> dict[NonTerminal, int]:
    """Per field, the hard constraints that compare it with literal values (`bytes(<x>) ==
    b'..'`, `!=`, `in (...)`, `not in (...)`): the cases the constraints distinguish by it."""
    import ast
    import re

    from fandango.evolution.algorithm.tablao.lift import _FIELD, _SUBJECT, _subject

    def literal(node: ast.expr) -> bool:
        if isinstance(node, ast.Constant):
            return True
        return (
            isinstance(node, (ast.Tuple, ast.List, ast.Set))
            and bool(node.elts)
            and all(isinstance(e, ast.Constant) for e in node.elts)
        )

    found: dict[NonTerminal, int] = {}
    for constraint in constraints:
        if not isinstance(constraint, Constraint):
            continue
        try:
            text = constraint.format_as_spec()
        except Exception:
            continue
        fields = sorted(set(_FIELD.findall(text)))
        if not fields or re.search(r">\s*\.", text):
            continue
        names = {_SUBJECT.format(i): field for i, field in enumerate(fields)}
        for name, field_name in names.items():
            text = text.replace(field_name, name)
        try:
            tree = ast.parse(text, mode="eval")
        except SyntaxError:
            continue
        hit: set[str] = set()
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Compare)
                and len(node.ops) == 1
                and isinstance(node.ops[0], (ast.Eq, ast.NotEq, ast.In, ast.NotIn))
            ):
                continue
            for side, other in (
                (node.left, node.comparators[0]),
                (node.comparators[0], node.left),
            ):
                subject = _subject(side)
                if subject is not None and literal(other):
                    hit.add(names[subject])
        for field_name in hit:
            symbol = NonTerminal(field_name)
            found[symbol] = found.get(symbol, 0) + 1
    return found


def specialize(grammar: Grammar, symbol: NonTerminal, index: int) -> Grammar:
    """A copy of `grammar` whose `symbol` always takes its `index`-th alternative."""
    rules = copied_rules(grammar.rules)
    rules[symbol] = cast(Alternative, rules[symbol]).alternatives[index]
    specialized = Grammar(
        grammar.grammar_settings,
        rules,
        fuzzing_mode=grammar.fuzzing_mode,
        local_variables=dict(grammar._local_variables),
        global_variables=dict(grammar._global_variables),
    )
    specialized.generators = dict(grammar.generators)
    specialized.prime()
    return specialized


def restrict(grammar: Grammar, symbol: NonTerminal, indices: list[int]) -> Grammar:
    """A copy of `grammar` whose `symbol` takes only its alternatives `indices`."""
    if len(indices) == 1:
        return specialize(grammar, symbol, indices[0])
    rules = copied_rules(grammar.rules)
    rule = cast(Alternative, rules[symbol])
    rules[symbol] = Alternative(
        [rule.alternatives[i] for i in indices], rule._grammar_settings, id=rule.id
    )
    restricted = Grammar(
        grammar.grammar_settings,
        rules,
        fuzzing_mode=grammar.fuzzing_mode,
        local_variables=dict(grammar._local_variables),
        global_variables=dict(grammar._global_variables),
    )
    restricted.generators = dict(grammar.generators)
    restricted.prime()
    return restricted


def _copy(grammar: Grammar, rules: dict[Any, Any]) -> Grammar:
    """A grammar like `grammar` with the rules `rules`, primed."""
    copied = Grammar(
        grammar.grammar_settings,
        rules,
        fuzzing_mode=grammar.fuzzing_mode,
        local_variables=dict(grammar._local_variables),
        global_variables=dict(grammar._global_variables),
    )
    copied.generators = dict(grammar.generators)
    copied.prime()
    return copied


def _kin(grammar: Grammar, x: NonTerminal, y: NonTerminal, failed: set[Any]) -> bool:
    """Whether `y`'s rule is a copy of `x`'s one nesting level down: the rules are equal up to
    pairs of kin nonterminals (assumed while they are compared, as for a bisimulation), except
    that `y` may keep only some of `x`'s alternatives, in any order, and narrower repetition
    bounds.
    A specification that bounds its nesting unrolls a recursion this way (JSON's `<value2>` to
    `<value4>`, whose deepest level has no containers); `failed` collects pairs that are not."""
    assumed: set[tuple[NonTerminal, NonTerminal]] = set()

    def symbols(p: NonTerminal, q: NonTerminal) -> bool:
        nonlocal assumed
        if p == q or (p, q) in assumed:
            return True
        if (p, q) in failed or p not in grammar.rules or q not in grammar.rules:
            return False
        saved = set(assumed)
        assumed.add((p, q))
        if nodes(grammar.rules[p], grammar.rules[q]):
            return True
        assumed = saved
        failed.add((p, q))
        return False

    def nodes(a: Node, b: Node) -> bool:
        if isinstance(a, NonTerminalNode) and isinstance(b, NonTerminalNode):
            return symbols(a.symbol, b.symbol)
        if isinstance(a, Alternative) and not isinstance(b, Alternative):
            # The deeper copy keeps one alternative.
            return any(nodes(alternative, b) for alternative in a.alternatives)
        if type(a) is not type(b):
            return False
        if isinstance(a, TerminalNode) and isinstance(b, TerminalNode):
            return a.symbol == b.symbol
        if isinstance(a, Alternative) and isinstance(b, Alternative):
            # Each kept alternative is a copy of a distinct one of `x`'s, in any order: a
            # rule's alternatives are a set, so reordering one level's keeps the levels.
            used: set[int] = set()
            for alternative in b.alternatives:
                match = next(
                    (
                        i
                        for i, option in enumerate(a.alternatives)
                        if i not in used and nodes(option, alternative)
                    ),
                    None,
                )
                if match is None:
                    return False
                used.add(match)
            return True
        if isinstance(a, Repetition) and isinstance(b, Repetition):
            return b.min >= a.min and b.max <= a.max and nodes(a.node, b.node)
        children, others = a.children(), b.children()
        if not children and not others:
            return str(a) == str(b)
        return len(children) == len(others) and all(
            nodes(child, other) for child, other in zip(children, others, strict=False)
        )

    return symbols(x, y)


def _kin_pairs(
    grammar: Grammar, start: NonTerminal, depth: dict[NonTerminal, int]
) -> tuple[list[NonTerminal], list[tuple[NonTerminal, NonTerminal]]]:
    """The bounded choices of `grammar`, and the pairs of them (x, y) where x derives y and
    y is kin to x (`_kin`): the levels of the unrolled recursions."""
    unbounded = _unbounded(grammar)
    choices = [
        symbol
        for symbol, node in grammar.rules.items()
        if symbol in depth
        and symbol not in unbounded
        and isinstance(node, Alternative)
        and len(node.alternatives) >= 2
    ]
    reach = {symbol: _reachable_from(grammar, symbol) for symbol in choices}
    failed: set[Any] = set()
    pairs = [
        (x, y)
        for x in choices
        for y in choices
        if x != y and y in reach[x] and _kin(grammar, x, y, failed)
    ]
    return choices, pairs


def _categorical(grammar: Grammar, symbol: NonTerminal) -> bool:
    """Whether `symbol` is a choice a category could split: a structural choice or a small
    literal enumeration (`MAX_ENUMERATION`), as `splittable_symbols` takes them."""
    rule = grammar.rules.get(symbol)
    return (
        isinstance(rule, Alternative)
        and len(rule.alternatives) >= 2
        and (
            len(rule.alternatives) <= MAX_ENUMERATION
            or not all(_is_literal(a) for a in rule.alternatives)
        )
        and symbol not in grammar.generators
    )


def _renaming(
    grammar: Grammar, x: NonTerminal, y: NonTerminal
) -> dict[NonTerminal, NonTerminal] | None:
    """The renaming under which `y`'s rule is a copy of `x`'s: the rules are equal up to pairs
    of corresponding nonterminals, assumed while they are compared as for a bisimulation
    (`_kin`), and a nonterminal both derive corresponds to itself. Corresponding fields, which
    derive no choice a category could split (`_categorical`), may differ (the first entry
    has the fixed offset 0, the others any offset). None if they are no copies."""
    renamed: dict[NonTerminal, NonTerminal] = {}
    targets: set[NonTerminal] = set()
    plain: dict[NonTerminal, bool] = {}

    def field(s: NonTerminal) -> bool:
        if s not in plain:
            plain[s] = not any(
                _categorical(grammar, r) for r in _reachable_from(grammar, s)
            )
        return plain[s]

    def symbols(p: NonTerminal, q: NonTerminal) -> bool:
        if p in renamed:
            return renamed[p] == q
        if p == q:
            return q not in targets
        if p not in grammar.rules or q not in grammar.rules or q in targets:
            return False
        renamed[p] = q
        targets.add(q)
        return (field(p) and field(q)) or nodes(grammar.rules[p], grammar.rules[q])

    def nodes(a: Node, b: Node) -> bool:
        if type(a) is not type(b):
            return False
        if isinstance(a, NonTerminalNode) and isinstance(b, NonTerminalNode):
            return symbols(a.symbol, b.symbol)
        if isinstance(a, TerminalNode) and isinstance(b, TerminalNode):
            return a.symbol == b.symbol
        if (
            isinstance(a, Repetition)
            and isinstance(b, Repetition)
            and (a.min != b.min or a.max != b.max)
        ):
            return False
        children, others = a.children(), b.children()
        if not children and not others:
            return str(a) == str(b)
        return len(children) == len(others) and all(
            nodes(child, other) for child, other in zip(children, others, strict=False)
        )

    return dict(renamed) if symbols(x, y) else None


def families(grammar: Grammar, start: NonTerminal) -> list[list[NonTerminal]]:
    """Choices whose rules are copies of each other in numbered sibling copies (family
    categories): a rule that derives side by side nonterminals whose rules are equal up to a
    renaming of what they derive (entries `<entry1>` to `<entry4>`, each with its own
    `<data1>` to `<data4>`) makes each choice in them and its copies one family. Copies
    that rename nothing below themselves (two flags of the same form) are not entries. Each
    member occurs at most once in an input and is a structural choice or a small enumeration
    (`splittable_symbols`); members are in rule order."""
    reachable = _reachable_from(grammar, start)
    parent: dict[NonTerminal, NonTerminal] = {}

    def find(s: NonTerminal) -> NonTerminal:
        while parent.get(s, s) != s:
            s = parent[s]
        return s

    for symbol in reachable:
        rule = grammar.rules[symbol]
        for alternative in (
            rule.alternatives if isinstance(rule, Alternative) else [rule]
        ):
            siblings, nodes = [], [alternative]
            while nodes:
                node = nodes.pop(0)
                if isinstance(node, NonTerminalNode):
                    if node.symbol not in siblings:
                        siblings.append(node.symbol)
                    continue
                nodes.extend(node.children())
            for at, x in enumerate(siblings):
                for y in siblings[at + 1 :]:
                    renaming = _renaming(grammar, x, y)
                    if renaming is None or not any(
                        p != q for p, q in renaming.items() if p != x
                    ):
                        continue
                    for p, q in renaming.items():
                        if p != q and find(p) != find(q):
                            parent[find(q)] = find(p)
    occurrences = _occurrences(grammar, start)
    order = {symbol: index for index, symbol in enumerate(grammar.rules)}
    groups: dict[NonTerminal, list[NonTerminal]] = {}
    for symbol in parent.keys() | set(parent.values()):
        if _categorical(grammar, symbol) and occurrences.get(symbol, 0.0) <= 1.0:
            groups.setdefault(find(symbol), []).append(symbol)
    found = [
        sorted(members, key=order.__getitem__)
        for members in groups.values()
        if len(members) >= 2
    ]
    return sorted(found, key=lambda members: order[members[0]])


def _specialize_all(
    grammar: Grammar, symbols: list[NonTerminal], index: int
) -> Grammar:
    """A copy of `grammar` whose `symbols` all take their `index`-th alternative."""
    rules = copied_rules(grammar.rules)
    for symbol in symbols:
        rules[symbol] = cast(Alternative, rules[symbol]).alternatives[index]
    return _copy(grammar, rules)


def _decided(grammar: Grammar, folded: Mode) -> dict[NonTerminal, int]:
    """The choices between literals that a folded mode fixes, `<x> == literal` with one
    alternative of `<x>` that literal (a method field once the data is fixed): each with
    the index of that alternative."""
    import ast

    from fandango.constraints.comparison import ComparisonConstraint
    from fandango.constraints.failing_tree import Comparison
    from fandango.language.search import RuleSearch

    found: dict[NonTerminal, int] = {}
    for constraint in folded.constraints:
        if not isinstance(constraint, ComparisonConstraint) or (
            constraint._operator != Comparison.EQUAL
        ):
            continue
        for source, searches, other, others in (
            (
                constraint._left,
                constraint._left_searches,
                constraint._right,
                constraint._right_searches,
            ),
            (
                constraint._right,
                constraint._right_searches,
                constraint._left,
                constraint._left_searches,
            ),
        ):
            if len(searches) != 1 or others:
                continue
            ((name, search),) = searches.items()
            rule = grammar.rules.get(cast(Any, getattr(search, "symbol", None)))
            if (
                type(search) is not RuleSearch
                or source.strip() != name
                or not isinstance(rule, Alternative)
            ):
                continue
            try:
                value = ast.literal_eval(other)
            except (SyntaxError, ValueError):
                continue
            texts = [_literal_text(a) for a in rule.alternatives]
            if texts.count(value) == 1:
                found[search.symbol] = texts.index(value)
    return found


def _family_kind(
    tree: DerivationTree, members: tuple[tuple[str, list[Node]], ...]
) -> int | None:
    """The alternative that every member of a family present in `tree` takes, -1 if they
    mix alternatives, or None if no member is present or recognized."""
    kinds = {
        _alternative_index(alternatives, node)
        for name, alternatives in members
        for node in tree.find_all_nodes(NonTerminal(name), exclude_read_only=False)
    }
    kinds.discard(None)
    if not kinds:
        return None
    return kinds.pop() if len(kinds) == 1 else -1


def _family_shares(
    grammar: Grammar, start: NonTerminal, members: tuple[tuple[str, list[Node]], ...]
) -> list[float]:
    """The share of the grammar fuzzer's inputs in each class of a family (every member takes
    one alternative, then mixed), as `_repeated_shares` finds them."""
    from fandango.evolution.algorithm.tablao.producer import minimal_size

    alternatives = len(members[0][1])
    counts = [0.5] * (alternatives + 1)
    minimum = minimal_size(grammar.rules.get(start))
    state = random.getstate()
    try:
        for tree in _share_samples(grammar, start, minimum):
            kind = _family_kind(tree, members)
            if kind is not None:
                counts[alternatives if kind < 0 else kind] += 1
    finally:
        random.setstate(state)
    total = sum(counts)
    return [count / total for count in counts]


def presence_chains(grammar: Grammar, start: NonTerminal) -> list[list[frozenset[Any]]]:
    """Levels of nesting whose deepest one an input reaches (presence categories).

    A choice kin to a choice it derives (`_kin`) is one level of an unrolled recursion. Its
    container alternatives are those that reach a kin choice, the nonterminals there that do so
    are the level's containers (JSON's `<object2>` and `<array2>`), and its other alternatives
    stop the nesting. Levels with a container in common are merged (a document that nests
    both in a document's and in an array's elements), and levels one of which derives the other form one chain,
    shallowest first. The deepest level an input holds a container of is a category of the
    input (category-partition testing on presence: the containers of one level present, those
    of every deeper level absent), with one more class for inputs without any."""
    depth = _depths(grammar, start)
    choices, pairs = _kin_pairs(grammar, start, depth)
    kin = {x for x, _y in pairs} | {y for _x, y in pairs}
    if not kin:
        return []
    # Kin choices form families, one per unrolled recursion (union-find over the pairs).
    family = {symbol: symbol for symbol in kin}

    def find(symbol: NonTerminal) -> NonTerminal:
        while family[symbol] != symbol:
            symbol = family[symbol]
        return symbol

    for x, y in pairs:
        family[find(y)] = find(x)
    levels: list[
        tuple[set[NonTerminal], set[NonTerminal]]
    ] = []  # (containers, families)
    for choice in choices:
        if choice not in kin:
            continue
        containers: set[NonTerminal] = set()
        stops: set[NonTerminal] = set()
        held: set[NonTerminal] = set()
        count = False
        for alternative in cast(Alternative, grammar.rules[choice]).alternatives:
            inner = {n.symbol for n in _nonterminal_nodes(alternative)}
            found = {n for n in inner if (_reachable_from(grammar, n) - {choice}) & kin}
            if not found:
                stops |= inner
                continue
            containers |= found
            held |= inner
            # A choice of how many elements a container holds (JSON's empty or non-empty
            # object, an array's length) is no level of its own: an alternative
            # holds several containers, or the stopping ones hold nothing the others do not.
            count = count or _occurrences_in(alternative, found) > 1
        if containers and not count and not stops <= held:
            levels.append((containers, {find(choice)}))
    merged: list[tuple[set[NonTerminal], set[NonTerminal]]] = []
    for level, families in levels:
        for other in [m for m in merged if m[0] & level]:
            merged.remove(other)
            level, families = level | other[0], families | other[1]
        merged.append((level, families))
    below = {
        id(level): set().union(*(_reachable_from(grammar, s) for s in level)) - level
        for level, _f in merged
    }
    chains: list[list[tuple[set[NonTerminal], set[NonTerminal]]]] = []
    for level, families in sorted(merged, key=lambda m: min(depth[s] for s in m[0])):
        for chain in chains:
            if level & below[id(chain[-1][0])]:
                chain.append((level, families))
                break
        else:
            chains.append([(level, families)])
    # Two families can take turns in one chain, a choice of each between two levels (XML's
    # element content between an item and its element, CBOR's tag between an item and the
    # tagged one). The family of the outermost level counts the levels.
    levelled = [
        [level for level, families in chain if families & chain[0][1]]
        for chain in chains
    ]
    return [[frozenset(level) for level in chain] for chain in levelled]


def _alike(grammar: Grammar, x: NonTerminal, y: NonTerminal, failed: set[Any]) -> bool:
    """Whether `x`'s and `y`'s rules are equal up to pairs of alike nonterminals and their
    terminals (assumed while they are compared, as in `_kin`): parallel slots of one structure
    that differ only in their spellings (sections whose headers differ only in the slot's
    name). `failed` collects pairs that are not."""
    assumed: set[tuple[NonTerminal, NonTerminal]] = set()

    def symbols(p: NonTerminal, q: NonTerminal) -> bool:
        nonlocal assumed
        if p == q or (p, q) in assumed:
            return True
        if (p, q) in failed or p not in grammar.rules or q not in grammar.rules:
            return False
        saved = set(assumed)
        assumed.add((p, q))
        if nodes(grammar.rules[p], grammar.rules[q]):
            return True
        assumed = saved
        failed.add((p, q))
        return False

    def nodes(a: Node, b: Node) -> bool:
        if type(a) is not type(b):
            return False
        if isinstance(a, NonTerminalNode) and isinstance(b, NonTerminalNode):
            return symbols(a.symbol, b.symbol)
        if isinstance(a, TerminalNode):
            return True
        if (
            isinstance(a, Repetition)
            and isinstance(b, Repetition)
            and (a.min, a.max) != (b.min, b.max)
        ):
            return False
        children, others = a.children(), b.children()
        return len(children) == len(others) and all(
            nodes(child, other) for child, other in zip(children, others, strict=False)
        )

    return symbols(x, y)


def _container(grammar: Grammar, node: Node) -> NonTerminal | None:
    """The nonterminal `node` is, or repeats (None if it is neither)."""
    if isinstance(node, Repetition):
        node = node.node
    if isinstance(node, NonTerminalNode) and node.symbol in grammar.rules:
        return node.symbol
    return None


def slot_chains(grammar: Grammar, start: NonTerminal) -> list[list[frozenset[Any]]]:
    """Levels of structure that parallel slots hold, whose richest one an input reaches (slot
    categories).

    Choices alike to each other (`_alike`), none of which derives another, are parallel slots
    of one structure (sections alike up to their names). When each of their alternatives is one
    container (a nonterminal, or a repetition of one), the containers of one alternative form a
    level, ranked in the order of the alternatives (a specification lists the plainer forms
    first: a single section, then a list of them). The
    richest level some slot takes is a category of the input, as the deepest level of nesting
    is (`presence_chains`, whose classes these share), with one more class for inputs without
    any slot."""
    depth = _depths(grammar, start)
    unbounded = _unbounded(grammar)
    choices = [
        symbol
        for symbol, node in grammar.rules.items()
        if symbol in depth
        and symbol not in unbounded
        and isinstance(node, Alternative)
        and len(node.alternatives) >= 2
        and all(_container(grammar, a) for a in node.alternatives)
    ]
    reach = {symbol: _reachable_from(grammar, symbol) for symbol in choices}
    failed: set[Any] = set()
    families: list[list[NonTerminal]] = []
    for choice in choices:
        for family in families:
            if _alike(grammar, family[0], choice, failed) and not any(
                choice in reach[member] or member in reach[choice] for member in family
            ):
                family.append(choice)
                break
        else:
            families.append([choice])
    chains = []
    for family in families:
        if len(family) < 2:
            continue
        levels = [
            frozenset(
                _container(
                    grammar,
                    cast(Alternative, grammar.rules[member]).alternatives[position],
                )
                for member in family
            )
            for position in range(
                len(cast(Alternative, grammar.rules[family[0]]).alternatives)
            )
        ]
        if len(frozenset().union(*levels)) == len(family) * len(levels):
            chains.append(levels)
    return chains


def _marked(grammar: Grammar, alternatives: list[Node]) -> NonTerminal | None:
    """The marked form of a choice between two forms, a plain one and a nonterminal of its own
    (`<aws> ::= <sp> | <anl>`); None for any other choice."""
    if len(alternatives) != 2 or not isinstance(alternatives[1], NonTerminalNode):
        return None
    marked = alternatives[1].symbol
    plain = {n.symbol for n in _nonterminal_nodes(alternatives[0])}
    return marked if marked in grammar.rules and marked not in plain else None


def form_chains(
    grammar: Grammar, start: NonTerminal, chains: list[list[frozenset[Any]]]
) -> list[list[frozenset[Any]]]:
    """The marked forms that every level of an unrolled recursion offers, some of which an
    input takes or none (existential categories).

    A choice between two forms, a plain one and a marked one (`_marked`), is shared by the
    levels of a presence chain (`presence_chains`) when each level holds it: as the forms that
    stop the nesting at every level (values, a scalar or a multi-line string), or as a
    choice that a container of every level holds (blanks inside an array, spaces or line
    breaks). Whether an input holds a marked form anywhere is one category per chain
    (category-partition testing on presence: none of them, or some), split as a presence
    category of one level: the class without them is the grammar without them (`absent`), the
    other grafts one in (`Presence`)."""
    depth = _depths(grammar, start)
    _choices, pairs = _kin_pairs(grammar, start, depth)
    kin = {x for x, _y in pairs} | {y for _x, y in pairs}
    found = []
    for chain in chains:
        containers = frozenset().union(*chain)
        cut = kin | containers
        marked: set[NonTerminal] = set()
        # The forms that stop the nesting: the marked one that every value choice (a kin choice
        # that holds a container of the chain, or that a container derives before any other
        # kin choice) offers among its alternatives that derive no container.
        inside: set[NonTerminal] = set()
        stack = [
            n.symbol for s in containers for n in _nonterminal_nodes(grammar.rules[s])
        ]
        while stack:
            symbol = stack.pop()
            if symbol in inside or symbol not in grammar.rules or symbol in containers:
                continue
            inside.add(symbol)
            if symbol not in kin:
                stack.extend(
                    n.symbol for n in _nonterminal_nodes(grammar.rules[symbol])
                )
        values = {
            choice
            for choice in kin - containers
            if choice in inside
            or any(
                n.symbol in containers
                for n in _nonterminal_nodes(grammar.rules[choice])
            )
        }
        forms = {
            _marked(
                grammar,
                [
                    a
                    for a in cast(Alternative, grammar.rules[choice]).alternatives
                    if not any(
                        _reachable_from(grammar, n.symbol) & cut
                        for n in _nonterminal_nodes(a)
                    )
                ],
            )
            for choice in values
        }
        if len(forms) == 1 and None not in forms:
            marked |= cast(set[Any], forms)
        # The layout of the containers: a choice that a container of every level holds.
        held = [
            set().union(
                *(
                    {n.symbol for n in _nonterminal_nodes(grammar.rules[s])}
                    for s in level
                    if s in grammar.rules
                )
            )
            for level in chain
        ]
        for symbol in set.intersection(*held) - cut:
            rule = grammar.rules.get(symbol)
            form = (
                _marked(grammar, rule.alternatives)
                if isinstance(rule, Alternative)
                else None
            )
            if form is not None:
                marked.add(form)
        if marked:
            found.append([frozenset(marked)])
    return found


def _occurrences_in(node: Node, symbols: set[NonTerminal]) -> float:
    """The most occurrences of `symbols` one derivation of `node` holds directly."""
    if isinstance(node, NonTerminalNode):
        return 1.0 if node.symbol in symbols else 0.0
    if isinstance(node, Alternative):
        return max(
            (_occurrences_in(a, symbols) for a in node.alternatives), default=0.0
        )
    if isinstance(node, Repetition):
        return _occurrences_in(node.node, symbols) * node.max
    return sum((_occurrences_in(child, symbols) for child in node.children()), 0.0)


def _nonterminal_nodes(node: Node) -> list[NonTerminalNode]:
    found, stack = [], [node]
    while stack:
        item = stack.pop()
        if isinstance(item, NonTerminalNode):
            found.append(item)
            continue
        stack.extend(item.children())
    return found


def absent(
    grammar: Grammar, symbols: frozenset[Any], start: NonTerminal
) -> Grammar | None:
    """A copy of `grammar` that derives none of `symbols`: every alternative each derivation of
    which holds one is removed, and an optional repetition of such an element is dropped
    (constructive absence, as `restrict` is for alternatives). None if `start` derives only
    inputs with one of them."""
    productive: set[NonTerminal] = set()

    def holds(node: Node) -> bool:
        if isinstance(node, NonTerminalNode):
            return node.symbol in productive or node.symbol not in grammar.rules
        if isinstance(node, Alternative):
            return any(holds(alternative) for alternative in node.alternatives)
        if isinstance(node, Repetition):
            return node.min == 0 or holds(node.node)
        return all(holds(child) for child in node.children())

    changed = True
    while changed:
        changed = False
        for symbol, rule in grammar.rules.items():
            if symbol not in productive and symbol not in symbols and holds(rule):
                productive.add(symbol)
                changed = True
    if start not in productive:
        return None

    def prune(node: Node) -> Node:
        if isinstance(node, Alternative):
            kept = [prune(a) for a in node.alternatives if holds(a)]
            if len(kept) == 1:
                return kept[0]
            node.alternatives = kept
            return node
        if isinstance(node, Repetition):
            if not holds(node.node):
                return Concatenation([], node._grammar_settings, id=node.id)
            node.node = prune(node.node)
            return node
        if isinstance(node, Concatenation):
            node.nodes = [prune(child) for child in node.nodes]
        return node

    rules = copied_rules(grammar.rules)
    for symbol in productive:
        rules[symbol] = prune(rules[symbol])
    return _copy(grammar, rules)


class HoldingRepetition(Concatenation):
    """A repetition whose last element is drawn from `inner`, a narrowed copy of its element.

    That element has its place in the repetition, as the others do. Without one, a copy that
    resizes the list (`TablaoAlgorithm._resize`) counts one element too few and can add one
    more than the grammar allows: one CBOR output in 2,000 had an array or a map of five, and
    no constraint speaks of the grammar's bounds."""

    def __init__(self, original: Repetition, inner: Node) -> None:
        nodes = [inner]
        if original.max > 1:
            rest = Repetition(
                original.node,
                original._grammar_settings,
                id=original.id,
                min_=max(original.min - 1, 0),
                max_=original.max - 1,
            )
            nodes = [rest, inner]
        super().__init__(nodes, original._grammar_settings, id=original.id)
        # The number of the latest derivation, as a repetition has one.
        self.iteration = original.iteration

    def fuzz(
        self,
        parent: DerivationTree,
        grammar: Grammar,
        max_nodes: int = 100,
        in_message: bool = False,
    ) -> None:
        before = len(parent.children)
        self.iteration += 1
        if len(self.nodes) > 1:
            # it counts up as it derives
            cast(Repetition, self.nodes[0]).iteration = self.iteration - 1
        super().fuzz(parent, grammar, max_nodes, in_message)
        index = 0
        for child in parent.children[before:]:
            origin = child.origin_repetitions[0] if child.origin_repetitions else None
            if origin is not None and origin[:2] == (self.id, self.iteration):
                index = origin[2] + 1
            else:
                child.origin_repetitions.insert(0, (self.id, self.iteration, index))


def _forced(
    grammar: Grammar, start: NonTerminal, target: NonTerminal
) -> tuple[Grammar, list[NonTerminal]] | None:
    """A copy of `grammar` in which each symbol on a shortest path from `start` to `target`
    derives the next one: its choices keep the alternatives that hold it, and a repetition of
    it holds it at least once. Regenerating any node of the path from it yields `target`
    (`Presence.graft`). None if `grammar` cannot derive `target`."""
    parent: dict[NonTerminal, NonTerminal | None] = {start: None}
    frontier = [start]
    while frontier and target not in parent:
        nxt = []
        for symbol in frontier:
            for node in _nonterminal_nodes(
                grammar.rules.get(symbol, Concatenation([], []))
            ):
                if node.symbol not in parent and node.symbol in grammar.rules:
                    parent[node.symbol] = symbol
                    nxt.append(node.symbol)
        frontier = nxt
    if target not in parent:
        return None
    path = [target]
    while parent[path[-1]] is not None:
        path.append(cast(NonTerminal, parent[path[-1]]))
    path.reverse()

    def holding(node: Node, symbol: NonTerminal) -> Node | None:
        if isinstance(node, NonTerminalNode):
            return node if node.symbol == symbol else None
        if isinstance(node, Alternative):
            kept = [
                k
                for k in (holding(a, symbol) for a in node.alternatives)
                if k is not None
            ]
            if not kept:
                return None
            if len(kept) == 1:
                return kept[0]
            node.alternatives = kept
            return node
        if isinstance(node, Repetition):
            inner = holding(copied_node(node.node), symbol)
            if inner is None:
                return None
            return HoldingRepetition(node, inner)
        if isinstance(node, Concatenation):
            for position, child in enumerate(node.nodes):
                inner = holding(child, symbol)
                if inner is not None:
                    node.nodes[position] = inner
                    return node
        return None

    rules = copied_rules(grammar.rules)
    for symbol, following in zip(path, path[1:], strict=False):
        forced = holding(rules[symbol], following)
        if forced is None:
            return None
        rules[symbol] = forced
    return _copy(grammar, rules), path[:-1]


class Presence:
    """Membership in a class of a presence category (`presence_chains`): some container of the
    class's level is present and none of a deeper level (which the class's grammar already
    cannot derive). `graft` makes a skeleton that lacks the level hold it: the node of a
    shortest path to a container that lies deepest in the skeleton is regenerated from a
    grammar that derives the container there (`_forced`), so the rest of the skeleton keeps
    its draw."""

    def __init__(
        self,
        grammar: Grammar,
        start: NonTerminal,
        level: frozenset[Any],
        deeper: frozenset[Any],
    ) -> None:
        self._grammar = grammar
        self._start = start
        self.level = level
        self.deeper = deeper
        self._targets = sorted(
            (s for s in level if s in _reachable_from(grammar, start)),
            key=lambda s: s.name(),
        )
        self._forced: dict[NonTerminal, tuple[Any, ...] | None] = {}

    def holds(self, tree: DerivationTree) -> bool:
        if any(tree.find_all_nodes(s, exclude_read_only=False) for s in self.deeper):
            return False
        return not self.level or any(
            tree.find_all_nodes(s, exclude_read_only=False) for s in self.level
        )

    def graft(self, skeleton: DerivationTree, grammar: Grammar) -> DerivationTree:
        from fandango.evolution.algorithm.tablao.producer import fuzz_budget

        if not self._targets or self.holds(skeleton):
            return skeleton
        target = random.choice(self._targets)
        if target not in self._forced:
            self._forced[target] = _forced(self._grammar, self._start, target)
        if self._forced[target] is None:
            return skeleton
        forced, path = cast(tuple[Any, ...], self._forced[target])
        for symbol in reversed(path):
            nodes = skeleton.find_all_nodes(symbol, exclude_read_only=False)
            if symbol == self._start and not nodes:
                nodes = [skeleton]
            if nodes:
                node = random.choice(nodes)
                occurrence = DerivationTree(symbol)
                forced.rules[symbol].fuzz(occurrence, forced, fuzz_budget())
                if node is skeleton:
                    return occurrence
                return skeleton.replace(grammar, node, occurrence)
        return skeleton


def _presence_shares(
    grammar: Grammar, start: NonTerminal, chain: list[frozenset[Any]]
) -> list[float]:
    """The share of the grammar fuzzer's inputs whose deepest level of `chain` is each level
    (none first), as `_repeated_shares` estimates a repeated choice's."""
    counts = [0.5] * (len(chain) + 1)
    state = random.getstate()
    try:
        for tree in _share_samples(grammar, start, None):
            reached = 0
            for index, level in enumerate(chain, start=1):
                if any(tree.find_all_nodes(s, exclude_read_only=False) for s in level):
                    reached = index
            counts[reached] += 1
    finally:
        random.setstate(state)
    total = sum(counts)
    return [count / total for count in counts]


def _serialize(tree: DerivationTree) -> str | bytes:
    return tree.to_bytes() if tree.contains_bytes() else str(tree)


def _reaches_computed_count(grammar: Grammar, symbol: NonTerminal) -> bool:
    """Whether a derivation of `symbol` can contain a repetition with a computed count."""
    seen: set[NonTerminal] = set()
    pending = [symbol]
    while pending:
        current = pending.pop()
        if current in seen or current not in grammar.rules:
            continue
        seen.add(current)
        nodes: list[Node] = [grammar.rules[current]]
        while nodes:
            node = nodes.pop()
            if isinstance(node, Repetition) and node.bounds_constraint is not None:
                return True
            if isinstance(node, NonTerminalNode):
                pending.append(node.symbol)
            nodes.extend(node.children())
    return False


def _below(grammar: Grammar, symbol: NonTerminal) -> Grammar:
    """The rules of `grammar` that `symbol` derives, as a grammar to parse values of
    `symbol` with: its parser is compiled from those rules alone."""
    derived = _graph(grammar).reach(symbol) | {symbol}
    part = Grammar(
        grammar.grammar_settings,
        {name: rule for name, rule in grammar.rules.items() if name in derived},
        fuzzing_mode=grammar.fuzzing_mode,
        local_variables=dict(grammar._local_variables),
        global_variables=dict(grammar._global_variables),
    )
    part.generators = {
        name: generator
        for name, generator in grammar.generators.items()
        if name in derived
    }
    return part


def _completes(grammar: Grammar, symbol: NonTerminal) -> bool:
    """Whether `symbol` derives a finite value. One specialized to an alternative that holds
    the symbol again (`<item> ::= '2' <item> <item>`) does not, and a draw of it only ends at
    Python's recursion limit."""
    complete: set[NonTerminal] = set()

    def ends(node: Node) -> bool:
        if isinstance(node, NonTerminalNode):
            return node.symbol in complete or node.symbol not in grammar.rules
        if isinstance(node, Alternative):
            return any(ends(child) for child in node.alternatives)
        if isinstance(node, Repetition):
            if node.bounds_constraint is not None or node.min == 0:
                return True
        return all(ends(child) for child in node.children())

    pending = _graph(grammar).reach(symbol) | {symbol}
    while symbol not in complete:
        found = {name for name in pending - complete if ends(grammar.rules[name])}
        if not found:
            return False
        complete |= found
    return True


def _ambiguous(grammars: list[Grammar], symbol: NonTerminal) -> bool:
    """Whether a value `symbol` derives under one alternative also derives under another.

    `grammars[i]` is the grammar specialized to alternative i. Sample values of `symbol` from
    each are parsed with `symbol` as the start under the others. This is a property of the
    grammar, so the samples need not satisfy any constraint, and parsing the symbol alone avoids
    re-parsing whole inputs (Fandango cannot re-parse every format, e.g. PNG's generator-linked
    IDAT).
    """
    # Parsing a repetition whose count is computed from other fields enumerates every
    # count it can take, which reached 11 GB on PNG for a single short value. Without a
    # parse, the alternatives count as distinct.
    if any(_reaches_computed_count(grammar, symbol) for grammar in grammars):
        return False
    deadline = time.monotonic() + _PARSE_BUDGET
    samples = []
    for grammar in grammars:
        values: list[Any] = []
        for _ in range(_PARSE_SAMPLES if _completes(grammar, symbol) else 0):
            try:
                value = _serialize(grammar.fuzz(symbol))
            except Exception:
                continue
            if len(value) <= _PARSE_MAX_LEN:
                values.append(value)
        samples.append(values)
    # One grammar after the other: a grammar's first parse compiles its parser, and only the
    # parsers of the grammars used last are kept (`Grammar._parser`). Taking the grammars
    # in turn for each value compiled a parser for nearly every parse where a symbol has
    # more alternatives than parsers are kept. A parser is compiled from the rules the
    # symbol derives only (`_below`): one of the whole grammar for each alternative took
    # 1.8 of the 7 seconds of PHP's inference.
    for other, whole in enumerate(grammars):
        other_grammar = _below(whole, symbol)
        # The shortest first: one value decides, and under a rule of opaque parts (a PNG's
        # chunks, each `rb'[\x00-\xff]+'` with a generator) one of 250 bytes took 25 seconds.
        for value in sorted(
            (
                value
                for position, values in enumerate(samples)
                if other != position
                for value in values
            ),
            key=len,
        ):
            if time.monotonic() > deadline:
                return False
            try:
                if other_grammar.parse(value, start=symbol) is not None:
                    return True
            except Exception:
                continue
    return False


def _ambiguous_inputs(
    grammars: list[Grammar],
    start: NonTerminal,
    constraints: Iterable[Constraint | SoftValue],
    folded: Callable[[Grammar], list[tuple[int, Mode, Mode]]],
    local_search: bool,
) -> bool:
    """`_ambiguous` for whole inputs that satisfy the constraints: whether one of an
    alternative can be read under another so that they still hold.

    The grammar of AR reads an archive in an archive as two members of a plain one, and the
    members' sizes rule that reading out. An alternative for which a few draws find no valid
    input counts as distinct.
    """
    deadline = time.monotonic() + _PARSE_BUDGET
    hard = [c for c in constraints if isinstance(c, Constraint)]

    def valid(tree: DerivationTree) -> bool:
        try:
            return all(c.check(tree) for c in hard)
        except Exception:
            return False

    samples: list[list[Any]] = []
    for grammar in grammars:
        values: list[Any] = []
        alive = folded(grammar)[:_PARSE_SAMPLES] if _completes(grammar, start) else []
        for plan in Planner(grammar).create_plans([f for _i, _m, f in alive]):
            producer = Producer(
                grammar,
                plan,
                start_symbol=start.name(),
                search_steps=_PROBE_SEARCH_STEPS,
                local_search=local_search,
            )
            for _ in range(_PARSE_SAMPLES):
                try:
                    tree = producer.produce_one()
                except Exception:
                    continue
                if valid(tree):
                    values.append(_serialize(tree))
                    break
        samples.append(values)
    for other, grammar in enumerate(grammars):
        for value in sorted(
            (v for i, values in enumerate(samples) if i != other for v in values),
            key=len,
        ):
            if time.monotonic() > deadline:
                return False
            try:
                readings = grammar.parse_forest(value, start=start)
                if any(valid(t) for t in itertools.islice(readings, _READINGS)):
                    return True
            except Exception:
                continue
    return False


def _choice_text(grammar: Grammar, choice: Choice) -> str:
    """The specification text of a choice's alternative (the rest class's sorts last). A
    category without a rule of its own (a level of nesting, a family) is ordered by its value,
    which its own order already makes canonical."""
    rule = grammar.rules.get(NonTerminal(choice[0]))
    if not isinstance(rule, Alternative):
        return f"{choice[0]}#{choice[1]:08d}"
    alternatives = rule.alternatives
    return (
        alternatives[choice[1]].format_as_spec()
        if choice[1] < len(alternatives)
        else "\uffff"
    )


def _label(choices: tuple[Choice, ...], mode_index: int, modes: int) -> str:
    parts = [f"{name}#{index}" for name, index in choices]
    if modes > 1:
        parts.append(f"mode{mode_index}")
    return ",".join(parts) or "single"


def _pairwise_selection(
    parents: dict[int, tuple[Choice, ...]],
    split: dict[int, list[Any]],
    room: int,
    weight: Callable[[Any], int],
    rest: dict[int, int],
    mandatory: dict[int, int],
    canonical: dict[tuple[int, int], tuple[Any, ...]] | None = None,
) -> tuple[dict[int, list[Any]], int] | None:
    """Classes for a category whose product with the others exceeds the budget.

    `split[p]` holds the feasible specializations of structure `p` to each choice of the
    category, and `parents[p]` the choices `p` already makes. Instead of every combination,
    each structure takes one choice of the category (horizontal growth of the In-Parameter-
    Order strategy, Lei and Tai 1998), the one that adds the most pairs not yet covered; then
    further specializations are added, most new pairs first, while they fit in `room` classes
    (vertical growth). A pair is a choice of the category together with a choice of an earlier
    category in one structure; only the pairs some feasible specialization holds are
    required, so combinations that folding pruned are never asked for. Every choice of the
    category is also required once.

    Ties follow `canonical[(p, i)]`, the specification text of the choice of specialization i
    of structure p and of the choices of p (`_choice_text`), not the order in which the
    alternatives are written, so that reordering a rule's alternatives selects the same
    classes. Without it, the written order (the position and index) decides.

    The classes of a structure must still cover its inputs: the choices it selects no class
    for share one class of their own, the rest, which costs `rest[p]` classes while a structure
    leaves a choice out (the caller builds it). `mandatory[p]` is a specialization that `p`
    selects in any case (the rest class of a repeated choice).

    Greedy growth depends on how ties between choices that add as many pairs are broken. The
    selection is made with the earlier choice first and with `_PAIRWISE_ORDERS` random tie
    orders (AETG's random candidates, Cohen et al. 1997), drawn from a generator of its own so
    that the global random state is untouched, and the one with the fewest uncovered pairs,
    then the fewest classes, is kept. The result is deterministic.

    Returns the selected specializations per structure and the number of required pairs
    left uncovered, or None if one choice per structure already exceeds `room`.
    """

    def items(position: int, replacement: Any) -> set[Any]:
        value = replacement[0][-1][1]
        return {("choice", value)} | {(value, choice) for choice in parents[position]}

    required: set[Any] = set()
    for position, replacements in split.items():
        for replacement in replacements:
            required |= items(position, replacement)

    keys = [
        (position, i) for position in sorted(split) for i in range(len(split[position]))
    ]
    if canonical is not None:
        keys.sort(key=canonical.__getitem__)
    else:
        canonical = {key: (key[1], key[0]) for key in keys}
    positions = sorted(
        split, key=lambda p: min(canonical[key][1:] for key in keys if key[0] == p)
    )

    def grow(
        tie: dict[tuple[int, int], float],
    ) -> tuple[dict[int, list[Any]], int, int] | None:
        covered: set[Any] = set()
        selected: dict[int, list[Any]] = {}
        used: set[tuple[int, int]] = set()
        total = 0
        left: dict[int, int] = {}  # per structure, the choices not selected yet
        for position in positions:
            replacements = split[position]
            best = mandatory.get(position)
            if best is None:
                best = max(
                    range(len(replacements)),
                    key=lambda i: (
                        len(items(position, replacements[i]) - covered),
                        -weight(replacements[i][2]),
                        tie[(position, i)],
                    ),
                )
            selected[position] = [replacements[best]]
            used.add((position, best))
            covered |= items(position, replacements[best])
            left[position] = len(replacements) - 1
            total += weight(replacements[best][2]) + (
                rest[position] if left[position] else 0
            )
        if total > room:
            return None

        def cost(position: int, replacement: Any) -> int:
            # Selecting a structure's last choice left out makes its rest class unneeded.
            return weight(replacement[2]) - (
                rest[position] if left[position] == 1 else 0
            )

        while required - covered:
            best_rank, best_key = None, None
            for position in positions:
                for i, replacement in enumerate(split[position]):
                    if (position, i) in used or total + cost(
                        position, replacement
                    ) > room:
                        continue
                    gain = len(items(position, replacement) & (required - covered))
                    rank = (gain, tie[(position, i)])
                    if gain and (best_rank is None or rank > best_rank):
                        best_rank, best_key = rank, (position, i)
            if best_key is None:
                break
            position, i = best_key
            replacement = split[position][i]
            used.add(best_key)
            covered |= items(position, replacement)
            total += cost(position, replacement)
            left[position] -= 1
            selected[position].append(replacement)
        for position in selected:
            order = {id(r): i for i, r in enumerate(split[position])}
            selected[position].sort(key=lambda r: order[id(r)])
        return selected, len(required - covered), total

    ties = [
        {
            key: -float(rank)
            for rank, key in enumerate(sorted(keys, key=canonical.__getitem__))
        }
    ]
    generator = random.Random(len(keys))
    for _ in range(_PAIRWISE_ORDERS):
        ties.append({key: generator.random() for key in keys})
    best = None
    for tie in ties:
        grown = grow(tie)
        if grown is not None and (best is None or grown[1:] < best[1:]):
            best = grown
    if best is None:
        return None
    return best[0], best[1]


def _presence_split(
    structures: list[Any],
    chain: list[frozenset[Any]],
    symbol: NonTerminal,
    start: NonTerminal,
    alive: Callable[[Grammar], Any],
    report: InferenceReport,
    presence: dict[Any, Any],
    presence_share: dict[Any, Any],
) -> dict[int, list[Any]]:
    """The classes of a presence category in each structure that derives its containers: one
    per level that the structure can make the deepest (its grammar without the deeper levels'
    containers, `absent`), and one without any, where they are feasible. A structure with fewer
    than two keeps its class."""
    split: dict[int, list[Any]] = {}
    for position, (choices, g, _a) in enumerate(structures):
        if not any(s in _reachable_from(g, start) for level in chain for s in level):
            continue
        shares = _presence_shares(g, start, chain)
        replacements = []
        for index in range(len(chain) + 1):
            deeper = frozenset().union(*chain[index:])
            level = chain[index - 1] if index else frozenset()
            g_level = absent(g, deeper, start) if deeper else g
            if g_level is None or (
                level and not level & _reachable_from(g_level, start)
            ):
                continue
            label_choices = choices + ((symbol.name(), index),)
            modes_alive = alive(g_level)
            if not modes_alive:
                report.infeasible.append(_label(label_choices, -1, 1))
                continue
            replacements.append((label_choices, g_level, modes_alive))
            presence[label_choices] = (level, deeper)
            presence_share[label_choices] = shares[index]
        if len(replacements) >= 2:
            split[position] = replacements
    return split


def infer_partition(
    grammar: Grammar,
    constraints: list[Constraint | SoftValue],
    *,
    start_symbol: str = "<start>",
    max_classes: int | None = None,
    max_modes: int = 256,
    use_fold: bool = True,
    pairwise: bool = False,
    local_search: bool = False,
    count_weights: bool = False,
    use_repeated: bool = True,
    use_presence: bool = True,
    use_optional: bool = True,
    use_slots: bool = True,
    use_forms: bool = True,
    homogeneous: bool = False,
    tokens: bool = False,
    cases: bool = False,
    members: bool = False,
    use_lift: bool = True,
    use_families: bool = True,
    values: bool = False,
    trials: bool = True,
) -> tuple[list[InputClass], InferenceReport]:
    """Infer the classes of a specification (see the module docstring).

    With `trials=False` no class is drawn here: every class that folding leaves alive is
    returned unproven (`InputClass.proven`), and the sampler finds out with the class's own
    outputs which of them have members. On the large binary formats the trial draws took
    most of the inference (10 of 13 seconds on PNG) and dropped one class in ten
    specifications.

    With `use_fold=False` (an ablation) modes are not partially evaluated: every mode stays
    alive in every structure, plans are made from the unfolded modes, and only the final
    trials decide feasibility.

    With `homogeneous=True` a repeated choice that does not derive itself is split by
    homogeneity instead of by its first occurrence: one class per alternative that every
    occurrence takes, built from the grammar specialized to it, and one class for the rest
    (no occurrence, or occurrences that mix alternatives). Inside such a class the choices
    below the fixed alternative are categories of the input, and so are the small literal
    enumerations there (`_enumerations_below`), and a choice is judged over the first
    repetition that holds it (`_site`). With `tokens=True` a repeated choice between lexical
    tokens (`_tokens`) is split in a structure only after its structural ones, and only the
    lexical ones are held back by the half-budget rule for repeated choices below.

    With `pairwise=True` a category whose product with the earlier categories exceeds
    the budget is not left unsplit: the classes are chosen so that each pair of its choices
    with the choices of an earlier category occurs in some class, within the budget where
    possible (`_pairwise_selection`). With `local_search=True` the trials of a class
    with residual fields use the local search of `resolvers/local.py`, and with
    `count_weights=True` they build fields of constrained length as `counting.py` describes.

    With `use_presence=True` the deepest level of nesting an input reaches is a category
    (`presence_chains`), split with the outermost structural choices. With `use_optional=True`
    an optional part of a split repeated choice's first occurrence is absent or present in a
    class, and an enumeration it holds once takes each of its values (`_optional_parts`), once
    no other category is left. With `use_slots=True` the richest level of structure that
    parallel slots hold is a category too (`slot_chains`), split as a presence category, and
    with `use_forms=True` whether an input takes a marked form that every level of a presence
    chain offers (`form_chains`), split after them.

    With `max_classes=None` the class budget is `DEFAULT_MAX_CLASSES`, raised to the class
    count of the largest category. With `cases=True` folding also decides a subexpression over
    fields with a few literal values case by case (`fold.literal_values`). With `members=True`
    a membership that folding leaves plain in a structure splits into one mode per value there,
    while the budget holds them.

    With `use_lift=True` constraints that enumerate one field's values are first moved into the
    field's rule (`lift.py`), so a choice infers the same classes however it is written.

    With `values=True` a choice that selects a value of the input rather than a structure (a
    width, a count or a spelling, `value_choices`) ranks with the literal enumerations, after the
    structural choices, unless a constraint ties it to a field outside it.

    With `use_families=True` a family of choices in numbered sibling copies (`families`) is a
    category of the input, as a homogeneous repeated choice is: one class per alternative that
    every member present takes, built from the grammar with every member specialized to it,
    and one class whose members mix alternatives (a requirement). It ranks with the outermost
    choices, as presence categories do, and its members are not split one by one.
    """
    from fandango.evolution.algorithm.tablao.sampler import breadth_first

    started = time.perf_counter()
    start = NonTerminal(start_symbol)
    report = InferenceReport()
    if use_lift:
        grammar, constraints, report.lifted_symbols = lift(grammar, constraints)
    repair_check = RepairCheck(grammar, constraints)
    present = frozenset(
        {start} | {s for s, n in _min_occurrences(grammar, start).items() if n >= 1}
    )
    modes = ConstraintAnalyzer(
        constraints, max_modes=max_modes, normalize=True, present=present
    ).detect_modes()
    report.constraint_modes = len(modes)
    if max_classes is None:
        max_classes = max(
            DEFAULT_MAX_CLASSES, _largest_category(grammar, start, use_repeated)
        )
    report.budget = max_classes

    # A structure = (choices, grammar, alive modes): the modes that do not fold to False there.
    Alive = list[tuple[int, Mode, Mode]]  # (mode index, mode, folded mode)

    def alive(g: Grammar) -> Alive:
        if not use_fold:
            return [(index, mode, mode) for index, mode in enumerate(modes)]
        folded = [
            (index, mode, fold_mode(mode, g, start, cases))
            for index, mode in enumerate(modes)
        ]
        report.candidates_tried += len(folded)
        return _distinct(
            [(i, mode, f) for i, mode, f in folded if f is not None],
            _graph(g).names(start),
        )

    def weight(modes_alive: Alive) -> int:
        return len(modes_alive)

    root = alive(grammar)
    if not root:
        raise FandangoFailedError(
            "The constraints of this specification cannot be satisfied"
        )
    derived = _derived_fields(grammar, root)
    structures: list[tuple[tuple[Choice, ...], Grammar, Alive]] = [((), grammar, root)]
    # Split one symbol at a time in EVERY structure where it is splittable (or in none), so the
    # partition stays a product rather than refining a few cells.
    order = {symbol: index for index, symbol in enumerate(grammar.rules)}
    # The enumerations the constraints test in their cases rank with the structural choices.
    tested = _case_tests(constraints)
    # The choices that select a value, not a structure, rank with the enumerations.
    value_symbols = (
        frozenset(value_choices(grammar, constraints, start)) if values else frozenset()
    )
    report.value_symbols = sorted(symbol.name() for symbol in value_symbols)
    settled: set[NonTerminal] = set()
    # Repeated choices split: name -> alternatives, and the natural share of each class.
    repeated: dict[str, int] = {}
    shares: dict[str, list[float]] = {}
    # The same per structure (its choices and the symbol), where a structure's grammar keeps
    # only some of the alternatives (a presence class without the deeper containers), and the
    # alternatives there, which the membership test of its classes reads.
    repeated_at: dict[tuple[tuple[Choice, ...], str], int] = {}
    shares_at: dict[tuple[tuple[Choice, ...], str], list[float]] = {}
    alternatives_at: dict[tuple[tuple[Choice, ...], str], list[Node]] = {}
    split_repeated: list[NonTerminal] = []
    kept: dict[
        tuple[Choice, ...], frozenset[Any]
    ] = {}  # rest class choices -> alternatives kept
    # The rest class of a pairwise selection (its choices up to and including the rest) -> the
    # number of alternatives it holds.
    rest_size: dict[tuple[Choice, ...], int] = {}
    # A structure's grammar never changes, so its candidates and depths are found once. An
    # entry keeps its grammar, whose id a later grammar could otherwise reuse.
    found: dict[tuple[int, str], tuple[Grammar, list[NonTerminal]]] = {}
    depths: dict[int, tuple[Grammar, dict[NonTerminal, int]]] = {}
    # Presence categories: a pseudo-symbol per chain of levels; for each class, its level and
    # the deeper levels' containers, and its natural share.
    nesting = presence_chains(grammar, start) if use_presence else []
    chains = {
        NonTerminal(f"<presence{index}>"): chain for index, chain in enumerate(nesting)
    }
    chains.update(
        {
            NonTerminal(f"<slots{index}>"): chain
            for index, chain in enumerate(
                slot_chains(grammar, start) if use_slots else []
            )
        }
    )
    # Existential categories split after the levels: a value's form, not the input's
    # structure.
    forms = {
        NonTerminal(f"<forms{index}>"): chain
        for index, chain in enumerate(
            form_chains(grammar, start, nesting) if use_forms else []
        )
    }
    chains.update(forms)
    presence: dict[tuple[Choice, ...], tuple[frozenset[Any], frozenset[Any]]] = {}
    presence_share: dict[tuple[Choice, ...], float] = {}
    # Family categories (`use_families=True`): a pseudo-symbol per family, whose members are
    # its category's only, never split one by one; each mixed class's members and their
    # alternatives (`_requirement`), and each class's natural share.
    family_of = {
        NonTerminal(f"<family{index}>"): members
        for index, members in enumerate(
            families(grammar, start) if use_families else []
        )
    }
    for members_found in family_of.values():
        settled.update(members_found)
    family_names: set[str] = set()
    mixtures: dict[tuple[Choice, ...], tuple[Any, ...]] = {}
    family_share: dict[tuple[Choice, ...], float] = {}

    def symbols_of(find: Any, g: Grammar) -> list[NonTerminal]:
        key = (id(g), find.__name__)
        if key not in found or found[key][0] is not g:
            found[key] = (g, find(g, start))
        return found[key][1]

    def depth_of(g: Grammar) -> dict[NonTerminal, int]:
        if id(g) not in depths or depths[id(g)][0] is not g:
            depths[id(g)] = (g, _depths(g, start))
        return depths[id(g)][1]

    # Homogeneous repeated choices split so far (`homogeneous=True`).
    uniform: dict[str, NonTerminal | None] = {}  # name -> its site (`_site`)
    sites: dict[NonTerminal, NonTerminal | None] = {}
    repetitions: list[NonTerminal] | None = None
    lexical = _tokens(grammar) if tokens else set()

    def repeated_of(g: Grammar, s: NonTerminal) -> list[NonTerminal]:
        # `repeated_symbols`, and inside a homogeneous class the small literal enumerations
        # below the fixed choices.
        choices = _repeated_choices(g, s, lambda _alternative: True)
        found_symbols = [
            symbol
            for symbol in choices
            if any(
                _holds_nonterminal(a)
                for a in cast(Alternative, g.rules[symbol]).alternatives
            )
        ]
        fixed = [
            NonTerminal(name)
            for name in uniform
            if NonTerminal(name) in g.rules
            and not isinstance(g.rules[NonTerminal(name)], Alternative)
        ]
        if not fixed:
            return found_symbols
        extra = [
            e for e in _enumerations_below(g, choices, fixed) if e not in found_symbols
        ]
        return found_symbols + extra

    repeated_of.__name__ = "repeated_of"
    # Per grammar: the symbols each repeated candidate derives, and whether it derives itself.
    below: dict[
        int, tuple[Grammar, dict[NonTerminal, tuple[set[Any], bool]], dict[Any, Any]]
    ] = {}

    def dominated(g: Grammar) -> set[NonTerminal]:
        """The repeated choices of `g` that another one still unsplit there derives (a
        value's subtype inside a nested document's elements): outermost first within each
        structure too, so such a choice is part of that choice's alternatives, not yet a
        category of the input (`homogeneous=True`). With `tokens=True`, also the lexical
        choices of a structure that still has a structural one."""
        if not (homogeneous or tokens):
            return set()
        if id(g) not in below or below[id(g)][0] is not g:
            below[id(g)] = (g, {}, {})
        reach, known = below[id(g)][1], below[id(g)][2]
        # The answer changes only when a symbol is settled or a repeated one split.
        state = (len(settled), len(split_repeated))
        if state in known:
            answer: set[NonTerminal] = known[state]
            return answer

        def info(s: NonTerminal) -> tuple[set[Any], bool]:
            if s not in reach:
                reach[s] = (_reachable_from(g, s) - {s}, _derives_itself(g, s))
            return reach[s]

        nested = _nested(g, depth_of(g), split_repeated)
        candidates_g = [
            s
            for s in symbols_of(repeated_of, g)
            if s not in settled and s not in nested
        ]
        inner = (
            set().union(*(info(s)[0] for s in candidates_g if not info(s)[1]))
            if homogeneous
            else set()
        )
        if any(s not in lexical and s not in inner for s in candidates_g):
            # Lexical choices last within each structure (`tokens=True`): blank or comment
            # lines wait for the values, JSON's top-level string has no other choice.
            inner |= lexical
        known[state] = inner
        return inner

    def propagated(g: Grammar) -> tuple[Grammar, Alive]:
        """`g` and its alive modes, with the choices between literals that every alive mode
        fixes (`_decided`) specialized as well, until none is left, so that folding decides
        what they imply (a stored entry's descriptor carries its signature)."""
        modes_alive = alive(g)
        for _ in range(len(g.rules)):
            decided = None
            for _i, _m, folded in modes_alive:
                found = _decided(g, folded).items()
                decided = set(found) if decided is None else decided & set(found)
            if not decided:
                break
            rules = copied_rules(g.rules)
            for symbol, index in decided:
                rules[symbol] = cast(Alternative, rules[symbol]).alternatives[index]
            g = _copy(g, rules)
            modes_alive = alive(g)
        return g, modes_alive

    def mixable(g: Grammar, members: list[NonTerminal]) -> bool:
        """Whether the members of a family in `g` can mix alternatives: a member in every
        input can take two of them, as folding decides with it alone specialized. Its copies
        are alike, and folding cannot decide a member that may be absent."""
        least = _min_occurrences(g, start)
        always = next((m for m in members if least.get(m, 0.0) >= 1.0), None)
        if always is None or not isinstance(g.rules.get(always), Alternative):
            return True
        options = cast(Alternative, g.rules[always]).alternatives
        return (
            sum(
                bool(propagated(specialize(g, always, i))[1])
                for i in range(len(options))
            )
            > 1
        )

    def family_split(
        symbol: NonTerminal, members: list[NonTerminal], total: int
    ) -> dict[int, list[Any]] | None:
        """The classes of a family category in each structure that holds it, or None (blocked,
        reported). A structure holds it where its members are still choices and one of them
        is in every input (an input without one would be in every class). A mixed class needs
        two members that can mix alternatives (`mixable`), and a class must keep the mixed
        classes of the earlier families mixable."""
        targets: dict[int, list[NonTerminal]] = {}
        for position, (_c, g, _a) in enumerate(structures):
            most, least = _occurrences(g, start), _min_occurrences(g, start)
            present = [
                m
                for m in members
                if isinstance(g.rules.get(m), Alternative) and most.get(m, 0.0) > 0.0
            ]
            if present and any(least.get(m, 0.0) >= 1.0 for m in present):
                targets[position] = present
        options = cast(Alternative, grammar.rules[members[0]]).alternatives
        bound = total + sum(
            (len(options) - (len(present) < 2)) * weight(structures[p][2])
            for p, present in targets.items()
        )
        if not targets or bound > max_classes * _PRUNE_SLACK:
            report.blocked_symbols.append(symbol.name())
            return None
        texts = [_literal_text(a) for a in options]
        if not (None not in texts and len(set(texts)) == len(texts)):
            position, present = next(iter(targets.items()))
            g = structures[position][1]
            if _ambiguous(
                [specialize(g, present[0], i) for i in range(len(options))], present[0]
            ):
                report.ambiguous_symbols.append(symbol.name())
                return None
        split: dict[int, list[Any]] = {}
        for position, present in targets.items():
            choices, g, modes_alive = structures[position]
            earlier = [
                [NonTerminal(name) for name, _a in mixtures[choices[: at + 1]]]
                for at in range(len(choices))
                if choices[: at + 1] in mixtures
            ]
            replacements, feasible = [], []
            for index in range(len(options)):
                label_choices = choices + ((symbol.name(), index),)
                g_index, index_alive = propagated(_specialize_all(g, present, index))
                if index_alive and all(mixable(g_index, mixed) for mixed in earlier):
                    replacements.append((label_choices, g_index, index_alive))
                    feasible.append(index)
                else:
                    report.infeasible.append(_label(label_choices, -1, 1))
            label_choices = choices + ((symbol.name(), len(options)),)
            if len(present) > 1 and (len(feasible) > 1 or mixable(g, present)):
                replacements.append((label_choices, g, modes_alive))
                mixtures[label_choices] = tuple(
                    (m.name(), cast(Alternative, g.rules[m]).alternatives)
                    for m in present
                )
            elif len(present) > 1:
                report.infeasible.append(_label(label_choices, -1, 1))
            split[position] = replacements
        new_total = total + sum(
            sum(weight(a) for _c, _g, a in replacements) - weight(structures[p][2])
            for p, replacements in split.items()
        )
        if new_total > max_classes or any(not r for r in split.values()):
            report.blocked_symbols.append(symbol.name())
            return None
        # The fuzzer's shares of the family's classes, from the first structure with each set
        # of members present (the entry count), as for the shares of a repeated choice.
        shared: dict[tuple[NonTerminal, ...], list[float]] = {}
        for position, replacements in split.items():
            held_members = tuple(targets[position])
            if held_members not in shared:
                g = structures[position][1]
                shared[held_members] = _family_shares(
                    g,
                    start,
                    tuple(
                        (m.name(), cast(Alternative, g.rules[m]).alternatives)
                        for m in held_members
                    ),
                )
            for label_choices, _g, _a in replacements:
                family_share[label_choices] = shared[held_members][label_choices[-1][1]]
        return split

    while True:
        total = sum(weight(a) for _c, _g, a in structures)
        for find in (
            (splittable_symbols, repeated_of) if use_repeated else (splittable_symbols,)
        ):
            candidates: dict[NonTerminal, tuple[Any, ...]] = {}
            for _choices, g, _a in structures:
                depth = depth_of(g)
                nested = (
                    _nested(g, depth, split_repeated) if find is repeated_of else set()
                )
                if find is repeated_of:
                    nested = nested | dominated(g)
                for symbol in symbols_of(find, g):
                    if (
                        symbol not in settled
                        and symbol not in nested
                        and not (
                            symbol in derived
                            and derived[symbol] <= set(report.split_symbols)
                        )
                    ):
                        key = _split_priority(
                            g, symbol, depth[symbol], order, tested, value_symbols
                        )
                        candidates[symbol] = min(candidates.get(symbol, key), key)
            if find is splittable_symbols:
                # A presence category is a property of the whole input: it ranks with the
                # outermost structural choices, before the choices inside the levels.
                for pseudo, chain in chains.items():
                    if pseudo not in settled:
                        candidates[pseudo] = (
                            0,
                            0,
                            math.inf if pseudo in forms else len(chain) + 1,
                            -1,
                        )
                # So does a family category, a property of every copy; a family whose members
                # the split choices derive (method fields, set by the data) is none.
                split_names = set(report.split_symbols) | family_names
                for pseudo, members_found in family_of.items():
                    if pseudo in settled or all(
                        m in derived and derived[m] <= split_names
                        for m in members_found
                    ):
                        continue
                    options = cast(
                        Alternative, grammar.rules[members_found[0]]
                    ).alternatives
                    candidates[pseudo] = (
                        (1, len(options) + 1, 0, -1)
                        if all(_is_literal(a) for a in options)
                        or members_found[0] in value_symbols
                        else (0, 0, len(options) + 1, -1)
                    )
            if candidates:
                break
        if not candidates:
            break
        is_repeated = find is repeated_of
        symbol = min(candidates, key=candidates.__getitem__)
        settled.add(symbol)
        if symbol in chains:
            # Each structure that derives a container gains at least one class.
            targets = [
                p
                for p, (_c, g, _a) in enumerate(structures)
                if any(
                    s in _reachable_from(g, start)
                    for level in chains[symbol]
                    for s in level
                )
            ]
            if total + sum(weight(structures[p][2]) for p in targets) > max_classes:
                report.blocked_symbols.append(symbol.name())
                continue
            split = _presence_split(
                structures,
                chains[symbol],
                symbol,
                start,
                alive,
                report,
                presence,
                presence_share,
            )
            new_total = total + sum(
                sum(weight(a) for _c, _g, a in replacements) - weight(structures[p][2])
                for p, replacements in split.items()
            )
            if not split or new_total > max_classes:
                report.blocked_symbols.append(symbol.name())
                continue
            report.split_symbols.append(symbol.name())
            report.presence_symbols.append(
                "|".join(
                    ",".join(sorted(s.name() for s in level))
                    for level in chains[symbol]
                )
            )
            rebuilt = []
            for position, structure in enumerate(structures):
                rebuilt.extend(split.get(position, [structure]))
            structures = rebuilt
            continue
        if symbol in family_of:
            family = family_split(symbol, family_of[symbol], total)
            if family is None:
                continue
            split = family
            report.split_symbols.append(symbol.name())
            report.family_symbols.append(",".join(m.name() for m in family_of[symbol]))
            family_names.update(m.name() for m in family_of[symbol])
            rebuilt = []
            for position, structure in enumerate(structures):
                rebuilt.extend(split.get(position, [structure]))
            structures = rebuilt
            continue
        targets = [
            position
            for position, (_c, g, _a) in enumerate(structures)
            if symbol in symbols_of(find, g)
            and not (is_repeated and symbol in _nested(g, depth_of(g), split_repeated))
        ]
        # A homogeneous split needs a choice that does not derive itself: under recursion no
        # input takes one alternative at every occurrence except by not recursing.
        is_uniform = (
            is_repeated
            and homogeneous
            and not _derives_itself(structures[targets[0]][1], symbol)
        )
        if is_uniform and symbol not in sites:
            if repetitions is None:
                repetitions = _repetition_sites(grammar, start)
            sites[symbol] = _site(grammar, start, symbol, repetitions)
        site = sites.get(symbol) if is_uniform else None
        if is_repeated:
            targets = [p for p in targets if symbol not in dominated(structures[p][1])]
            if not targets:
                continue
        # The half-budget rule below holds back every repeated choice, or with `tokens` only
        # the lexical ones.
        held = is_repeated and (not tokens or symbol in lexical)
        # A split adds one class per alternative but the first, or, of a repeated choice, one
        # per alternative (the rest class is the last).
        bound = total + sum(
            (
                len(cast(Alternative, structures[p][1].rules[symbol]).alternatives)
                - (0 if is_repeated else 1)
            )
            * weight(structures[p][2])
            for p in targets
        )
        # The modes of the alternatives may be fewer than those of the whole structure, where
        # an alternative lacks the fields that tell some of them apart (the kinds of an AR
        # archive, each with a padding rule of its own).
        separates = False
        if (
            not is_repeated
            and bound > max_classes
            and any(weight(structures[p][2]) > 1 for p in targets)
        ):
            finer = total + sum(
                sum(
                    len(_distinct(a, _graph(specialize(g, symbol, i)).names(start)))
                    for i in range(len(cast(Alternative, g.rules[symbol]).alternatives))
                )
                - weight(a)
                for _c, g, a in (structures[p] for p in targets)
            )
            separates = finer <= max_classes
            if separates or total > max_classes:
                bound = finer
        if bound > max_classes * _PRUNE_SLACK and not (
            sum(
                len(cast(Alternative, structures[p][1].rules[symbol]).alternatives)
                for p in targets
            )
            <= _SPECIALIZATIONS_PER_CLASS * max_classes
            and (
                pairwise
                or any(symbol in _read_symbols(structures[p][2]) for p in targets)
            )
        ):
            report.blocked_symbols.append(symbol.name())
            continue
        if held and total > max_classes // 2 and bound > max_classes:
            # No room for it whole, and too little for a pairwise selection (below).
            report.blocked_symbols.append(symbol.name())
            continue
        if (
            not is_repeated
            and bound > max_classes * _PRUNE_SLACK
            and total + sum(weight(structures[p][2]) for p in targets) > max_classes
            and not any(symbol in _read_symbols(structures[p][2]) for p in targets)
        ):
            # Beyond the pruning slack, a pairwise selection needs a class of a chosen
            # alternative and one of the rest in every structure, which the budget cannot hold
            # either, and folding cannot prune a split that no alive mode reads: blocked
            # before its specializations are built (an entry count, once the entries'
            # families fill the budget).
            report.blocked_symbols.append(symbol.name())
            continue
        if (
            is_repeated
            and homogeneous
            and bound > max_classes
            and total + min(weight(structures[p][2]) for p in targets) > max_classes
        ):
            # A pairwise selection would fit the rest classes alone, which refines nothing.
            report.blocked_symbols.append(symbol.name())
            continue
        if is_repeated:
            shares[symbol.name()], present_share = _repeated_shares(
                structures[targets[0]][1], start, symbol, is_uniform, site
            )
            if present_share < _PRESENT_MIN:
                report.blocked_symbols.append(symbol.name())
                continue
        split = {}
        ambiguous = False
        for position in targets:
            choices, g, _a = structures[position]
            alternatives = cast(Alternative, g.rules[symbol]).alternatives
            specialized = [specialize(g, symbol, i) for i in range(len(alternatives))]
            texts = [_literal_text(a) for a in alternatives]
            distinct_literals = None not in texts and len(set(texts)) == len(texts)
            if (
                not distinct_literals
                and _ambiguous(specialized, symbol)
                # Only where the split fits the budget because it separates the modes is it
                # worth asking for more than the grammar.
                and (
                    not separates
                    or _ambiguous_inputs(
                        specialized, start, constraints, alive, local_search
                    )
                )
            ):
                ambiguous = True
                break
            replacements = []
            for index, g_index in enumerate(specialized):
                label_choices = choices + ((symbol.name(), index),)
                # A specialization that cannot derive its presence class's level is empty (a
                # first-occurrence class of a repeated choice keeps the structure's grammar).
                kept_grammar = g if is_repeated and not is_uniform else g_index
                modes_alive = (
                    alive(g_index)
                    if all(
                        not level or level & _reachable_from(kept_grammar, start)
                        for level, _deeper in (
                            presence[choices[: at + 1]]
                            for at in range(len(choices))
                            if choices[: at + 1] in presence
                        )
                    )
                    else []
                )
                if is_repeated and not is_uniform and modes_alive:
                    # A class of a repeated choice fixes the first occurrence only: it keeps the
                    # structure's grammar, and its membership test gives the producer the rest.
                    replacements.append((label_choices, g, structures[position][2]))
                elif modes_alive and not (
                    is_uniform and not _recognized(g_index, symbol, alternatives, index)
                ):
                    replacements.append((label_choices, g_index, modes_alive))
                else:
                    report.infeasible.append(_label(label_choices, -1, 1))
            if is_repeated:
                replacements.append(
                    (
                        choices + ((symbol.name(), len(alternatives)),),
                        g,
                        structures[position][2],
                    )
                )
                repeated[symbol.name()] = len(alternatives)
                repeated_at[(choices, symbol.name())] = len(alternatives)
                alternatives_at[(choices, symbol.name())] = alternatives
                first = cast(
                    Alternative, structures[targets[0]][1].rules[symbol]
                ).alternatives
                # A structure with other alternatives has shares of its own, of the same classes
                # (every occurrence, inside the site, of a homogeneous choice).
                shares_at[(choices, symbol.name())] = (
                    shares[symbol.name()]
                    if len(first) == len(alternatives)
                    else _repeated_shares(g, start, symbol, is_uniform, site)[0]
                )
            split[position] = replacements
        if ambiguous:
            report.ambiguous_symbols.append(symbol.name())
            continue
        new_total = total + sum(
            sum(weight(a) for _c, _g, a in replacements) - weight(structures[p][2])
            for p, replacements in split.items()
        )
        # A repeated choice is selected pairwise only into a partition that leaves room: in one
        # that the budget's half already fills, a selection would replace classes, not refine
        # them.
        if (
            pairwise
            and new_total > max_classes
            and all(split.values())
            and not (held and total > max_classes // 2)
        ):
            others = total - sum(weight(structures[p][2]) for p in split)
            # A repeated choice's rest class already holds the alternatives left out.
            rest = {p: 0 if is_repeated else weight(structures[p][2]) for p in split}
            mandatory = {p: len(r) - 1 for p, r in split.items()} if is_repeated else {}
            # Ties in the order of the choices' specification text, not their written order.
            canonical = {
                (p, i): (
                    _choice_text(grammar, r[0][-1]),
                    *(_choice_text(grammar, c) for c in structures[p][0]),
                )
                for p, replacements in split.items()
                for i, r in enumerate(replacements)
            }
            selection = _pairwise_selection(
                {p: structures[p][0] for p in split},
                split,
                max_classes - others,
                weight,
                rest,
                mandatory,
                canonical,
            )
            if selection is not None:
                selected, uncovered = selection
                if not is_repeated:
                    for position, replacements in selected.items():
                        # The choices left out, together: inputs that take one of them are
                        # in no other class.
                        out = [
                            r
                            for r in split[position]
                            if all(r is not chosen for chosen in replacements)
                        ]
                        if len(out) == 1:
                            replacements.append(out[0])
                        elif out:
                            choices, g, _a = structures[position]
                            indices = [c[-1][1] for c, _g, _a in out]
                            g_rest = restrict(g, symbol, indices)
                            label_choices = choices + (
                                (
                                    symbol.name(),
                                    len(
                                        cast(Alternative, g.rules[symbol]).alternatives
                                    ),
                                ),
                            )
                            rest_alive = alive(g_rest)
                            if rest_alive:
                                replacements.append((label_choices, g_rest, rest_alive))
                                rest_size[label_choices] = len(indices)
                split = selected
                report.pairwise_symbols.append(symbol.name())
                report.uncovered_pairs += uncovered
                new_total = others + sum(
                    weight(a)
                    for replacements in split.values()
                    for _c, _g, a in replacements
                )
        if (
            new_total > max_classes
            or any(not r for r in split.values())
            or (
                is_repeated and homogeneous and all(len(r) == 1 for r in split.values())
            )
        ):
            # A homogeneous split that leaves each structure only its rest class (its other
            # classes cannot hold, or did not fit) refines nothing.
            report.blocked_symbols.append(symbol.name())
            continue
        report.split_symbols.append(symbol.name())
        if is_repeated:
            report.repeated_symbols.append(symbol.name())
            split_repeated.append(symbol)
            if is_uniform:
                uniform[symbol.name()] = site
        if is_repeated:
            # The alternatives that kept a class of their own (pairwise selection may leave some
            # out), for the rest class of each structure.
            for position, replacements in split.items():
                offered = repeated_at[(replacements[0][0][:-1], symbol.name())]
                own = frozenset(
                    c[-1][1] for c, _g, _a in replacements if c[-1][1] < offered
                )
                for c, _g, _a in replacements:
                    if c[-1][1] == offered:
                        kept[c] = own
                # The rest class is empty where every input holds the choice and each of its
                # alternatives has a class (TAR's members, one or more per archive): its trials
                # could only fail, at the cost of every draw. A homogeneous choice's rest holds
                # the inputs whose occurrences mix alternatives, which is not empty.
                if (
                    not is_uniform
                    and len(own) == offered
                    and _min_occurrences(structures[position][1], start).get(symbol, 0)
                    >= 1
                ):
                    split[position] = [r for r in replacements if r[0][-1][1] < offered]
        rebuilt = []
        for position, structure in enumerate(structures):
            rebuilt.extend(split.get(position, [structure]))
        structures = rebuilt

    # Parts of the first occurrences while they fit the budget: optional parts before
    # enumerations (structure before values, as `_split_priority`), each the fewest new classes
    # first, outermost first among equals.
    parts: dict[tuple[Choice, ...], tuple[str, NonTerminal, object, int]] = {}
    part_share: dict[tuple[Choice, ...], float] = {}
    settled_parts: set[NonTerminal] = set()
    while use_optional and use_repeated:
        found_parts: dict[NonTerminal, tuple[int, int, int]] = {}
        owners: dict[int, list[Any]] = {}
        for position, (choices, g, _a) in enumerate(structures):
            # A homogeneous choice's class already fixes every occurrence, and the choices
            # inside it are categories of their own.
            owned = [
                (name, index)
                for at, (name, index) in enumerate(choices)
                if name in repeated
                and name not in uniform
                and index < repeated_at[(choices[:at], name)]
            ]
            if not owned:
                continue
            name, index = owned[-1]
            alternative = cast(Alternative, g.rules[NonTerminal(name)]).alternatives[
                index
            ]
            for part, kind in _optional_parts(g, alternative):
                if part in settled_parts or any(c[0] == part.name() for c in choices):
                    continue
                rank, cost, outer = found_parts.get(part, (0, 0, 1 << 30))
                found_parts[part] = (
                    max(rank, int(isinstance(kind, tuple))),
                    cost + (_part_values(kind) - 1) * weight(_a),
                    min(outer, depth_of(g)[part]),
                )
                owners.setdefault(position, []).append((part, kind, name, index))
        if not found_parts:
            break
        part = min(found_parts, key=lambda p: (*found_parts[p], order.get(p, 0)))
        settled_parts.add(part)
        chosen = {
            p: next(o for o in owned if o[0] == part)
            for p, owned in owners.items()
            if any(o[0] == part for o in owned)
        }
        total = sum(weight(a) for _c, _g, a in structures)
        if total + found_parts[part][1] > max_classes:
            report.blocked_symbols.append(part.name())
            continue
        report.split_symbols.append(part.name())
        rebuilt = []
        for position, structure in enumerate(structures):
            if position not in chosen:
                rebuilt.append(structure)
                continue
            choices, g, modes_alive = structure
            _part, kind, name, index = chosen[position]
            value_shares = _part_shares(g, NonTerminal(name), index, part, kind)
            for value, value_share in enumerate(value_shares):
                label_choices = choices + ((part.name(), value),)
                parts[label_choices] = (name, part, kind, value)
                part_share[label_choices] = value_share
                rebuilt.append((label_choices, g, modes_alive))
        structures = rebuilt

    if members and use_fold:
        # A membership that a structure's folding leaves plain (BMP's `bytes(<rgb_masks>) in
        # [MASKS_565, MASKS_555]` once its compression and bit count are literals) is a
        # category of that structure only: it splits there into one mode per value, as the
        # memberships of the unfolded constraints do (`ConstraintAnalyzer(normalize=True)`),
        # after the structural splits, in the structures a round visits first, while the
        # budget holds them.
        total = sum(weight(a) for _c, _g, a in structures)
        for position in breadth_first([c for c, _g, _a in structures]):
            choices, g, modes_alive = structures[position]
            occurring = {start} | {
                s for s, n in _min_occurrences(g, start).items() if n >= 1
            }
            grown: Alive = []
            for index, mode, folded in modes_alive:
                membership = _membership(folded, occurring)
                if membership is None or total + len(membership[1]) - 1 > max_classes:
                    grown.append((index, mode, folded))
                    continue
                at, tests = membership
                total += len(tests) - 1
                for part in tests:
                    text = part.format_as_spec()
                    sub = Mode(
                        constraints=mode.constraints + (part,),
                        soft=mode.soft,
                        nonterminals=mode.nonterminals,
                        signature=mode.signature + (text,),
                    )
                    sub_folded = Mode(
                        constraints=folded.constraints[:at]
                        + (part,)
                        + folded.constraints[at + 1 :],
                        soft=folded.soft,
                        nonterminals=folded.nonterminals,
                        signature=folded.signature + (text,),
                    )
                    modes.append(sub)
                    grown.append((len(modes) - 1, sub, sub_folded))
                report.member_modes += len(tests) - 1
            structures[position] = (choices, g, grown)

    # Constructive trials for the final classes only.
    classes: list[InputClass] = []
    for choices, g, modes_alive in structures:
        plans = Planner(g).create_plans([f for _i, _m, f in modes_alive])
        accepted: list[tuple[int, Mode, list[DerivationTree], int]] = []
        known: dict[tuple[int, int], bool] = {}  # see `_satisfies`
        requirements = tuple(
            (
                name,
                index,
                repeated_at[(choices[:position], name)],
                kept.get(choices[: position + 1], frozenset()),
            )
            for position, (name, index) in enumerate(choices)
            if name in repeated
        )
        requirement_shares = [
            shares_at[(choices[:position], name)]
            for position, (name, _index) in enumerate(choices)
            if name in repeated
        ]
        presences = tuple(
            Presence(g, start, *presence[choices[: position + 1]])
            for position in range(len(choices))
            if choices[: position + 1] in presence
        )
        class_parts = tuple(
            parts[choices[: position + 1]]
            for position in range(len(choices))
            if choices[: position + 1] in parts
        )
        class_mixtures = tuple(
            mixtures[choices[: position + 1]]
            for position in range(len(choices))
            if choices[: position + 1] in mixtures
        )
        # Each repeated choice's alternatives in the structure that split it.
        alternatives_of = {
            name: alternatives_at[(choices[:position], name)]
            for position, (name, _index) in enumerate(choices)
            if name in repeated
        }
        member = (
            _requirement(
                alternatives_of,
                requirements,
                uniform,
                presences,
                class_parts,
                class_mixtures,
            )
            if (requirements or presences or class_mixtures)
            else None
        )
        # The rest class also holds the inputs of the alternatives without a class of their own.
        share = math.prod(
            (
                shared[index]
                if index < k
                else shared[k]
                + sum(s for i, s in enumerate(shared[:k]) if i not in own)
                for (_name, index, k, own), shared in zip(
                    requirements, requirement_shares, strict=False
                )
            ),
            start=1.0,
        )
        # A rest class holds several alternatives' share of the fuzzer's inputs.
        share *= math.prod(
            rest_size.get(choices[: position + 1], 1)
            for position in range(len(choices))
        )
        share *= math.prod(
            presence_share.get(choices[: position + 1], 1.0)
            for position in range(len(choices))
        )
        share *= math.prod(
            part_share.get(choices[: position + 1], 1.0)
            for position in range(len(choices))
        )
        share *= math.prod(
            family_share.get(choices[: position + 1], 1.0)
            for position in range(len(choices))
        )
        shared_choices = frozenset(
            name
            for position, (name, _index) in enumerate(choices)
            if any(
                choices[: position + 1] in found
                for found in (presence_share, part_share, family_share)
            )
        )
        for (index, mode, _folded), plan in zip(modes_alive, plans, strict=False):
            producer = (
                Producer(
                    g,
                    plan,
                    start_symbol=start_symbol,
                    local_search=local_search,
                    count_weights=count_weights,
                    requirement=member,
                    search_steps=_PROBE_SEARCH_STEPS,
                    whole=grammar,
                )
                if trials
                else None
            )
            valid: list[DerivationTree] = []
            # One valid trial shows a class feasible; more are kept only to find the overlaps
            # between the modes of one structure.
            keep = _KEEP if len(modes_alive) > 1 else 1
            failed = drawn = unmet = 0
            for draw in range(
                (_RESIDUAL_TRIALS if plan.residual_fields else _TRIALS)
                if producer is not None
                else 0
            ):
                report.trial_draws += 1
                drawn += 1
                # A class whose first draws all fail to build (a derived value its grammar
                # cannot hold) is not drawn further.
                assert producer is not None  # without one there are no draws
                try:
                    tree = producer.produce_one()
                except Exception:
                    failed += 1
                    if failed == draw + 1 >= _FAILED_DRAWS:
                        break
                    continue
                holds = _satisfies(mode, tree)
                if repair_check.broken(tree, holds):
                    failed += 1
                    if failed == draw + 1 >= repair_check.patience:
                        break
                    continue
                if holds and (member is None or member(tree)):
                    valid.append(tree)
                    if len(valid) >= keep:
                        break
                elif (
                    plan.residual_fields
                    and not valid
                    and drawn - failed >= _UNPROVEN_DRAWS
                ):
                    break
                elif class_mixtures and getattr(tree, "unsolved", False):
                    # The producer mixes a family's members itself (`Producer._mix`), so a
                    # mixed class whose first draws all miss the mix cannot hold one.
                    unmet += 1
                    if unmet == draw + 1 >= _FAILED_DRAWS:
                        break
            label = _label(choices, index, len(modes))
            # A class with residual fields whose draws were built but missed its mode stays: its
            # mode folds alive here, and the residual search can succeed in a few percent of the
            # draws only (TGA's run-length streams, which a helper function checks), so a few
            # draws drop feasible classes by chance. The sampler retires it if it yields no
            # valid input (`InputClass.proven`).
            unproven = not valid and (
                producer is None or (bool(plan.residual_fields) and failed < drawn)
            )
            if not valid and not unproven:
                report.infeasible.append(label + " (no valid trial)")
                continue
            if unproven:
                report.unproven.append(label)
            # A class is its structure's inputs that satisfy its mode and no earlier mode of the
            # same structure (first match), so the classes partition the structure's inputs
            # whether or not the modes overlap. Overlaps seen on the trial outputs are reported.
            for earlier_index, earlier_mode, earlier_valid, _position in accepted:
                forward = sum(_satisfies(earlier_mode, tree, known) for tree in valid)
                backward = sum(_satisfies(mode, tree, known) for tree in earlier_valid)
                if forward or backward:
                    pair = f"{_label(choices, earlier_index, len(modes))}~{label}"
                    report.overlaps[pair] = forward + backward
            excluded = tuple(earlier_mode for _i, earlier_mode, _v, _p in accepted)
            earlier = tuple(position for _i, _m, _v, position in accepted)
            accepted.append((index, mode, valid, len(classes)))
            classes.append(
                InputClass(
                    label,
                    choices,
                    index,
                    mode,
                    g,
                    plan,
                    excluded,
                    earlier,
                    requirements,
                    member,
                    share,
                    shared_choices,
                    proven=bool(valid),
                )
            )
            report.classes.append(label)
    if not classes and repeated and use_repeated:
        # The repeated choices' classes are all infeasible here: infer without them.
        classes, report = infer_partition(
            grammar,
            constraints,
            start_symbol=start_symbol,
            max_classes=max_classes,
            max_modes=max_modes,
            use_fold=use_fold,
            pairwise=pairwise,
            local_search=local_search,
            count_weights=count_weights,
            use_repeated=False,
            use_presence=use_presence,
            use_optional=use_optional,
            use_slots=use_slots,
            use_forms=use_forms,
            homogeneous=homogeneous,
            tokens=tokens,
            cases=cases,
            members=members,
            use_lift=use_lift,
            use_families=use_families,
            values=values,
            trials=trials,
        )
        report.seconds = time.perf_counter() - started
        return classes, report
    if not classes:
        raise FandangoFailedError(
            ": ".join(
                [
                    "Tablao found no input that satisfies the constraints of this "
                    "specification",
                    *list(repair_check.problems.values())[:1],
                ]
            )
        )
    for warning in repair_check.warnings:
        LOGGER.warning(warning)
    for problem in repair_check.problems.values():
        LOGGER.warning(f"Tablao skips some inputs: {problem}")
    report.seconds = time.perf_counter() - started
    return classes, report
