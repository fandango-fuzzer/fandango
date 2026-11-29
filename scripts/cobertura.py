"""How much of a specification a directory of pickled Fandango outputs covers.

    python scripts/cobertura.py SPEC.fan DIR [AT ...]

DIR holds `*.pickle` files written by `fandango fuzz --format pickle`. The outputs are taken
in the order they were written. One JSON line is printed for the first AT outputs, for each
AT given; an AT of 0, or no AT at all, stands for all of them. Each measure is a pair,
covered and total:

  nonterminals   nonterminals reachable from <start> that occur in some output
  alternatives   options of the alternatives in the rules of those nonterminals that some
                 output takes
  repetitions    repetitions in those rules, each counted once for every number of
                 iterations its bounds allow among none, one and several (a computed bound
                 allows all three), that some output takes
  constraints    constraints, a quantifier and the statement under it counted one by one,
                 that some output puts to work: a statement is evaluated on an instance, a
                 quantifier binds one, a computed repetition occurs
  lines          statements of the specification's Python code that ran while the
  branches       specification was loaded and every constraint was checked on every output,
                 and the branches between them (coverage.py)

and three counts: `valid`, the outputs that meet every constraint; `outputs`, the distinct
byte strings; `shapes`, the distinct derivations with their terminal values left out.

Three measures go beyond the study's. `chains` are the chains of three nested nonterminals
(a rule used inside a rule used inside a rule) that the grammar allows and some output
holds: where a part stands, not only that it occurs. `held` says how many of the options
and iteration counts covered are held by 1, by 2 or 3, by 4 to 9, by 10 to 99 and by 100 or
more outputs: what one output alone covers is tested once. `values` is how varied the
values of the outputs' parts are: for every reachable nonterminal that can take more than
one value, the distinct values its occurrences take, up to `VALUES` (10) or as many as it
can take where that is fewer (three for a choice of three literals); covered is the sum
over the nonterminals, total what it would be if each took all it can, up to `VALUES`.

The totals are those of the coverage study of base Fandango (363, 395, 254, 84, 224 and 64
for PNG). An output does not record which option or how many iterations it took, so each
node's children are matched against its rule: options in the order they are written, each
repetition as long as it can be. `unmatched` counts the nodes no derivation was found for.
"""

import collections
import glob
import hashlib
import json
import os
import pickle
import re
import sys
import tempfile

import coverage

import fandango.language.parse.spec as spec_module
from fandango.constraints.constraint import Constraint
from fandango.constraints.repetition_bounds import RepetitionBoundsConstraint
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.char_set import CharSet
from fandango.language.grammar.nodes.concatenation import Concatenation
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.repetition import Repetition
from fandango.language.grammar.nodes.terminal import TerminalNode
from fandango.language.parse.parse import parse
from fandango.language.symbols.non_terminal import NonTerminal
from fandango.language.symbols.terminal import _compile
from fandango.language.tree_value import TreeValueType

INF = float("inf")
BITS = TreeValueType.TRAILING_BITS_ONLY
# Derivation steps tried for one node before it is given up, and the longest list of
# children whose derivation is kept for the next node with the same children.
STEPS = 2_000_000
KEPT = 64
# The distinct values of a nonterminal that `values` counts at most.
VALUES = 10


class TooHard(Exception):
    pass


def _nodes(rule):
    """The nodes of a rule's right-hand side."""
    todo, found = [rule], []
    while todo:
        node = todo.pop()
        found.append(node)
        if not isinstance(node, NonTerminalNode):
            todo.extend(node.children())
    return found


def _bounds(repetition):
    """The fewest and the most iterations a repetition takes; a computed bound allows any."""
    if repetition.bounds_constraint is not None:
        return 0, INF
    high = repetition.internal_max
    return repetition.min, INF if high is None else high


