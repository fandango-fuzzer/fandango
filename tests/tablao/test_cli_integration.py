"""
`--algorithm tablao` wiring (API + parser).

Exercises the same path the CLI uses: the Fandango API selecting the algorithm from
settings, the parser exposing `--algorithm`, and the settings plumbing carrying it. Also
confirms the default (simple) path is untouched.
"""

import itertools

import pytest

from fandango.api import Fandango, get_algorithm_class
from fandango.constraints.constraint import Constraint
from fandango.evolution.algorithm.simple import SimpleGeneticAlgorithm
from fandango.evolution.algorithm.tablao.sampler import TablaoAlgorithm

_SPEC = (
    "<start> ::= <a>\n<a> ::= <d>+\n"
    '<d> ::= "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9"\n'
    "where int(<a>) > 5 or int(<a>) < 2\n"
)


def test_algorithm_registry():
    """The algorithm resolver maps the expected names to classes."""
    assert get_algorithm_class("simple") is SimpleGeneticAlgorithm
    assert get_algorithm_class("tablao") is TablaoAlgorithm


def test_api_tablao_generates_valid_outputs():
    """Selecting `algorithm='tablao'` via the API produces valid outputs."""
    fan = Fandango(_SPEC, use_stdlib=False, use_cache=False)
    fan.init_population(algorithm="tablao", population_size=10, random_seed=1)
    assert isinstance(fan.fandango, TablaoAlgorithm)
    outputs = list(itertools.islice(fan.generate_solutions(max_generations=3), 15))
    assert len(outputs) == 15
    # All satisfy the (disjunctive) spec by construction.
    constraints = [c for c in fan.constraints if isinstance(c, Constraint)]
    for tree in outputs:
        assert all(c.check(tree) for c in constraints)


def test_api_default_is_simple_and_untouched():
    """Omitting the algorithm keeps the original SimpleGeneticAlgorithm path."""
    fan = Fandango(_SPEC, use_stdlib=False, use_cache=False)
    fan.init_population(population_size=10, random_seed=1)
    assert isinstance(fan.fandango, SimpleGeneticAlgorithm)


def test_api_unknown_algorithm_raises():
    """An unknown algorithm name is rejected clearly."""
    from fandango.errors import FandangoValueError

    fan = Fandango(_SPEC, use_stdlib=False, use_cache=False)
    with pytest.raises(FandangoValueError):
        fan.init_population(algorithm="does-not-exist")


def test_parser_exposes_algorithm_flag_and_settings_plumbing(tmp_path):
    """The CLI parser accepts --algorithm and it flows into the settings dict."""
    from fandango.cli.parser import get_parser
    from fandango.cli.utils import make_fandango_settings

    fan = tmp_path / "x.fan"
    fan.write_text("<start> ::= 'a'\n")
    parser = get_parser(in_command_line=True)
    args = parser.parse_args(
        ["fuzz", "-f", str(fan), "--algorithm", "tablao", "-n", "1"]
    )
    assert args.algorithm == "tablao"
    settings = make_fandango_settings(args)
    assert settings.get("algorithm") == "tablao"


def test_parser_rejects_bad_algorithm(tmp_path):
    """argparse rejects an out-of-choices algorithm value."""
    from fandango.cli.parser import get_parser

    fan = tmp_path / "x.fan"
    fan.write_text("<start> ::= 'a'\n")
    parser = get_parser(in_command_line=True)
    with pytest.raises(SystemExit):
        parser.parse_args(["fuzz", "-f", str(fan), "--algorithm", "bogus"])
