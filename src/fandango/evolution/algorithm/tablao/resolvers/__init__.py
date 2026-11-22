"""
Per-field value resolvers for the producer.

Each resolver fills one field of a derivation tree. Static analysis (FieldClassifier)
chooses which resolver a field gets; the producer runs them in dependency order, threading
a `GenerationContext`. A resolver returns the string value to place into the field, or
None to leave the field's freely-fuzzed value untouched.
"""

from fandango.evolution.algorithm.tablao.resolvers.aggregate import UniquenessResolver
from fandango.evolution.algorithm.tablao.resolvers.base import (
    CollectionResolver,
    GenerationContext,
    Resolver,
)
from fandango.evolution.algorithm.tablao.resolvers.derived import DerivedResolver
from fandango.evolution.algorithm.tablao.resolvers.domain import DomainResolver
from fandango.evolution.algorithm.tablao.resolvers.element import ElementDeriveResolver
from fandango.evolution.algorithm.tablao.resolvers.free import FreeResolver
from fandango.evolution.algorithm.tablao.resolvers.reference import ReferenceResolver
from fandango.evolution.algorithm.tablao.resolvers.residual import ResidualSolver

__all__ = [
    "CollectionResolver",
    "DerivedResolver",
    "DomainResolver",
    "ElementDeriveResolver",
    "FreeResolver",
    "GenerationContext",
    "ReferenceResolver",
    "ResidualSolver",
    "Resolver",
    "UniquenessResolver",
]