def _fits(node, leaf) -> bool:
    """Whether a tree's terminal `leaf` is a value of the grammar's terminal `node`."""
    value = leaf._value
    try:
        if isinstance(node, CharSet):
            return not value.is_type(BITS) and value.to_string() in node.chars
        terminal = node.symbol
        mine = terminal._value
        if mine.is_type(BITS) or value.is_type(BITS):
            return mine.is_type(BITS) and value.is_type(BITS) and int(mine) == int(value)
        word = value.to_bytes() if value.is_type(TreeValueType.BYTES) else value.to_string()
        text, word = terminal._align_type(word)
        if terminal.is_regex:
            return _compile(text).fullmatch(word) is not None
        return text == word
    except Exception:
        return False


def _regex_size(terminal, cap: int) -> int:
    """How many values a regular expression terminal takes, up to `cap`: the characters of a
    lone character class (`[\\xd0-\\xd7]`, eight), `cap` for anything else."""
    text = terminal.value().to_string()
    if not re.fullmatch(r"\[(?:[^\]\\]|\\.)+\]", text):
        return cap
    pattern = _compile(text)
    found = 0
    for code in range(256):
        # The pattern is text; a byte stands for the character of its code.
        if pattern.fullmatch(chr(code)) is not None:
            found += 1
    return min(cap, found) if found else cap


def _sizes(grammar, cap: int) -> dict[str, int]:
    """For every nonterminal with a rule, how many values it takes, up to `cap`. A computed
    value (a generator), a computed or unbounded repetition, and recursion take `cap`."""
    rules = {symbol.name(): rule for symbol, rule in grammar.rules.items()}
    computed = {symbol.name() for symbol in getattr(grammar, "generators", {})}
    memo: dict[str, int] = {}

    def node_size(node, stack) -> int:
        if isinstance(node, NonTerminalNode):
            return symbol_size(node.symbol.name(), stack)
        if isinstance(node, CharSet):
            return min(cap, max(1, len(node.chars)))
        if isinstance(node, TerminalNode):
            return _regex_size(node.symbol, cap) if node.symbol.is_regex else 1
        if isinstance(node, Alternative):
            return min(cap, sum(node_size(option, stack) for option in node.alternatives))
        if isinstance(node, Repetition):
            low, high = _bounds(node)
            inner = node_size(node.node, stack)
            if high == INF or node.bounds_constraint is not None:
                return cap if inner > 1 or high == INF else cap
            total = 0
            for count in range(low, int(high) + 1):
                total += inner ** count
                if total >= cap:
                    return cap
            return max(1, total)
        product = 1
        for child in node.children():
            product *= node_size(child, stack)
            if product >= cap:
                return cap
        return product

    def symbol_size(name, stack) -> int:
        if name in memo:
            return memo[name]
        if name in computed or name not in rules:
            return cap
        if name in stack:
            return cap
        size = node_size(rules[name], stack | {name})
        memo[name] = size
        return size

    return {name: symbol_size(name, frozenset()) for name in rules}


def _value(node) -> bytes:
    """The value of a tree node as a key: its leaves in order, bits as such."""
    parts = []
    pending = [node]
    while pending:
        current = pending.pop()
        children = current.children
        if not children:
            value = current.symbol._value if not isinstance(current.symbol, NonTerminal) else None
            if value is None:
                continue
            if value.is_type(BITS):
                parts.append(b"\x00b" + str(int(value)).encode())
            else:
                try:
                    parts.append(value.to_bytes())
                except Exception:
                    parts.append(repr(value).encode())
            continue
        pending.extend(reversed(children))
    return hashlib.sha1(b"\x01".join(parts)).digest()


