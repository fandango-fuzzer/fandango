from typing import Any, Optional

from fandango.language.parse.parse_tree import parse_tree
from fandango.language.parse.slice_parties import slice_parties
from fandango.language.parse.spec import CachedFandangoSpec, FandangoSpec
from fandango.logger import LOGGER


def parse_content(
    fan_contents: str,
    *,
    filename: str = "<input_>",
    use_cache: bool = True,
    lazy: bool = False,
    parties: Optional[list[str]] = None,
    max_repetitions: int = 5,
    includes: Optional[list[str]] = None,
    used_symbols: Optional[set[str]] = None,
    pyenv_globals: Optional[dict[str, Any]] = None,
    pyenv_locals: Optional[dict[str, Any]] = None,
) -> FandangoSpec:
    """
    Parse given content into a grammar and constraints.
    This is a helper function; use `parse()` as the main entry point.
    :param fan_contents: Fandango specification text
    :param filename: The file name of the content (for error messages)
    :param use_cache: If True (default), cache parsing results
    :param includes: A list of directories to search for include files
    :param parties: If given, list of parties to consider in the grammar
    :param lazy: If True, the constraints are evaluated lazily
    :return: A FandangoSpec object containing the parsed grammar, constraints, and code text.
    """
    cached_spec: Optional[CachedFandangoSpec] = None
    if used_symbols is None:
        used_symbols = set()

    if use_cache:
        cached_spec = CachedFandangoSpec.load(fan_contents, filename)

    if not cached_spec:
        tree = parse_tree(filename, fan_contents)

        cached_spec = CachedFandangoSpec(
            tree,
            fan_contents,
            lazy,
            filename=filename,
            max_repetitions=max_repetitions,
            used_symbols=used_symbols,
            includes=includes,
        )
        if use_cache:
            cached_spec.persist(fan_contents, filename)

    # A cached copy may come from a call with another file name or other settings; the
    # specification is built from this call's.
    spec = cached_spec.to_spec(
        pyenv_globals=pyenv_globals,
        pyenv_locals=pyenv_locals,
        filename=filename,
        lazy=lazy,
        max_repetitions=max_repetitions,
        used_symbols=used_symbols,
    )
    if parties:
        slice_parties(spec.grammar, set(parties), ignore_receivers=True)

    LOGGER.debug(f"{filename}: parsing complete")
    return spec
