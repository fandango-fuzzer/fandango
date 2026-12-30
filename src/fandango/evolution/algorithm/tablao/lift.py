"""
Lift constraints that enumerate one field's values into the field's grammar rule.

A choice can be written in the grammar (`<encoding> ::= b'\\x01\\x00' | b'\\x03\\x00'`) or as a
constraint over a wider rule (`<encoding> ::= <byte>{2}` with `where bytes(<encoding>) in
[b'\\x01\\x00', b'\\x03\\x00']`, or with an `or` of equalities). Both describe the same inputs,
so inference should find the same categories in both (category-partition testing takes its
categories from the input's domain, not from how a specification spells it). Without lifting,
the constraint form is a disjunction that multiplies the constraint modes (TGA's six
memberships give 384 DNF modes) while its grammar rule offers no category.

A hard constraint whose only nonterminal is one field `<x>` and that holds iff `f(<x>)` is one
of literal values v1, ..., vk (`f(<x>) in [...]`, `f(<x>) == v1 or ...`, f the identity,
`bytes` or `str`) is equivalent to restricting `<x>`'s rule to the literal alternatives of the
values it derives: Fandango quantifies a constraint over every `<x>` node, as the rule applies
to every `<x>` node. The constraint is then dropped. A constraint that indexes a dictionary of
constant keys with `f(<x>)` (`WIDTHS[bytes(<encoding>)]`) fails on any other value, so it also
restricts `<x>` to the keys; it is kept for what it says about the values. A rule that already
is a literal choice keeps its alternatives and their order, only those outside the values are
removed, so a specification that writes its choices in the grammar is left unchanged.

Likewise a choice between helper nonterminals that each derive one literal is the enumeration
of those literals (`_inline_literal_helpers`); the grammars that inputs are drawn from keep
the helpers (`with_helpers`).
"""

from __future__ import annotations

import ast
import copy
import itertools
import re
from collections.abc import Mapping
from typing import Any, cast

from fandango.constraints.constraint import Constraint
from fandango.constraints.soft import SoftValue
from fandango.evolution.algorithm.tablao.caches import FitnessCache
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.concatenation import Concatenation
from fandango.language.grammar.nodes.node import Node
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.repetition import Repetition
from fandango.language.grammar.nodes.terminal import TerminalNode
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.symbols.terminal import Terminal
from fandango.language.tree_value import TreeValueType

_FIELD = re.compile(r"<[\w\-]+>")
# The placeholder the i-th field is replaced by before the constraint's text is parsed.
_SUBJECT = "_tablao_field{}"


