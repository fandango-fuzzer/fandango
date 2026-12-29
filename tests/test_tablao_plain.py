"""Tablao's `plain` option: the partition sampler alone, one class after the other."""

import itertools

import pytest

from fandango.api import Fandango
from fandango.evolution.algorithm.tablao import sampler as sampler_module
from fandango.evolution.algorithm.tablao.resolvers.local import SearchMode

SPEC = """
<start> ::= <kind> ":" <n> <rest>
<kind> ::= "a" | "b" | "c"
<n> ::= <digit>+
<rest> ::= "" | "!"
<digit> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"
where int(<n>) > 3
"""


def _algorithm(**options):
    fan = Fandango(SPEC, use_stdlib=False, use_cache=False)
    fan.init_population(
        algorithm="tablao", random_seed=1, tablao_options={"plain": True, **options}
    )
    return fan.fandango


@pytest.mark.parametrize("options", [{}, {"max_classes": 1, "max_modes": 1}])
def test_no_class_is_added_during_a_run(options, monkeypatch):
    monkeypatch.setattr(sampler_module, "_GROW_EVERY", -1.0)
    algorithm = _algorithm(**options)
    before = algorithm.sampler.num_classes
    outputs = list(itertools.islice(algorithm.generate(), 40))
    assert len(outputs) == 40
    assert algorithm.sampler.num_classes == before


def test_classes_take_turns_in_one_order():
    algorithm = _algorithm()
    count = algorithm.sampler.num_classes
    origins = [
        algorithm.sampler.last_class
        for _ in itertools.islice(algorithm.generate(), 2 * count)
    ]
    assert sorted(origins[:count]) == list(range(count))
    assert origins[:count] == origins[count:]


def test_a_search_never_gives_way_to_fresh_draws():
    mode = _algorithm().sampler._search_mode
    for _ in range(50):
        mode.note(False)
    assert mode.moves and mode.steps(2000) == 2000
    usual = SearchMode()
    for _ in range(2):
        usual.note(False)
    assert not usual.moves
