"""Tablao's `plain` option: the partition sampler alone, one class after the other."""

import itertools
import time

import pytest

from fandango.api import Fandango
from fandango.errors import FandangoFailedError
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


def _outputs(**settings):
    fan = Fandango(SPEC, use_stdlib=False, use_cache=False)
    return fan.fuzz(algorithm="tablao", random_seed=1, **settings)


def test_fewer_outputs_than_asked_for(caplog):
    # One generation of three, although ten are asked for.
    settings = dict(desired_solutions=10, max_generations=1, population_size=3)
    assert len(_outputs(**settings)) == 3
    assert "Only found 3 perfect solutions" in caplog.text
    assert len(_outputs(best_effort=True, **settings)) == 3
    with pytest.raises(FandangoFailedError):
        _outputs(warnings_are_errors=True, **settings)


def test_constraints_that_cannot_hold():
    fan = Fandango(SPEC + 'where str(<kind>) == "d"\n', use_stdlib=False)
    with pytest.raises(FandangoFailedError):
        fan.fuzz(algorithm="tablao", desired_solutions=1)


def test_stop_criterion_ends_the_run():
    outputs = _outputs(
        desired_solutions=100, stop_criterion=lambda tree: str(tree).startswith("b")
    )
    kinds = [str(tree)[0] for tree in outputs]
    assert kinds.count("b") == 1 and kinds[-1] == "b"


def test_time_limit_ends_the_run():
    fan = Fandango(SPEC, use_stdlib=False, use_cache=False)
    fan.init_population(algorithm="tablao", stop_after_seconds=1)
    started = time.monotonic()
    assert sum(1 for _ in fan.generate_solutions()) > 0
    assert 1 <= time.monotonic() - started < 10


@pytest.mark.parametrize(
    "settings, ignored",
    [
        ({"extra_constraints": ["maximizing int(<n>)"]}, "soft constraints"),
        ({"initial_population": ["a:7"]}, "initial_population"),
        ({}, None),
    ],
)
def test_what_tablao_ignores_gives_a_warning(settings, ignored, caplog):
    assert len(_outputs(desired_solutions=3, **settings)) == 3
    if ignored is None:
        assert "ignores" not in caplog.text
    else:
        assert f"ignores {ignored}" in caplog.text.replace("'initial", "initial")