class Targets:
    """What there is to cover in a grammar, and what a tree's nodes cover of it."""

    def __init__(self, grammar):
        rules = {symbol.name(): rule for symbol, rule in grammar.rules.items()}
        below = {name: {node.symbol.name() for node in _nodes(rule)
                        if isinstance(node, NonTerminalNode)}
                 for name, rule in rules.items()}
        self.nonterminals, todo = set(), ["<start>"]
        while todo:
            name = todo.pop()
            if name not in self.nonterminals and name in below:
                self.nonterminals.add(name)
                todo.extend(below[name])
        self.chains = {(first, second, third) for first in self.nonterminals
                       for second in below[first] if second in below
                       for third in below[second] if third in below}
        # The values each reachable nonterminal can take, up to `VALUES`, where more than one.
        sizes = _sizes(grammar, VALUES)
        self.sizes = {name: sizes[name] for name in self.nonterminals
                      if sizes.get(name, VALUES) > 1}
        # (node, option) and (node, iterations: 0, 1 or 2 for several), by a number per node.
        self.alternatives: set[tuple[int, int]] = set()
        self.repetitions: set[tuple[int, int]] = set()
        self.number: dict[int, int] = {}
        # The rules that hold an alternative or a repetition, with their terminals.
        self.busy: dict[str, tuple] = {}
        for name in sorted(self.nonterminals):
            nodes = _nodes(rules[name])
            for node in nodes:
                if isinstance(node, Alternative):
                    key = self.number.setdefault(id(node), len(self.number))
                    self.alternatives.update((key, i) for i in range(len(node.alternatives)))
                elif isinstance(node, Repetition):
                    key = self.number.setdefault(id(node), len(self.number))
                    low, high = _bounds(node)
                    self.repetitions.update(
                        (key, count) for count in (0, 1, 2) if low <= count <= high)
            if any(isinstance(node, (Alternative, Repetition)) for node in nodes):
                terminals = [node for node in nodes if isinstance(node, (TerminalNode, CharSet))]
                self.busy[name] = (rules[name], terminals)
        self._kept: dict[tuple, frozenset | None] = {}
        self._steps = 0
        self.unmatched = 0
        self.ambiguous = 0

    def taken(self, tree) -> frozenset | None:
        """The options and iteration counts that the node `tree` takes in its rule, or None
        if its rule has neither or its children have no derivation."""
        name = tree.symbol.name()
        busy = self.busy.get(name)
        if busy is None:
            return None
        rule, terminals = busy
        kinds = []
        for child in tree.children:
            symbol = child.symbol
            if isinstance(symbol, NonTerminal):
                kinds.append(symbol.name())
            else:
                kinds.append(frozenset(id(node) for node in terminals if _fits(node, symbol)))
        key = (name, tuple(kinds))
        if len(kinds) <= KEPT and key in self._kept:
            return self._kept[key]
        self._steps = 0
        found = None
        try:
            for end, events in self._derive(rule, kinds, 0):
                if end == len(kinds):
                    found = events
                    break
        except TooHard:
            pass
        if found is None:
            self.unmatched += 1
        if len(kinds) <= KEPT:
            self._kept[key] = found
        return found

    def _derive(self, node, kinds, at):
        """Each way `node` derives the children from `at` on: where it ends, and the options
        and iteration counts it takes. Options come in the order they are written and a
        repetition is tried at its longest first."""
        self._steps += 1
        if self._steps > STEPS:
            raise TooHard
        if isinstance(node, NonTerminalNode):
            if at < len(kinds) and kinds[at] == node.symbol.name():
                yield at + 1, frozenset()
        elif isinstance(node, (TerminalNode, CharSet)):
            if at < len(kinds) and isinstance(kinds[at], frozenset) and id(node) in kinds[at]:
                yield at + 1, frozenset()
        elif isinstance(node, Alternative):
            key = self.number[id(node)]
            for index, option in enumerate(node.alternatives):
                for end, events in self._derive(option, kinds, at):
                    yield end, events | {("a", key, index)}
        elif isinstance(node, Concatenation):
            yield from self._sequence(node.nodes, 0, kinds, at)
        elif isinstance(node, Repetition):
            yield from self._repeated(node, kinds, at)

    def _sequence(self, nodes, index, kinds, at):
        if index == len(nodes):
            yield at, frozenset()
            return
        for middle, first in self._derive(nodes[index], kinds, at):
            for end, rest in self._sequence(nodes, index + 1, kinds, middle):
                yield end, first | rest

    def _repeated(self, node, kinds, at):
        key = self.number[id(node)]
        low, high = _bounds(node)
        ways: list = []  # the derivations still to try of each iteration taken
        ends = [at]
        events: list = []
        while True:
            while len(ways) < high:
                way = self._derive(node.node, kinds, ends[-1])
                step = next((s for s in way if s[0] > ends[-1]), None)
                if step is None:
                    break
                ways.append(way)
                ends.append(step[0])
                events.append(step[1])
            while True:
                if len(ways) >= low:
                    yield ends[-1], frozenset().union(*events) | {("r", key, min(len(ways), 2))}
                if not ways:
                    return
                way = ways.pop()
                ends.pop()
                events.pop()
                step = next((s for s in way if s[0] > ends[-1]), None)
                if step is not None:
                    ways.append(way)
                    ends.append(step[0])
                    events.append(step[1])
                    break


