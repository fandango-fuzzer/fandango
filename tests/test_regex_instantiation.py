import random

import pytest
import regex

from fandango.errors import FandangoValueError
from fandango.language.grammar.nodes.terminal import instantiate_regex
from fandango.language.parse.parse import parse

REPETITIONS = 200


@pytest.mark.parametrize(
    "pattern",
    [
        r"[a-z]+",
        r"\d*",
        r"a{2,5}",
        r"(?:GET|POST|DELETE) /[a-z/]*",
        r"[0-9a-f]{8}-[0-9a-f]{4}",
        r"\w+@\w+\.com",
        r"[\x00-\xff]{4}",
        r"[^\n]+",
        r"(a|b)\1",
    ],
)
def test_instances_match_the_regex(pattern: str) -> None:
    for _ in range(REPETITIONS):
        instance = instantiate_regex(pattern)
        assert regex.fullmatch(pattern, instance) is not None, instance


def test_instances_are_reproducible_with_a_seed() -> None:
    # Matchmaker imports modules on first use, and under beartype every first
    # import draws from `random`, so get that out of the way before seeding.
    instantiate_regex(r"[a-z]+\d*")
    random.seed(42)
    first = [instantiate_regex(r"[a-z]+\d*") for _ in range(20)]
    random.seed(42)
    second = [instantiate_regex(r"[a-z]+\d*") for _ in range(20)]
    assert first == second
    assert len(set(first)) > 1


def test_alternatives_are_chosen_regardless_of_their_size() -> None:
    lengths = [len(instantiate_regex(r"[a-z]{5}|[0-9]")) for _ in range(REPETITIONS)]
    assert lengths.count(1) > REPETITIONS / 4
    assert lengths.count(5) > REPETITIONS / 4


@pytest.mark.parametrize("pattern, minimum", [(r"a*", 0), (r"a+", 1), (r"a{5,}", 5)])
def test_unbounded_repetitions_add_at_most_three(pattern: str, minimum: int) -> None:
    lengths = {len(instantiate_regex(pattern)) for _ in range(REPETITIONS)}
    assert lengths == set(range(minimum, minimum + 4))


def test_unsatisfiable_regex_raises() -> None:
    with pytest.raises(FandangoValueError):
        instantiate_regex(r"a(?!)")


def test_fuzzing_a_string_regex_terminal() -> None:
    grammar, _ = parse('<start> ::= r"[a-c]{3}"')
    assert grammar is not None
    for _ in range(REPETITIONS):
        instance = grammar.fuzz().to_string()
        assert regex.fullmatch(r"[a-c]{3}", instance) is not None, instance


def test_fuzzing_a_bytes_regex_terminal() -> None:
    grammar, _ = parse('<start> ::= rb"[\\x80-\\xff]{3}"')
    assert grammar is not None
    for _ in range(REPETITIONS):
        instance = grammar.fuzz().to_bytes()
        assert regex.fullmatch(rb"[\x80-\xff]{3}", instance) is not None, instance
