import ast
import functools
import hashlib
import importlib.metadata
import os
import pickle
import sys
import tempfile
import time
import uuid
import warnings
from pathlib import Path
from typing import Any, Optional

import cachedir_tag
from antlr4.Token import CommonToken, Token
from antlr4.tree.Tree import ParseTree, TerminalNode

import fandango
from fandango.constraints import predicates
from fandango.constraints.constraint import Constraint
from fandango.constraints.repetition_bounds import RepetitionBoundsConstraint
from fandango.constraints.soft import SoftValue
from fandango.io import CURRENT_ENV_KEY
from fandango.language.parse.cache import get_cache_dir
from fandango.language.parse.convert import (
    ConstraintProcessor,
    GrammarProcessor,
    PythonProcessor,
)
from fandango.language.parse.splitter import FandangoSplitter
from fandango.language.parser.FandangoParser import FandangoParser
from fandango.logger import LOGGER


class FandangoSpec:
    """
    Helper class to pickle and unpickle parsed Fandango specifications.
    This is necessary because the ANTLR4 parse trees cannot be pickled,
    so we pickle the code text, grammar, and constraints instead.
    """

    def __init__(
        self,
        lazy: bool = False,
        filename: str = "<input_>",
        code_text: str = "",
        max_repetitions: int = 5,
        used_symbols: Optional[set[str]] = None,
        productions_ctx: Optional[list[FandangoParser.ProductionContext]] = None,
        constraints_ctx: Optional[list[FandangoParser.ConstraintContext]] = None,
        grammar_settings_ctx: Optional[
            list[FandangoParser.Grammar_setting_contentContext]
        ] = None,
        pyenv_globals: Optional[dict[str, Any]] = None,
        pyenv_locals: Optional[dict[str, Any]] = None,
    ) -> None:
        if pyenv_globals is None:
            env_key = uuid.uuid4()
            assert CURRENT_ENV_KEY.contextVar is not None
            CURRENT_ENV_KEY.contextVar.set(env_key)
            pyenv_globals = predicates.__dict__.copy()

        if pyenv_locals is None:
            pyenv_locals = dict()

        if productions_ctx is None:
            productions_ctx = []

        if constraints_ctx is None:
            constraints_ctx = []

        if grammar_settings_ctx is None:
            grammar_settings_ctx = []

        if used_symbols is None:
            used_symbols = set()

        self.version = fandango.version()
        self.lazy = lazy
        self.code_text = code_text
        self.local_vars = pyenv_locals
        self.global_vars = pyenv_globals

        LOGGER.debug(f"{filename}: running code")
        self.run_code(filename=filename)

        LOGGER.debug(f"{filename}: extracting grammar")
        grammar_processor = GrammarProcessor(
            grammar_settings_ctx,
            local_variables=self.local_vars,
            global_variables=self.global_vars,
            max_repetitions=max_repetitions,
        )
        self.grammar = grammar_processor.get_grammar(productions_ctx, prime=False)

        LOGGER.debug(f"{filename}: extracting constraints")
        constraint_processor = ConstraintProcessor(
            self.grammar,
            local_variables=self.local_vars,
            global_variables=self.global_vars,
            lazy=self.lazy,
        )
        self.constraints: list[Constraint | SoftValue] = (
            constraint_processor.get_constraints(constraints_ctx)
        )
        self.constraints.extend(grammar_processor.repetition_constraints)

        for generator in self.grammar.generators.values():
            for nonterminal in generator.nonterminals.values():
                used_symbols.add(nonterminal.symbol.name())

    def run_code(self, filename: str = "<input_>") -> None:
        # Ensure the directory of the file is in the path
        dirname = os.path.dirname(filename)
        if dirname not in sys.path:
            sys.path.append(dirname)

        # Set up environment as if this were a top-level script
        self.global_vars.update(
            {
                "__name__": "__main__",
                "__file__": filename,
                "__package__": None,
                "__spec__": None,
            }
        )
        exec(self.code_text, self.global_vars)

    def __repr__(self) -> str:
        s = self.code_text
        if s:
            s += "\n\n"
        s += str(self.grammar) + "\n"
        constraints = [
            (
                constraint.format_as_spec()
                if isinstance(constraint, SoftValue)
                else "where " + constraint.format_as_spec()
            )
            for constraint in self.constraints
            # Computed repetition bounds are printed with their repetition
            if not isinstance(constraint, RepetitionBoundsConstraint)
        ]
        if constraints:
            s += "\n"
        s += "\n".join(constraints)
        return s