def _constraint_nodes(constraints):
    """Every constraint, with the ones nested in it, and each one's parent."""
    found = []

    def walk(constraint, parent):
        found.append((constraint, parent))
        for name in ("statement", "constraints", "constraint", "antecedent", "consequent"):
            inner = getattr(constraint, name, None)
            for item in inner if isinstance(inner, (list, tuple)) else [inner]:
                if isinstance(item, Constraint):
                    walk(item, constraint)

    for constraint in constraints:
        if isinstance(constraint, Constraint):
            walk(constraint, None)
    return found


class Worked:
    """The constraints that some output has put to work."""

    def __init__(self, constraints):
        self.nodes = _constraint_nodes(constraints)
        self.done: set[int] = set()
        self.bounds = {}
        parents = {id(parent) for _node, parent in self.nodes if parent is not None}
        for node, parent in self.nodes:
            if isinstance(node, RepetitionBoundsConstraint):
                self.bounds[node.repetition_id] = id(node)
            elif id(node) not in parents:
                # A statement works when it is evaluated on an instance.
                self._watch_instances(node)
            if parent is not None:
                # A quantifier or a connective works when what is under it is asked.
                self._watch_call(node, parent)

    def _watch_instances(self, node):
        combinations, done, key = node.combinations, self.done, id(node)

        def watched(*args, **kwargs):
            for combination in combinations(*args, **kwargs):
                done.add(key)
                yield combination

        node.combinations = watched

    def _watch_call(self, node, marked):
        fitness, done, key = node.fitness, self.done, id(marked)

        def watched(*args, **kwargs):
            done.add(key)
            return fitness(*args, **kwargs)

        node.fitness = watched

    def repetition(self, repetition_id):
        key = self.bounds.get(repetition_id)
        if key is not None:
            self.done.add(key)


def _helpers(directory):
    """Have the specification's Python code run from a file, so that coverage.py sees it."""
    path = os.path.join(directory, "helpers.py")
    run_code = spec_module.FandangoSpec.run_code

    def run_from_file(self, filename="<input_>"):
        if not self.code_text.strip() or os.path.exists(path):
            return run_code(self, filename)
        with open(path, "w") as fp:
            fp.write(self.code_text)
        dirname = os.path.dirname(filename)
        if dirname not in sys.path:
            sys.path.append(dirname)
        self.global_vars.update({"__name__": "__main__", "__file__": filename,
                                 "__package__": None, "__spec__": None})
        exec(compile(self.code_text, path, "exec"), self.global_vars)

    spec_module.FandangoSpec.run_code = run_from_file
    return path


def _holds(constraint, tree) -> bool:
    try:
        return bool(constraint.fitness(tree).success)
    except Exception:
        return False


def _number(path):
    digits = re.findall(r"\d+", os.path.basename(path))
    return int(digits[-1]) if digits else 0


