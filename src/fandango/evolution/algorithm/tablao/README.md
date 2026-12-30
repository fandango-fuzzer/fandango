# Tablao

`--algorithm tablao` infers a partition of a specification's valid inputs into classes and
generates inputs class by class. It has three parts.

## Partition

`inference.py` derives the classes from the specification alone.

- **Lifting.** First, `lift.py` moves each hard constraint that restricts one field to literal
  values (`bytes(<x>) in [...]`, an `or` of equalities) into the field's rule, so a choice
  written as a constraint is a choice of the grammar.
- **Counts.** A choice whose alternatives hold one element repeated 0, 1, ..., m times behind a
  header of their count (`<h0> | <h1> <item> | ... | <h4> <item>{4} | <long>`) chooses a count
  among them: they become one helper choice before inference (`count_groups`), so the choice
  splits by structure and the count is drawn inside the class.
- **Categories.** A nonterminal that occurs exactly once in every input and chooses between
  alternatives (PNG's `<interlace> ::= b'\x00' | b'\x01'`) is a category; so is each disjunction
  and membership test of the hard constraints (`analyzer.py`, `decompose.py`: parenthesized
  `or`s and `in [...]` sets of at most `MAX_ENUMERATION` (8) values are split into modes).
  Structural choices come first, outermost first, then enumerations of at most `MAX_ENUMERATION`
  literal values, smallest first. An enumeration the constraints test in their cases (TGA's
  image type in `(1, 9)`) ranks with the structural choices of its depth, after them, the most
  tested first, so a flat list of its values splits as a choice between helper groups does. A
  choice that selects a value rather than a structure ranks as an enumeration does
  (`value_choices`): its alternatives are flat lexemes, literals and value bytes with no choice
  inside (CBOR's argument in the initial byte or in 1, 2, 4 or 8 more, XML's `b'>' | <s> b'>'`),
  or hold one structure in different numbers or spellings (an array of one to four items), and
  no constraint ties it to a field outside it (a table and the header flag that states its
  length). A choice whose alternatives can derive the same string is not split, so classes stay
  disjoint, nor is a choice the constraints compute from choices already split (a header flag
  that says whether an optional part is present).
- **Presence.** Where a bounded recursion is unrolled into one choice per level (JSON's
  `<value2>` to `<value4>`), the deepest level an input holds a container of is a category
  (`presence_chains`), ranked with the outermost structural choices: one class per level,
  whose grammar lacks the deeper levels' containers (`absent`), and one without any.
- **Repeated choices.** A choice between structures that an input can hold several times or not
  at all (TAR's member type) is a category once no other is left, split by homogeneity: one
  class per alternative that every occurrence takes, built from the grammar specialized to it,
  and one for the rest (none, a mix, or an alternative the budget left without a class). Where
  the choice occurs once in each element of an exactly-once list, the list's elements decide.
  Inside a homogeneous class the choices below the fixed alternative are categories of the input
  (JSON's escape kind), and so are its small literal enumerations. A recursive choice, which no
  input takes at every occurrence, is split by its first occurrence instead: the producer gives
  it the class's alternative, the other occurrences keep the grammar's mix, and the repeated
  choices inside are its parts, not categories. A choice that fuzzed inputs hold less than half
  the time is not split.
- **Lexical choices.** A repeated choice between flat tokens (a string's character kind) is
  split in a structure only after its structural repeated choices, and selected pairwise only
  while the classes fill at most half the budget.
- **Optional parts.** Then an optional part of a split first occurrence (TAR's ustar prefix) is
  a category, absent or present, and so is a small literal enumeration it holds once (TAR's
  device type flag), one class per value (`_optional_parts`).
- **Slots and forms.** Choices alike up to their spellings, none derived from another, are
  parallel slots of one structure (sections alike up to their names). The containers of one
  alternative across the slots form a level, and the richest level some slot takes is a
  category, built as the deepest level of nesting is. A choice between a plain and a marked form
  that every level of the nesting offers (a line break inside an array) gives a category of two
  classes: no value takes a marked form (the grammar without them), or some value does.
- **Classes.** A class fixes one choice per category and one constraint mode. A mode that
  `fold.py` partially evaluates to false inside a structure is empty and dropped. Folding also
  turns couplings such as a TGA pixel row's length, a function of the header's width and pixel
  depth, into constants the planner builds directly, and decides a subexpression over fields with
  at most eight literal values case by case (`literal_values`: a helper such as `is_directory`
  that the analysis cannot read). Classes are added while they fit the budget,
  `DEFAULT_MAX_CLASSES` (32) raised to the class count of the largest category. A choice beyond
  the budget is added by pairwise selection: every pair of its choices with an earlier category's
  choices occurs in some class. The choices a structure selects no class for share one rest class,
  so every input stays in some class; a category without room for the rest classes stays unsplit.
  Within a structure, a mode is dropped if it folds to all the constraints of an earlier one:
  its class would be empty. A choice whose alternatives lack the fields that tell the modes
  apart (the kinds of an AR archive, each with a padding rule of its own) is counted with the
  modes of each alternative. If only that count fits the budget, two alternatives are ambiguous
  only if a valid input of one can be read as a valid input of the other.
  Last, a membership in a few literal values that folding leaves plain in a structure (BMP's
  colour masks) splits into one mode per value there, while the budget holds them.
- **Trials.** Each final class gets a few constructive trials and is dropped if none satisfies
  its mode, or if its first draws all fail to build. A class with residual fields whose draws
  build but miss its mode is kept (its search may have failed by chance), and the sampler
  retires it if its first eight outputs miss the mode too.
- **Overlap.** Modes need not exclude each other. An input that satisfies an earlier class's
  mode belongs to that class (first match), so the classes partition the generated inputs.

## Conditioning

Each class has a generation plan (`planner.py`): its fields classified by how a constraint
determines them (`classifier.py`, `dependencies.py`) and ordered so that every field follows
its sources. The producer (`producer.py`) fuzzes a skeleton from the class's grammar and fills
the fields in order with the resolvers of `resolvers/`: values drawn from a domain, values
derived from other fields (lengths, checksums, offsets), copied references, fitted lengths,
per-element derivations and uniqueness. Constraints none of them can construct are residual
and met by direct moves first (`resolvers/construct.py`: a field built at a length, or set to
a value, under which a broken arithmetic constraint holds, inside a `forall` for one
occurrence at a time), then by local search on the
residual subtrees (`resolvers/local.py`, guided by the branch distances of `distance.py`);
derived fields are recomputed afterwards. The search gets few steps in a class where neither
ever solved a draw. Direct moves also change the fields that state a
length no value of another field has. A constraint without `forall` compares every occurrence
of one field with every occurrence of the others, so where an equality needs it, the later
occurrences of its sources become copies of the first (`align_sources`). A bounded repetition
of structured elements draws its count uniformly from its bounds unless a residual constraint
reads it (`repetition.py`), and a field of constrained length picks an alternative in
proportion to the strings of that length it derives (`counting.py`).

A function that both makes and checks a field (`bytes(<start>) == repair(<start>)`, `repairs.py`)
runs before the counts are settled, and again until it returns the field as it is. What it returns
is read back along the tree it was given (`reread.py`), and parsed only if that does not get
through. A draw that it moves to another class is given up at once. If it fails on every draw, inference stops early and
the error names the reason: it raises, returns what the grammar does not derive, or changes its
own output.

## Allocation

The sampler (`sampler.py`) gives the classes that still yield new inputs equal turns; a class
retires after two duplicate outputs and 32 duplicate draws in a row. A round takes the classes
breadth-first over their choices (`breadth_first`): every alternative of the first category has
a turn before any has a second, and so on within each alternative. Within a class, the small
literal enumerations that every input holds once, that inference left unsplit and that the plan
does not compute take their values in turn (`inference.value_turns`): the class's n-th turn
gives the first its (n mod k)-th of k values, and the others count from the class's rank in the
round, so the classes of one round take different values of them (`producer.turn_values`).
The categories inference found but the budget blocked take turns the same way after the
class's own draw (`inference.base_turns`): a choice every input holds once takes each
alternative, and a choice held several times, or a family of copies, takes its least
alternative (the shortest derivation) at every occurrence. Each output is the best of up to
four draws of its class (twelve while all belong to earlier
classes or miss a constraint): a draw known to miss a constraint last, an unseen serialization
first, then the value distance from the class's latest 32 outputs, or from the run's latest 32
before the class has any, as in adaptive random testing (`diversity.py`, over each output's
first 512 terminal values). Grammar features (productions, k-paths) stay out of that score, as they
favour the largest candidate; an unseen draw with new features is taken at once when draws
average 2000 tree nodes or more. One `random.seed` fixes a run.

## Options and ablations

Every component is on by default, and each option turns one off. Pass them to `PartitionSampler`,
or to `fuzz()` as `tablao_options={"use_turns": False}`.

| option | component |
|---|---|
| `max_classes=1`, `max_modes=1`, `use_value_turns=False` | the partition: the whole specification is one class, so each input's class is left to chance and adaptive random testing spreads the inputs over the whole space |
| `use_turns=False` | turns: each input's class is drawn by chance with the probability Fandango's grammar fuzzer gives it (`natural_weights`), no class retires, and the enumerations a class leaves free stay to chance |
| `use_fold=False` | partial evaluation of modes |
| `use_local_search=False` | local search (re-fuzzing instead) |
| `use_art=False` | value distance in candidate choice (structural novelty instead) |
| `use_count_weights=False` | counted alternatives |
| `use_pairwise=False` | pairwise selection beyond the budget |
| `use_repetitions=False` | counts drawn from their bounds |
| `use_presence=False` | the deepest level of nesting as a category |
| `use_optional=False` | optional parts and enumerations of a first occurrence as categories |
| `use_slots=False` | the richest level of structure parallel slots hold as a category |
| `use_families=False` | a choice of numbered sibling copies (`<entry1>` to `<entry4>`) split by the alternative every copy takes |
| `use_forms=False` | whether some value takes a marked form every level offers, as a category |
| `use_homogeneous=False` | homogeneous repeated choices (first occurrence instead) |
| `use_tokens=False` | lexical repeated choices last, and alone under the half-budget rule |
| `use_cases=False` | folding over a field's few literal values case by case |
| `use_members=False` | memberships that folding leaves plain as modes |
| `use_lift=False` | enumerating constraints moved into the grammar before inference |
| `use_value_turns=False` | small enumerations a class leaves unsplit take their values in turn within it |
| `use_values=False` | a choice that selects a value (a width, a count, a spelling) ranked with the enumerations |
| `use_counts=False` | a hand-unrolled repetition grouped into one structure whose count is drawn inside it |
| `use_run_memory=False` | a class's candidates before its first output measured against the run's latest outputs |
| `use_blocked_turns=False` | the categories the budget blocks take turns within each class |
| `max_classes=16`, `64` | class budget (default 32, raised to the largest category; a given budget is not raised) |

## Use

```bash
fandango fuzz -f spec.fan --algorithm tablao -n 1000 --random-seed 0
```

```python
from fandango.evolution.algorithm.tablao import PartitionSampler

sampler = PartitionSampler(grammar, constraints)
for tree in sampler.generate(1000):
    ...
sampler.labels  # the classes
sampler.inference  # what inference found (categories split, classes dropped, overlaps)
```

## Modules

| module | role |
|---|---|
| `sampler.py` | `PartitionSampler`, `TablaoAlgorithm` (the `--algorithm tablao` adapter) |
| `inference.py`, `lift.py`, `analyzer.py`, `decompose.py`, `fold.py` | the partition |
| `planner.py`, `plan.py`, `classifier.py`, `dependencies.py` | generation plans |
| `producer.py`, `generators.py`, `resolvers/` | construction |
| `resolvers/construct.py` | direct moves for arithmetic constraints |
| `distance.py`, `resolvers/local.py` | local search |
| `repetition.py`, `counting.py`, `diversity.py` | counts, weights and value distance |

Tests are in `tests/tablao/`.
