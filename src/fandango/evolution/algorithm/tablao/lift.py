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
of those literals (`_inline_literal_helpers`).
"""

from __future__ import annotations

import ast
import copy
import re

from fandango.constraints.constraint import Constraint
from fandango.constraints.soft import SoftValue
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.node import Node
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.terminal import TerminalNode
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.symbols.terminal import Terminal
from fandango.language.tree_value import TreeValueType

_FIELD = re.compile(r"<[\w\-]+>")
# The placeholder the i-th field is replaced by before the constraint's text is parsed.
_SUBJECT = "_tablao_field{}"


def _subject(node: ast.expr) -> str | None:
    """The placeholder if `node` is a field itself, `bytes(<x>)` or `str(<x>)`, else None."""
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in ("bytes", "str") and len(node.args) == 1
            and not node.keywords):
        node = node.args[0]
    if isinstance(node, ast.Name) and node.id.startswith(_SUBJECT[:-2]):
        return node.id
    return None


def _enumerated(node: ast.expr) -> list | None:
    """The literal values `node` restricts its one field to if it is a membership or an `or`
    of equalities and memberships, else None."""
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        parts = [_enumerated(value) for value in node.values]
        return None if any(p is None for p in parts) else [v for p in parts for v in p]
    if not (isinstance(node, ast.Compare) and len(node.ops) == 1
            and _subject(node.left) is not None):
        return None
    operator, right = node.ops[0], node.comparators[0]
    if isinstance(operator, ast.Eq) and isinstance(right, ast.Constant):
        return [right.value]
    if (isinstance(operator, ast.In) and isinstance(right, (ast.List, ast.Tuple, ast.Set))
            and all(isinstance(e, ast.Constant) for e in right.elts)):
        return [e.value for e in right.elts]
    return None


def _lookup_keys(node: ast.expr, variables: dict) -> tuple[str, list] | None:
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
            return _subject(sub.slice), list(table)
    return None


def _field_values(constraint: Constraint) -> tuple[NonTerminal, list, bool] | None:
    """(field, values, whole) if `constraint` restricts one field to literal values; `whole`
    is whether the restriction is all it says (a membership, not a lookup)."""
    try:
        text = constraint.format_as_spec()
    except Exception:
        return None
    fields = sorted(set(_FIELD.findall(text)))
    if not fields or re.search(r">\s*\.", text):
        return None  # no field, or a path (`<a>.<x>`) that selects some `<x>` nodes only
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
        variables = {**(getattr(constraint, "global_variables", None) or {}),
                     **(getattr(constraint, "local_variables", None) or {})}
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


def _derives(grammar: Grammar, symbol: NonTerminal, value) -> bool:
    try:
        return grammar.parse(value, start=symbol.name()) is not None
    except Exception:
        return False


def _inline_literal_helpers(grammar: Grammar, rules, constraints, lifted: list[str]):
    """Choices between helpers that each derive one literal, as choices between the literals.

    `<encoding> ::= <pcm> | <float>` with `<pcm> ::= b'\\x01\\x00'` and `<float> ::= b'\\x03\\x00'`
    is the enumeration `b'\\x01\\x00' | b'\\x03\\x00'` written with names: it is made one, so
    that it is split as an enumeration (`MAX_ENUMERATION`, the split order) whether or not each
    value has a name. Only a choice all of whose alternatives become literals is changed, and
    only helpers no constraint or generator names. Returns the rules (a copy if changed)."""
    named = " ".join(c.format_as_spec() for c in constraints
                     if hasattr(c, "format_as_spec"))
    source = rules if rules is not None else grammar.rules

    def value_of(node: Node):
        if _literal(node) is not None:
            return node
        if not isinstance(node, NonTerminalNode) or node.symbol in grammar.generators:
            return None
        if node.symbol.name() in named:
            return None
        target = source.get(node.symbol)
        return target if target is not None and _literal(target) is not None else None

    for symbol, rule in list(source.items()):
        if not isinstance(rule, Alternative) or all(_literal(a) is not None
                                                     for a in rule.alternatives):
            continue
        values = [value_of(a) for a in rule.alternatives]
        texts = [_literal(v) for v in values if v is not None]
        if None in values or len(set(texts)) != len(texts):
            continue
        if rules is None:
            rules = copy.deepcopy(grammar.rules)
            source = rules
        rules[symbol] = Alternative([copy.deepcopy(v) for v in values],
                                    rule._grammar_settings, id=rule.id)
        lifted.append(symbol.name())
    return rules


def lift(grammar: Grammar, constraints: list[Constraint | SoftValue]
         ) -> tuple[Grammar, list[Constraint | SoftValue], list[str]]:
    """The grammar with every enumerating hard constraint lifted into its field's rule, the
    constraints left, and the fields whose rule changed (see the module docstring)."""
    rules = None
    kept: list[Constraint | SoftValue] = []
    lifted: list[str] = []
    for constraint in constraints:
        found = _field_values(constraint) if isinstance(constraint, Constraint) else None
        if found is None:
            kept.append(constraint)
            continue
        symbol, values, whole = found
        current = (rules or grammar.rules).get(symbol)
        if current is None or symbol in grammar.generators:
            kept.append(constraint)
            continue
        alternatives = current.alternatives if isinstance(current, Alternative) else [current]
        texts = [_literal(a) for a in alternatives]
        settings = current._grammar_settings
        if None not in texts:
            # Already a literal choice: keep its alternatives, in their order, that the
            # constraint allows.
            allowed = [a for a, t in zip(alternatives, texts) if t in values]
            replaced = len(allowed) < len(alternatives)
        else:
            allowed = [TerminalNode(Terminal(v), settings) for v in values
                       if _derives(grammar, symbol, v)]
            replaced = True
        if not allowed:
            # No value the rule derives: the constraint is unsatisfiable here, left to fail.
            kept.append(constraint)
            continue
        if not whole:
            kept.append(constraint)
        if not replaced:
            continue
        rules = rules if rules is not None else copy.deepcopy(grammar.rules)
        rules[symbol] = (allowed[0] if len(allowed) == 1 else
                         Alternative(allowed, settings, id=getattr(current, "id", None)))
        lifted.append(symbol.name())
    rules = _inline_literal_helpers(grammar, rules, constraints, lifted)
    if rules is None:
        return grammar, kept, lifted
    lifted_grammar = Grammar(
        grammar.grammar_settings,
        rules,
        fuzzing_mode=grammar.fuzzing_mode,
        local_variables=dict(grammar._local_variables),
        global_variables=dict(grammar._global_variables),
    )
    lifted_grammar.generators = dict(grammar.generators)
    lifted_grammar.prime()
    return lifted_grammar, kept, lifted
