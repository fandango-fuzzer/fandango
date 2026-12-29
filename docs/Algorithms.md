---
jupytext:
  formats: md:myst
  text_representation:
    extension: .md
    format_name: myst
kernelspec:
  display_name: Python 3
  language: python
  name: python3
---

(sec:algorithms)=
# Choosing an Algorithm

Fandango has two algorithms to produce inputs from a spec.
You choose one with the option `--algorithm`:

* `--algorithm simple` is Fandango's [genetic algorithm](sec:genetic-algorithm). This is the default.
* `--algorithm tablao` is [Tablao](sec:tablao), which divides the valid inputs of a spec into classes and takes the classes in turns.

Both read the same specs, and every input they produce satisfies the constraints.
They differ in _which_ of the valid inputs you get, and in how fast you get them.

```{versionadded} 1.4
The option `--algorithm` and the Tablao algorithm are available in Fandango 1.4 and later.
```


(sec:genetic-algorithm)=
## The Genetic Algorithm

Fandango's genetic algorithm starts from a population of random inputs and _evolves_ them until they satisfy the constraints, as described in [](sec:solving-constraints).
It selects the inputs that come closest to satisfying the constraints, mutates them, and combines their parts.

Here are eight inputs for a spec of HTTP request lines, [`request.fan`](request.fan):

```{code-cell}
:tags: ["remove-input"]
!cat request.fan
```

```shell
$ fandango fuzz -f request.fan -n 8 --random-seed 1
```

```{code-cell}
:tags: ["remove-input"]
!fandango fuzz -f request.fan -n 8 --random-seed 1
assert _exit_code == 0
```

All of these are valid.
The spec allows for eight combinations of a method and a version, though, and chance decides which of them we get.
Some come several times, and others are missing.


(sec:tablao)=
## Tablao: Partition Testing

_Partition testing_ divides the inputs of a program into classes and tests every class.
Tablao {cite:p}`zamudio2027partition` does this for the language of a spec:

1. It infers the classes from the spec. An alternative in the grammar splits the inputs, and so does an `or` or an `in [...]` in the constraints. Classes that no input can satisfy are dropped.
2. It takes the classes in turns, so every class gets its first input before any class gets many.
3. It constructs an input for the class at hand. Where it can, it computes the fields that constraints determine, such as lengths and checksums, rather than searching for them.

This is what Tablao produces for the same spec:

```shell
$ fandango fuzz -f request.fan --algorithm tablao -n 8 --random-seed 1
```

```{code-cell}
:tags: ["remove-input"]
!fandango fuzz -f request.fan --algorithm tablao -n 8 --random-seed 1
assert _exit_code == 0
```

Now, each of the eight combinations occurs once.

In a Python program, set the algorithm with the `algorithm` argument of [`fuzz()`](sec:python-api):

```python
from fandango import Fandango

with open("request.fan") as spec:
    fan = Fandango(spec)

for tree in fan.fuzz(algorithm="tablao", desired_solutions=8):
    print(str(tree))
```


### Which One to Use

Use Tablao if

* you can run only a few inputs, and want them to differ in the choices the spec makes;
* your spec has many alternatives that chance alone rarely combines; or
* your constraints determine fields such as lengths and checksums.

Use the genetic algorithm if

* you use [soft constraints](sec:soft-constraints) (`--minimize` and `--maximize`) or [guidance by code coverage](sec:code-coverage). Tablao ignores these, and gives a warning;
* you want to start from inputs of your own with `--initial-population`. Tablao ignores this, too; or
* you [test protocols](sec:protocols). `fandango talk` always uses the genetic algorithm.

Tablao infers the classes before it produces its first input.
This takes less than a second for small specs, and some seconds for large ones.
Options that control the evolution, such as `--mutation-rate`, have no effect on Tablao.


### Writing Specs for Tablao

Tablao splits the inputs on the choices your spec makes.
A few habits help it:

* **Write a choice as a choice.** The alternatives in `<kind> ::= b"\x00" | b"\x01"` split the inputs, and so does the constraint `bytes(<kind>) in [b"\x00", b"\x01"]`. A range of characters does not.
* **Give each variant its own alternative** if you want it to be tested separately.
* **Compute a field with an equation.** From `bytes(<checksum>) == zlib.crc32(bytes(<payload>)).to_bytes(4, "big")`, Tablao computes the checksum directly.
* **Constrain the source, not the computed field.** To get an empty payload, write `len(bytes(<payload>)) == 0` rather than a condition on the field that holds its length. Otherwise, Tablao has to search for a matching payload, which takes longer.

By default, Tablao forms up to 32 classes, or more if a single choice has more alternatives.
Further choices then take turns within the classes.
A class with few inputs can repeat one of them.