def measure(spec, directory, stops):
    with tempfile.TemporaryDirectory() as scratch:
        scratch = os.path.realpath(scratch)
        helpers = _helpers(scratch)
        tracer = coverage.Coverage(branch=True, include=[helpers], data_file=None,
                                   config_file=False)
        tracer.start()
        with open(spec) as fp:
            grammar, constraints = parse(fp, use_cache=False)
        targets = Targets(grammar)
        worked = Worked(constraints)
        hard = [c for c in constraints if isinstance(c, Constraint)]
        nonterminals: set[str] = set()
        taken: set = set()
        chains: set[tuple[str, str, str]] = set()
        holders: collections.Counter = collections.Counter()
        outputs: set[bytes] = set()
        shapes: set[bytes] = set()
        # The distinct values taken per nonterminal, until it has as many as `values` counts.
        values: dict[str, set[bytes]] = {name: set() for name in targets.sizes}
        open_values = set(values)
        samples = valid = 0
        # Without an AT of 0 the outputs after the last AT are not read.
        last = None if not stops or 0 in stops else max(stops)

        def report():
            tracer.stop()
            lines = branches = (0, 0)
            if os.path.exists(helpers):
                out = os.path.join(scratch, "report.json")
                try:
                    # Coverage keeps the analysis of a file it reported on (`_analyze` is
                    # cached): without this, every report after the first repeated it.
                    analyze = getattr(coverage.Coverage, "_analyze", None)
                    if hasattr(analyze, "cache_clear"):
                        analyze.cache_clear()
                    tracer.json_report(morfs=[helpers], outfile=out, ignore_errors=True)
                    with open(out) as fp:
                        totals = json.load(fp)["totals"]
                    lines = (totals["covered_lines"], totals["num_statements"])
                    branches = (totals["covered_branches"], totals["num_branches"])
                except coverage.exceptions.CoverageException as error:
                    print(f"helper code: {error}", file=sys.stderr)
            tracer.start()
            alternatives = {(k, i) for kind, k, i in taken if kind == "a"}
            repetitions = {(k, i) for kind, k, i in taken if kind == "r"}
            print(json.dumps({
                "dir": directory, "samples": samples, "valid": valid,
                "outputs": len(outputs), "shapes": len(shapes),
                "nonterminals": (len(nonterminals & targets.nonterminals),
                                 len(targets.nonterminals)),
                "alternatives": (len(alternatives & targets.alternatives),
                                 len(targets.alternatives)),
                "repetitions": (len(repetitions & targets.repetitions),
                                len(targets.repetitions)),
                "constraints": (len(worked.done), len(worked.nodes)),
                "lines": lines, "branches": branches,
                "chains": (len(chains & targets.chains), len(targets.chains)),
                "held": [sum(low <= number <= high for number in holders.values())
                         for low, high in ((1, 1), (2, 3), (4, 9), (10, 99), (100, samples))],
                "values": (sum(min(len(values[name]), size)
                               for name, size in targets.sizes.items()),
                           sum(targets.sizes.values())),
                "unmatched": targets.unmatched,
            }), flush=True)

        for path in sorted(glob.glob(os.path.join(directory, "*.pickle")), key=_number):
            try:
                with open(path, "rb") as fp:
                    tree = pickle.load(fp)
            except (EOFError, pickle.UnpicklingError):
                # The file a run was writing when its time ran out.
                continue
            samples += 1
            outputs.add(hashlib.sha1(tree.to_bytes()).digest())
            shape = hashlib.sha1()
            mine: set = set()
            pending = [(tree, "", "")]
            while pending:
                node, parent, grandparent = pending.pop()
                if not isinstance(node.symbol, NonTerminal):
                    shape.update(b"t")
                    continue
                name = node.symbol.name()
                shape.update(f"({name}{len(node.children)}".encode())
                nonterminals.add(name)
                if name in open_values:
                    taken_values = values[name]
                    taken_values.add(_value(node))
                    if len(taken_values) >= targets.sizes[name]:
                        open_values.discard(name)
                if grandparent:
                    chains.add((grandparent, parent, name))
                for origin in node.origin_repetitions:
                    worked.repetition(origin[0])
                events = targets.taken(node)
                if events:
                    mine.update(events)
                pending.extend((child, name, parent) for child in node.children)
            shapes.add(shape.digest())
            taken |= mine
            holders.update(event for event in mine if (
                event[1:] in targets.alternatives if event[0] == "a"
                else event[1:] in targets.repetitions))
            valid += all([_holds(constraint, tree) for constraint in hard])
            if samples in stops:
                report()
                if samples == last:
                    break
        else:
            if samples not in stops:
                report()
        tracer.stop()


if __name__ == "__main__":
    sys.setrecursionlimit(100000)
    measure(sys.argv[1], sys.argv[2], {int(stop) for stop in sys.argv[3:]})
