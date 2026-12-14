"""OpenPredicate for Python.

OpenPredicate is a JSON filter language described by one JSON Schema and a specification
(https://openpredicate.tech/spec/). This package validates filters against the published grammar
and a resource's generated filter schema, and compiles them to SQLAlchemy Core with every operand
bound as a parameter.

The specification is the authority. Where this package and SPEC.md disagree, SPEC.md is right, and
the disagreement is a bug here.
"""

from importlib import resources as _resources
import json as _json

GRAMMAR_VERSION = "0.8.0"
"""The grammar version this release implements: the version in the schema's ``$id``."""


def grammar() -> dict:
    """The published grammar, ``open-predicate-schema.json``, as this release ships it."""
    text = _resources.files(__package__).joinpath("data/open-predicate-schema.json").read_text("utf-8")
    return _json.loads(text)


from .parse import parse_strict  # noqa: E402
from .problem import Problem  # noqa: E402
from .validate import Validator  # noqa: E402

__all__ = ["GRAMMAR_VERSION", "Problem", "Validator", "grammar", "parse_strict"]
