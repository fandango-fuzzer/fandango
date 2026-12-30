"""
The partition sampler behind `--algorithm tablao`.

It infers a partition of a specification's valid inputs into classes from the grammar's choices,
the constraints' disjunctions and membership tests, and the repeated parts (`inference.py`),
prunes the classes whose constraints fold to false (`fold.py`), builds each class's members by
construction (`planner.py`, `producer.py`, `resolvers/`), with local search for the constraints
it cannot construct (`resolvers/local.py`), and draws inputs class by class (`sampler.py`).
"""

from fandango.evolution.algorithm.tablao.sampler import (
    PartitionSampler,
    TablaoAlgorithm,
)

__all__ = ["PartitionSampler", "TablaoAlgorithm"]