def _detach_token(token: Optional[Token]) -> None:
    if token is None:
        return
    token.text = token.text  # read from the input stream while it is still attached
    token.source = CommonToken.EMPTY_SOURCE


def _detach(tree: ParseTree) -> None:
    """Cut a parse tree loose from its parser, lexer and input stream so that it can be
    pickled. Token texts are copied into the tokens first; the tree is otherwise unchanged."""
    stack = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, TerminalNode):
            _detach_token(node.getSymbol())
            continue
        if hasattr(node, "parser"):  # a slot of the generated context classes
            node.parser = None
        _detach_token(node.start)
        _detach_token(node.stop)
        for value in getattr(node, "__dict__", {}).values():
            if isinstance(value, Token):
                _detach_token(value)
        if node.children:
            stack.extend(node.children)


@functools.cache
def _code_fingerprint() -> str:
    """A hash of the code that produces a `CachedFandangoSpec`: the generated .fan parser, the
    splitter and the Python code processor, and the ANTLR runtime the parse trees belong to."""
    digest = hashlib.sha256()
    parse_dir = Path(__file__).parent
    sources = sorted((parse_dir.parent / "parser").glob("*.py")) + [
        parse_dir / name
        for name in ("convert.py", "parse_tree.py", "spec.py", "splitter.py")
    ]
    for source in sources:
        digest.update(source.name.encode() + b"\0" + source.read_bytes())
    try:
        digest.update(importlib.metadata.version("antlr4-python3-runtime").encode())
    except importlib.metadata.PackageNotFoundError:
        pass
    return digest.hexdigest()


