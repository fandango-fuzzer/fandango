import random

import exrex
import pytest

from fandango.language.grammar import regex_sampler

PATTERNS = [
    r"",
    r"a",
    r"abc",
    r"[a-c]{3}",
    r"(ab|cd|e)+",
    r"x*?y",
    r"\d{2,5}-\w+",
    r"[^a-z]{4}",
    r"(?P<q>['\"])[a-z]*(?P=q)",
    r"(a)(b)\2\1",
    r"^.{0,40}$",
    r"[\s\S]{3}",
    r"a{3}",
    r"(?:ab){2,}",
    r"[^\x00-\x1f]",
    r"\W\S\D",
    r"(a|)(b|c){0,3}",
    r"[a-]",
    r"x(?=y)y",
    r"x(?!z)y",
    r"\bfoo\b",
    r"[\x00-\xff]{256}",
    r"[\x00-\xff][\x00-\x03]",
    r"(([ab])c)*",
    r"a|b|c|",
    r"\.\*\+",
    r"[\]\\]+",
    r"(?i)ab",
]


@pytest.mark.parametrize("pattern", PATTERNS)
def test_same_strings_and_draws_as_exrex(pattern: str) -> None:
    regex_sampler._SAMPLERS.pop((pattern, 20), None)  # the first call compiles
    for seed in range(50):
        random.seed(seed)
        expected = exrex.getone(pattern)  # type: ignore [no-untyped-call]
        state = random.getstate()
        random.seed(seed)
        assert regex_sampler.getone(pattern) == expected
        assert random.getstate() == state


def test_compiles_each_pattern_once() -> None:
    regex_sampler.getone(r"[a-f]{2}z")
    sampler = regex_sampler._SAMPLERS[(r"[a-f]{2}z", 20)]
    regex_sampler.getone(r"[a-f]{2}z")
    assert regex_sampler._SAMPLERS[(r"[a-f]{2}z", 20)] is sampler
