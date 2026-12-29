"""
Generic synthetic specifications for the engine tests.

Every Tablao component is tested against REAL parsed Fandango specs (not mocks), so
that a hardcoded, non-generic implementation cannot pass. This module is the single
source of those specs: it covers each constraint class the analyzer/planner must
handle, so downstream tests can parametrize over `SPECS` instead of inlining grammars.

Specs are parsed with `use_stdlib=False` to keep grammars small and deterministic;
every terminal a spec needs is defined inline.

Key entry points:
    SPECS              -- dict: name -> .fan spec string
    EXPECTED_TOP_TYPES -- dict: name -> tuple of expected top-level constraint class names
    parse_spec(name)   -- (Grammar, list[Constraint | SoftValue]) for a named spec
    all_named_specs()  -- iterator of (name, grammar, constraints)
    parse(text, ...)   -- Fandango's `parse` for a spec that has a grammar

Example:
    >>> g, cs = parse_spec("disjunction")
    >>> type(cs[0]).__name__
    'DisjunctionConstraint'
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from fandango.language.parse.parse import parse as parse_with_fandango

if TYPE_CHECKING:
    from fandango.language.grammar.grammar import Grammar


# Common terminal definitions, prepended to specs that need them. Kept tiny on purpose.
_DIGIT = '<digit> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"\n'
_CHAR = '<char> ::= "x" | "y" | "z"\n'
_LETTER = '<letter> ::= "a" | "b" | "c"\n'
# A raw byte (the stdlib's definition, inlined to keep fixtures use_stdlib=False).
_BYTE = "<byte> ::= rb'[\\x00-\\xff]'\n"


# name -> .fan specification. Each exercises a distinct constraint shape / resolver.
SPECS: dict[str, str] = {
    # No semantic constraint: a single class, every field free.
    "no_constraint": (
        "<start> ::= <a> <b>\n<a> ::= <digit>+\n<b> ::= <digit>+\n" + _DIGIT
    ),
    # Range / inequality -> DomainResolver.
    "range": ("<start> ::= <a>\n<a> ::= <digit>+\n" + _DIGIT + "where int(<a>) > 5\n"),
    # Membership -> DomainResolver (finite set).
    "membership": (
        "<start> ::= <a>\n<a> ::= <digit>+\n" + _DIGIT + "where int(<a>) in [1, 2, 3]\n"
    ),
    # Equality between two fields -> DerivedResolver (one side derived from the other).
    "equality_derive": (
        "<start> ::= <a> <b>\n"
        "<a> ::= <digit>+\n"
        "<b> ::= <digit>+\n" + _DIGIT + "where int(<a>) == int(<b>)\n"
    ),
    # Length derivation (the canonical checksum/length shape) -> DerivedResolver.
    "length_derive": (
        "<start> ::= <len> <data>\n"
        "<len> ::= <digit>+\n"
        "<data> ::= <char>*\n"
        + _DIGIT
        + _CHAR
        + "where len(str(<data>)) == int(<len>)\n"
    ),
    # Binary length: a 4-byte big-endian length field derived from the byte content
    # (the PNG chunk-length shape) -> DerivedResolver in bytes mode. The derived value
    # is raw bytes, so high bytes round-trip exactly (no latin-1/UTF-8 re-encode).
    "binary_length": (
        "<start> ::= <length> <data>\n"
        "<length> ::= <byte>{4}\n"
        "<data> ::= <byte>+\n"
        + _BYTE
        + "where <length> == len(bytes(<data>)).to_bytes(4, 'big')\n"
    ),
    # Binary checksum: a 4-byte CRC32 of the byte content (the PNG chunk-CRC shape) ->
    # DerivedResolver evaluating an opaque pure function. CRC bytes are usually >= 0x80,
    # so this is the case that exposes any bytes mishandling.
    "binary_crc": (
        "<start> ::= <data> <crc>\n"
        "<data> ::= <byte>+\n"
        "<crc> ::= <byte>{4}\n"
        + _BYTE
        + "where <crc> == zlib.crc32(bytes(<data>)).to_bytes(4, 'big')\n"
        + "import zlib\n"
    ),
    # Top-level disjunction -> two classes.
    "disjunction": (
        "<start> ::= <a>\n"
        "<a> ::= <digit>+\n" + _DIGIT + "where int(<a>) > 5 or int(<a>) < 2\n"
    ),
    # Flat 3-way disjunction -> one DisjunctionConstraint with three children, three
    # classes. (The parser flattens flat `or` chains into a single multi-child node.)
    "triple_disjunction": (
        "<start> ::= <a> <b>\n"
        "<a> ::= <digit>+\n"
        "<b> ::= <digit>+\n"
        + _DIGIT
        + "where int(<a>) > 5 or int(<a>) < 2 or int(<b>) == 0\n"
    ),
    # Parenthesized inner disjunction -> the parser reads `(A or B)` as a disjunction of its
    # own, so this is three classes, as without the parentheses.
    "paren_disjunction": (
        "<start> ::= <a> <b>\n"
        "<a> ::= <digit>+\n"
        "<b> ::= <digit>+\n"
        + _DIGIT
        + "where (int(<a>) > 5 or int(<a>) < 2) or int(<b>) == 0\n"
    ),
    # Conjunction -> single class, two constraints on possibly different fields.
    "conjunction": (
        "<start> ::= <a> <b>\n"
        "<a> ::= <digit>+\n"
        "<b> ::= <digit>+\n" + _DIGIT + "where int(<a>) > 5 and int(<b>) < 9\n"
    ),
    # Scalar def-use: a use must equal an earlier definition -> ReferenceResolver.
    # (`def` is a Python keyword and not a valid nonterminal name, so we use `decl`.)
    # Bare `<use> == <decl>` compares whole subtrees (including root symbol) and is
    # unsatisfiable; def-use compares string values, hence `str(...) == str(...)`.
    "scalar_defuse": (
        "<start> ::= <decl> <use>\n"
        "<decl> ::= <letter>+\n"
        "<use> ::= <letter>+\n" + _LETTER + "where str(<use>) == str(<decl>)\n"
    ),
    # Inequality between fields (not-equal) -> Domain/Reference depending on direction.
    "not_equal": (
        "<start> ::= <a> <b>\n"
        "<a> ::= <letter>+\n"
        "<b> ::= <letter>+\n" + _LETTER + "where <a> != <b>\n"
    ),
    # Uniqueness: every element of a repeated field must be distinct -> UniquenessResolver.
    # The star operator `*<item>` exposes the collection of all matches so the set
    # comprehension can collapse duplicates; a comma delimiter keeps the items parseable.
    "uniqueness": (
        "<start> ::= <items>\n"
        '<items> ::= <item> "," <items> | <item>\n'
        "<item> ::= <digit>+\n"
        + _DIGIT
        + "where len({str(x) for x in *<item>}) == len([x for x in *<item>])\n"
    ),
    # Sortedness: the elements of a repeated field must be in numeric order ->
    # UniquenessResolver (sort branch). `[...] == sorted(...)` over `*<item>`.
    "sortedness": (
        "<start> ::= <items>\n"
        '<items> ::= <item> "," <items> | <item>\n'
        "<item> ::= <digit>+\n"
        + _DIGIT
        + "where [int(str(x)) for x in *<item>] == sorted(int(str(x)) for x in *<item>)\n"
    ),
    # A constraint-free RECURSIVE grammar (nested lists): exercises generation on a
    # self-referential nonterminal.
    "recursive_list": (
        '<start> ::= <list>\n<list> ::= "[" <list> "]" | <digit>\n' + _DIGIT
    ),
}


# Expected top-level constraint class names per spec (excluding the no-constraint case).
# Used by the fixture self-test to guarantee the specs keep parsing into the shapes the
# rest of the suite assumes.
EXPECTED_TOP_TYPES: dict[str, tuple[str, ...]] = {
    "no_constraint": (),
    "range": ("ComparisonConstraint",),
    "membership": ("ExpressionConstraint",),
    "equality_derive": ("ComparisonConstraint",),
    "length_derive": ("ComparisonConstraint",),
    "binary_length": ("ComparisonConstraint",),
    "binary_crc": ("ComparisonConstraint",),
    "disjunction": ("DisjunctionConstraint",),
    "triple_disjunction": ("DisjunctionConstraint",),
    "paren_disjunction": ("DisjunctionConstraint",),
    "conjunction": ("ConjunctionConstraint",),
    "scalar_defuse": ("ComparisonConstraint",),
    "not_equal": ("ComparisonConstraint",),
    "uniqueness": ("ComparisonConstraint",),
    "sortedness": ("ComparisonConstraint",),
    "recursive_list": (),
}


def parse(
    text: Any, *, use_cache: bool = True, use_stdlib: bool = True
) -> tuple["Grammar", list[Any]]:
    """Fandango's `parse` for a specification that has a grammar, whose constraints are typed
    loosely: the components under test take hard constraints, soft ones or both."""
    grammar, constraints = parse_with_fandango(
        text, use_cache=use_cache, use_stdlib=use_stdlib
    )
    assert grammar is not None
    return grammar, constraints


def parse_spec(name: str) -> tuple["Grammar", list[Any]]:
    """Parse a named fixture spec into its grammar and constraints.

    Args:
        name: A key of `SPECS`.

    Returns:
        (grammar, constraints). `grammar` is never None for these fixtures.

    Raises:
        KeyError: If `name` is not a known fixture.
    """
    if name not in SPECS:
        raise KeyError(f"unknown fixture spec: {name!r}")
    return parse(SPECS[name], use_stdlib=False, use_cache=False)


def all_named_specs() -> Iterator[tuple[str, "Grammar", list[Any]]]:
    """Yield (name, grammar, constraints) for every fixture spec."""
    for name in SPECS:
        grammar, constraints = parse_spec(name)
        yield name, grammar, constraints