def _subject(node: ast.expr) -> str | None:
    """The placeholder if `node` is a field itself, `bytes(<x>)` or `str(<x>)`, else None."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ("bytes", "str")
        and len(node.args) == 1
        and not node.keywords
    ):
        node = node.args[0]
    if isinstance(node, ast.Name) and node.id.startswith(_SUBJECT[:-2]):
        return node.id
    return None


def _enumerated(node: ast.expr) -> list[Any] | None:
    """The literal values `node` restricts its one field to if it is a membership or an `or`
    of equalities and memberships, else None."""
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        parts: list[Any] = [_enumerated(value) for value in node.values]
        return None if any(p is None for p in parts) else [v for p in parts for v in p]
    if not (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and _subject(node.left) is not None
    ):
        return None
    operator, right = node.ops[0], node.comparators[0]
    if isinstance(operator, ast.Eq) and isinstance(right, ast.Constant):
        return [right.value]
    if (
        isinstance(operator, ast.In)
        and isinstance(right, (ast.List, ast.Tuple, ast.Set))
        and all(isinstance(e, ast.Constant) for e in right.elts)
    ):
        return [e.value for e in right.elts if isinstance(e, ast.Constant)]
    return None


def _lookup_keys(
    node: ast.expr, variables: dict[Any, Any]
) -> tuple[str, list[Any]] | None:
    """(placeholder, keys) of the first constant dictionary that `node` indexes with a field,
    or None."""
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Subscript) or _subject(sub.slice) is None:
            continue
        table = None
        if isinstance(sub.value, ast.Name):
            table = variables.get(sub.value.id)
        elif isinstance(sub.value, ast.Dict):
            try:
                table = ast.literal_eval(sub.value)
            except ValueError:
                table = None
        if isinstance(table, dict) and table:
            return cast(str, _subject(sub.slice)), list(table)
    return None


def _field_values(constraint: Constraint) -> tuple[NonTerminal, list[Any], bool] | None:
    """(field, values, whole) if `constraint` restricts one field to literal values; `whole`
    is whether the restriction is all it says (a membership, not a lookup)."""
    try:
        text = constraint.format_as_spec()
    except Exception:
        return None
    fields = sorted(set(_FIELD.findall(text)))
    if not fields or re.search(r">\s*\.", text):
        return (
            None  # no field, or a path (`<a>.<x>`) that selects some `<x>` nodes only
        )
    names = {_SUBJECT.format(i): field for i, field in enumerate(fields)}
    for name, field in names.items():
        text = text.replace(field, name)
    try:
        node = ast.parse(text, mode="eval").body
    except SyntaxError:
        return None
    values = _enumerated(node) if len(fields) == 1 else None
    field, whole = fields[0], True
    if values is None:
        variables = {
            **(getattr(constraint, "global_variables", None) or {}),
            **(getattr(constraint, "local_variables", None) or {}),
        }
        found = _lookup_keys(node, variables)
        if found is None:
            return None
        (name, values), whole = found, False
        field = names[name]
    if not values or not all(isinstance(v, (bytes, str)) for v in values):
        return None
    return NonTerminal(field), list(dict.fromkeys(values)), whole


def _literal(node: Node) -> bytes | str | None:
    """The string a terminal derives (None for a regex, a bit or any other node)."""
    if not isinstance(node, TerminalNode) or node.symbol.is_regex:
        return None
    value = node.symbol._value
    if value.is_type(TreeValueType.BYTES):
        return value.to_bytes()
    return value.to_string() if value.is_type(TreeValueType.STRING) else None


def _derives(grammar: Grammar, symbol: NonTerminal, value: Any) -> bool:
    try:
        return grammar.parse(value, start=symbol.name()) is not None
    except Exception:
        return False


def _inline_literal_helpers(
    grammar: Grammar,
    rules: dict[Any, Any] | None,
    constraints: list[Any],
    lifted: list[str],
) -> dict[Any, Any] | None:
    """Choices between helpers that each derive one literal, as choices between the literals.

    `<encoding> ::= <pcm> | <float>` with `<pcm> ::= b'\\x01\\x00'` and `<float> ::= b'\\x03\\x00'`
    is the enumeration `b'\\x01\\x00' | b'\\x03\\x00'` written with names: it is made one, so
    that it is split as an enumeration (`MAX_ENUMERATION`, the split order) whether or not each
    value has a name. Only a choice all of whose alternatives become literals is changed, and
    only helpers no constraint or generator names. Returns the rules (a copy if changed).

    The literals stand in the helpers' place for inference alone: each is given the helper it
    stands for (`helper`, a copy of the rule's alternative that has the literal noted on it as
    `literal`), and the grammars the classes draw from get the helpers back (`with_helpers`)."""
    named = " ".join(
        c.format_as_spec() for c in constraints if hasattr(c, "format_as_spec")
    )
    source = rules if rules is not None else grammar.rules

    def value_of(node: Node) -> Node | None:
        if _literal(node) is not None:
            return node
        if not isinstance(node, NonTerminalNode) or node.symbol in grammar.generators:
            return None
        if node.symbol.name() in named:
            return None
        target = source.get(node.symbol)
        return target if target is not None and _literal(target) is not None else None

    for symbol, rule in list(source.items()):
        if not isinstance(rule, Alternative) or all(
            _literal(a) is not None for a in rule.alternatives
        ):
            continue
        values: list[Any] = [value_of(a) for a in rule.alternatives]
        texts = [_literal(v) for v in values if v is not None]
        if None in values or len(set(texts)) != len(texts):
            continue
        if rules is None:
            rules = copied_rules(grammar.rules)
            source = rules
        for alternative, value in zip(rule.alternatives, values, strict=True):
            if value is not alternative:
                # A copy: grammars share their nodes, and the rule as written has no note.
                helper = copy.copy(alternative)
                helper.literal = value  # type: ignore[attr-defined]
                value.helper = helper
        rules[symbol] = Alternative(list(values), rule._grammar_settings, id=rule.id)
        lifted.append(symbol.name())
    return rules


def lift(
    grammar: Grammar, constraints: list[Constraint | SoftValue]
) -> tuple[Grammar, list[Constraint | SoftValue], list[str]]:
    """The grammar with every enumerating hard constraint lifted into its field's rule, the
    constraints left, and the fields whose rule changed (see the module docstring)."""
    rules = None
    kept: list[Constraint | SoftValue] = []
    lifted: list[str] = []
    for constraint in constraints:
        found = (
            _field_values(constraint) if isinstance(constraint, Constraint) else None
        )
        if found is None:
            kept.append(constraint)
            continue
        symbol, values, whole = found
        current = (rules or grammar.rules).get(symbol)
        if current is None or symbol in grammar.generators:
            kept.append(constraint)
            continue
        alternatives = (
            current.alternatives if isinstance(current, Alternative) else [current]
        )
        texts = [_literal(a) for a in alternatives]
        settings = current._grammar_settings
        if None not in texts:
            # Already a literal choice: keep its alternatives, in their order, that the
            # constraint allows.
            allowed = [
                a for a, t in zip(alternatives, texts, strict=False) if t in values
            ]
            replaced = len(allowed) < len(alternatives)
        else:
            allowed = [
                TerminalNode(Terminal(v), settings)
                for v in values
                if _derives(grammar, symbol, v)
            ]
            replaced = True
        if not allowed:
            # No value the rule derives: the constraint is unsatisfiable here, left to fail.
            kept.append(constraint)
            continue
        if not whole:
            kept.append(constraint)
        if not replaced:
            continue
        rules = rules if rules is not None else copied_rules(grammar.rules)
        rules[symbol] = (
            allowed[0]
            if len(allowed) == 1
            # The parser names a rule after its id: two rules must not share one.
            else Alternative(
                allowed,
                settings,
                id=getattr(current, "id", None) or f"lifted_{symbol.name()[1:-1]}",
            )
        )
        lifted.append(symbol.name())
    rules = _inline_literal_helpers(grammar, rules, constraints, lifted)
    if rules is None:
        return grammar, kept, lifted
    return _with_rules(grammar, rules), kept, lifted


# Numbers the copies of a grammar's rules (`copied_rules`).
_COPIES = itertools.count(1)


def copied_rules(rules: Mapping[NonTerminal, Node]) -> dict[NonTerminal, Node]:
    """A copy of a grammar's rules that shares no node with them.

    `copy.deepcopy` does not give one: a Fandango node returns itself (`Node.__deepcopy__`).
    A class narrows its own grammar, some of it in place, and priming a grammar writes each
    node's distance to completion, so on shared nodes the classes would narrow and prime one
    another: every class of BMP drew its run-length data at full size because the first class
    does, and the parser then took seconds and gigabytes on it.
    """
    memo: dict[int, Node] = {}
    # Fandango tells the derivations of a repetition apart by its id and a number the node
    # counts up. A tree can hold parts drawn from several copies, so each counts from a
    # number of its own (below it lie the originals' and `sampler._INSTANCES`).
    first = next(_COPIES) << 48
    return {symbol: _copied(rule, memo, first) for symbol, rule in rules.items()}


def copied_node(node: Node) -> Node:
    """A copy of a node and of those below it (`copied_rules`)."""
    return _copied(node, {}, next(_COPIES) << 48)


def _copied(node: Node, memo: dict[int, Node], first: int) -> Node:
    known = memo.get(id(node))
    if known is not None:
        return known
    copied = memo[id(node)] = copy.copy(node)
    if isinstance(copied, Alternative):
        copied.alternatives = [_copied(n, memo, first) for n in copied.alternatives]
    elif isinstance(copied, Concatenation):
        copied.nodes = [_copied(n, memo, first) for n in copied.nodes]
    elif isinstance(copied, Repetition):
        copied.node = _copied(copied.node, memo, first)
        copied.iteration = first
        if copied.bounds_constraint is not None:
            # A computed count belongs to its repetition: it is repaired with that node.
            bounds = copied.bounds_constraint = copy.copy(copied.bounds_constraint)
            bounds.repetition_node = copied
            bounds.cache = FitnessCache()
    else:
        # The notes of `_inline_literal_helpers`.
        for note in ("helper", "literal"):
            other = getattr(copied, note, None)
            if isinstance(other, Node):
                setattr(copied, note, _copied(other, memo, first))
    return copied


def _with_rules(grammar: Grammar, rules: dict[Any, Any]) -> Grammar:
    """A grammar like `grammar` with `rules`."""
    changed = Grammar(
        grammar.grammar_settings,
        rules,
        fuzzing_mode=grammar.fuzzing_mode,
        local_variables=dict(grammar._local_variables),
        global_variables=dict(grammar._global_variables),
    )
    changed.generators = dict(grammar.generators)
    changed.prime()
    return changed


def with_helpers(grammar: Grammar) -> Grammar:
    """`grammar` with the helpers back in the choices `_inline_literal_helpers` wrote as
    literals (`grammar` itself if it has none), for a producer to draw and parse with.

    A tree drawn from a rule of literals has the literal as the child of the choice, where
    the grammar as written has the helper that names it: the tree is no derivation of that
    grammar, and a function of the specification that reads the child's name fails on it. The
    setup header of an Ogg Vorbis stream is such a choice, and Fandango passes over a rule
    whose evaluation fails: 57 of 10,000 outputs went out with two rules unchecked. With the
    helpers back, what a producer draws or parses is a derivation of the grammar as written,
    and inference still reads each helper as its literal (`inference._is_literal`)."""
    known: Grammar | None = grammar.__dict__.get("_with_helpers")
    if known is not None:
        return known
    rules = None
    for symbol, rule in grammar.rules.items():
        options = rule.alternatives if isinstance(rule, Alternative) else [rule]
        named = [_helper(option, symbol) for option in options]
        if all(new is old for new, old in zip(named, options, strict=True)):
            continue
        if rules is None:
            rules = dict(grammar.rules)
        rules[symbol] = (
            Alternative(named, rule._grammar_settings, id=rule.id)
            if isinstance(rule, Alternative)
            else named[0]
        )
    named_grammar = grammar if rules is None else _with_rules(grammar, rules)
    grammar.__dict__["_with_helpers"] = named_grammar
    named_grammar.__dict__["_with_helpers"] = named_grammar
    return named_grammar


def _helper(option: Node, symbol: NonTerminal) -> Node:
    """The helper a literal stands for in the rule of `symbol`, or the option itself. The
    literal is the helper's own rule as well, where it stays."""
    helper = (
        getattr(option, "helper", None) if isinstance(option, TerminalNode) else None
    )
    return option if helper is None or helper.symbol == symbol else helper
