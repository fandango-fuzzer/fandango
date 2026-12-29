"""
The Earley parser handles repeated nullable symbols.

Regression for a shared Fandango parser defect met while specifying XML: when a
nullable nonterminal had already completed empty in a column, an item predicting it later in the
same column was never advanced, so `<ws> 'E' <ws>` repeated parsed `E E` but not `EE`, and the
generator's `set_field` failed on such values.
"""

from __future__ import annotations

import time

import pytest

from fandango.language.parse.parse import parse

_SPEC = "<start> ::= <item>+\n<item> ::= <ws> 'E' <ws>\n<ws> ::= '' | ' '\n"


@pytest.mark.parametrize("text", ["E", "EE", "EEE", "E E", " E E ", "E  E"])
def test_adjacent_nullable_symbols_parse_and_round_trip(text: str):
    grammar, _constraints = parse(_SPEC, use_stdlib=False, use_cache=False)
    tree = grammar.parse(text)
    assert tree is not None and str(tree) == text


@pytest.mark.parametrize("text", ["", "X", "E X"])
def test_non_members_are_still_rejected(text: str):
    grammar, _constraints = parse(_SPEC, use_stdlib=False, use_cache=False)
    assert grammar.parse(text) is None


# Lines whose parts may all be empty: every split of a text into lines and parts is a derivation.
_AMBIGUOUS = (
    "<start> ::= <line>*\n<line> ::= <part>? <pad>?\n<part> ::= <b>*\n<pad> ::= <b>*\n"
    "<b> ::= 'a' | 'b'\n"
)


def test_an_ambiguous_repetition_of_nullable_lines_parses_at_once():
    # The first tree is found without building the others, whose number grows without bound.
    grammar, _constraints = parse(_AMBIGUOUS, use_stdlib=False, use_cache=False)
    started = time.perf_counter()
    tree = grammar.parse("abababab")
    assert tree is not None and str(tree) == "abababab"
    assert time.perf_counter() - started < 5


@pytest.mark.parametrize("text", ["E", "EE", "EEE", "E E", " E E "])
def test_the_first_tree_is_the_first_tree_of_the_forest(text: str):
    first, _constraints = parse(_SPEC, use_stdlib=False, use_cache=False)
    forest, _constraints = parse(_SPEC, use_stdlib=False, use_cache=False)
    assert hash(first.parse(text)) == hash(next(forest.parse_forest(text)))