class CachedFandangoSpec:
    """
    The part of parsing a specification that depends only on its text: the Python code, and
    the parse trees of the productions, constraints and grammar settings. The ANTLR parse
    takes nearly all of the time needed to load a specification, so this is what the cache
    keeps. `to_spec()` runs the code and converts the trees anew on every load, from the
    caller's settings, exactly as for a freshly parsed specification.
    """

    def __init__(
        self,
        tree: ParseTree,
        fan_contents: str,
        lazy: bool = False,
        filename: str = "<input_>",
        max_repetitions: int = 5,
        used_symbols: Optional[set[str]] = None,
        includes: Optional[list[str]] = None,
    ):
        if used_symbols is None:
            used_symbols = set()
        self.version = fandango.version()
        self.fan_contents = fan_contents
        self.lazy = lazy
        self.filename = filename
        self.max_repetitions = max_repetitions
        self.used_symbols = used_symbols

        LOGGER.debug(f"{filename}: extracting code")
        splitter = FandangoSplitter(
            filename=filename, includes=includes, used_symbols=used_symbols
        )
        splitter.visit(tree)
        python_processor = PythonProcessor()
        code_tree = python_processor.get_code(splitter.python_code)
        ast.fix_missing_locations(code_tree)

        self.code_text = ast.unparse(code_tree)
        self.grammar_settings = splitter.grammar_settings
        self.productions = splitter.productions
        self.constraints = splitter.constraints
        # Included files are read while splitting, and the cache key covers only this file's
        # contents, so a specification with includes is not cached.
        self.cacheable = not splitter.included
        self._tree: Optional[ParseTree] = tree

    def __getstate__(self) -> dict[str, Any]:
        # The caller's symbol set and the root of the tree are not part of the cached state
        # (the tree stays reachable from its contexts).
        state = self.__dict__.copy()
        del state["used_symbols"], state["_tree"]
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        self.__dict__.update(state)
        self.used_symbols = set()
        self._tree = None

    def to_spec(
        self,
        pyenv_globals: Optional[dict[str, Any]] = None,
        pyenv_locals: Optional[dict[str, Any]] = None,
        *,
        filename: Optional[str] = None,
        lazy: Optional[bool] = None,
        max_repetitions: Optional[int] = None,
        used_symbols: Optional[set[str]] = None,
    ) -> FandangoSpec:
        """Build the specification. The keyword arguments, if given, override the values
        stored at parse time; a cached copy gets the current caller's values."""
        return FandangoSpec(
            lazy=self.lazy if lazy is None else lazy,
            filename=self.filename if filename is None else filename,
            max_repetitions=(
                self.max_repetitions if max_repetitions is None else max_repetitions
            ),
            used_symbols=self.used_symbols if used_symbols is None else used_symbols,
            pyenv_globals=pyenv_globals,
            pyenv_locals=pyenv_locals,
            code_text=self.code_text,
            productions_ctx=self.productions,
            grammar_settings_ctx=self.grammar_settings,
            constraints_ctx=self.constraints,
        )

    @classmethod
    def load(cls, fan_contents: str, filename: str) -> Optional["CachedFandangoSpec"]:
        pickle_file = cls.get_pickle_file(fan_contents)

        if os.path.exists(pickle_file):
            try:
                with open(pickle_file, "rb") as fp:
                    LOGGER.info(f"{filename}: loading cached spec from {pickle_file}")
                    start_time = time.time()
                    with warnings.catch_warnings():
                        warnings.simplefilter(
                            "ignore", DeprecationWarning
                        )  # for some reason, unpickling triggers the deprecation warnings in __getattr__ of DerivationTree and TreeValue
                        spec = pickle.load(fp)
                    assert spec is not None
                    LOGGER.debug(f"Cached spec version: {spec.version}")
                    if spec.fan_contents != fan_contents:
                        error = fandango.FandangoValueError(
                            "Hash collision (If you get this, you'll be real famous)"
                        )
                        raise error

                    LOGGER.debug(
                        f"{filename}: loaded from cache in {time.time() - start_time:.2f} seconds"
                    )
                    assert isinstance(spec, CachedFandangoSpec)
                    return spec
            except Exception as exc:
                LOGGER.warning(f"{filename}: ignoring cached spec {pickle_file}: {exc!r}")
        return None

    def persist(self, fan_contents: str, filename: str) -> None:
        if not self.cacheable or self._tree is None:
            return
        pickle_file = self.get_pickle_file(fan_contents)
        LOGGER.info(f"{filename}: saving spec to cache {pickle_file}")
        temporary = None
        try:
            _detach(self._tree)
            # Write to a temporary file and rename it, so that a process loading the same
            # specification at the same time never reads a partial file.
            descriptor, temporary = tempfile.mkstemp(
                dir=pickle_file.parent, prefix=pickle_file.stem, suffix=".tmp"
            )
            with os.fdopen(descriptor, "wb") as fp:
                pickle.dump(self, fp, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(temporary, pickle_file)
        except Exception as exc:
            LOGGER.warning(f"{filename}: could not cache spec: {exc!r}")
            if temporary is not None:
                try:
                    os.remove(temporary)
                except OSError:
                    pass

    @classmethod
    def get_pickle_file(cls, fan_contents: str) -> Path:
        cache_dir = get_cache_dir()
        if not os.path.exists(cache_dir):
            os.makedirs(cache_dir, mode=0o700, exist_ok=True)
            cachedir_tag.tag(cache_dir, application="Fandango")  # type: ignore[no-untyped-call] # cachedir_tag doesn't provide types

        # Keep separate hashes for different Fandango and Python versions, and for different
        # versions of the code that produces the cached object (several checkouts of the same
        # Fandango version share the cache directory)
        hash_contents = (
            fan_contents
            + fandango.version()
            + "-"
            + sys.version
            + "-"
            + _code_fingerprint()
        )
        hash = hashlib.sha256(hash_contents.encode()).hexdigest()
        return cache_dir / (hash + ".pickle")
