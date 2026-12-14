"""Validating a filter in two stages, so that each rejection gets the right SPEC.md §8 condition."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from . import grammar
from .problem import Problem, escape, pointer

DEFAULT_LIMITS = {"maxDepth": 10, "maxClauses": 100, "maxSetLength": 1000}
"""SPEC.md §7's example limits, used when neither ``limits`` nor a capability document gives any."""

_LOGICAL = ("$and", "$or", "$nor")
_SETS = ("$in", "$nin", "$hasAll")
_LIKE = re.compile(r"^\$n?i?like$")


def _all_errors(errors: Iterable[ValidationError]) -> list[ValidationError]:
    """Every error, with those nested in an ``anyOf`` or ``oneOf`` context flattened in order."""
    out: list[ValidationError] = []
    for error in errors:
        out.append(error)
        if error.context:
            out.extend(_all_errors(error.context))
    return out


def _extra_members(error: ValidationError) -> list[str]:
    """The members an ``additionalProperties: false`` rejected. jsonschema reports them only in
    its message, so recompute them from the schema."""
    if not isinstance(error.instance, dict):
        return []
    named = error.schema.get("properties", {})
    patterns = [re.compile(p) for p in error.schema.get("patternProperties", {})]
    return [k for k in error.instance if k not in named and not any(p.search(k) for p in patterns)]


def _measure(node: Any, depth: int = 1) -> tuple[int, int]:
    """Nesting depth and clause count (§7). A clause is a field constraint or a logical operator."""
    deepest, clauses = depth, 0
    if isinstance(node, dict):
        for key, member in node.items():
            clauses += 1
            nested = member if key in _LOGICAL else [member] if key == "$not" else []
            for inner in nested if isinstance(nested, list) else []:
                d, c = _measure(inner, depth + 1)
                deepest, clauses = max(deepest, d), clauses + c
    return deepest, clauses


def _longest_set(node: Any, path: tuple = ()) -> tuple[int, tuple]:
    longest: tuple[int, tuple] = (0, ())
    if isinstance(node, dict):
        for key, member in node.items():
            here = (*path, key)
            if key in _SETS and isinstance(member, list) and len(member) > longest[0]:
                longest = (len(member), here)
            inner = _longest_set(member, here)
            longest = inner if inner[0] > longest[0] else longest
    elif isinstance(node, list):
        for n, member in enumerate(node):
            inner = _longest_set(member, (*path, n))
            longest = inner if inner[0] > longest[0] else longest
    return longest


def _well_escaped(pattern: str) -> bool:
    """§5.5: a backslash escapes the next character, which must be ``%``, ``_`` or ``\\``."""
    i = 0
    while i < len(pattern):
        if pattern[i] == "\\":
            if i + 1 == len(pattern) or pattern[i + 1] not in "%_\\":
                return False
            i += 1
        i += 1
    return True


def _bad_like(node: Any, path: tuple = ()) -> tuple | None:
    if isinstance(node, dict):
        for key, member in node.items():
            if _LIKE.match(key) and isinstance(member, str) and not _well_escaped(member):
                return (*path, key)
            found = _bad_like(member, (*path, key))
            if found:
                return found
    elif isinstance(node, list):
        for n, member in enumerate(node):
            found = _bad_like(member, (*path, n))
            if found:
                return found
    return None


class Validator:
    """Validates filters for one resource.

    ``filter_schema`` is the resource's generated filter schema (the output of
    ``npx @open-predicate/open-predicate <resource.schema.json>``). Without one, only the published
    grammar is checked, which accepts any field and every operator. ``capabilities`` is the
    matching §2.2 capability document: its ``limits`` and ``profiles`` are used if given.

    ``pointer_prefix`` is where the filter sits in the request body, for the pointers in problems.
    """

    def __init__(
        self,
        filter_schema: Mapping[str, Any] | None = None,
        *,
        capabilities: Mapping[str, Any] | None = None,
        limits: Mapping[str, int] | None = None,
        pointer_prefix: str = "/filter",
    ) -> None:
        checker = Draft202012Validator.FORMAT_CHECKER
        self._grammar = Draft202012Validator(grammar(), format_checker=checker)
        self._resource = Draft202012Validator(dict(filter_schema), format_checker=checker) if filter_schema else None
        self._limits = {**DEFAULT_LIMITS, **(capabilities or {}).get("limits", {}), **(limits or {})}
        self._profiles = list((capabilities or {}).get("profiles", []))
        self._fields = [k for k in (filter_schema or {}).get("properties", {}) if not k.startswith("$")]
        self._prefix = pointer_prefix

    def validate(self, filter: Any) -> Problem | None:
        """The first problem with ``filter``, or ``None`` if it may be evaluated."""
        try:
            self.check(filter)
        except Problem as problem:
            return problem
        return None

    def check(self, filter: Any) -> None:
        """Raises the first ``Problem`` with ``filter``."""
        at = lambda path: pointer(list(path), self._prefix)  # noqa: E731

        # 1. The published grammar. Whatever fails it is malformed: a misspelled operator, a
        # wrong shape. The generated schema cannot tell `$eqq` from an operator it does not
        # offer, since both are a `$` member it does not allow, and §8 needs them told apart.
        errors = _all_errors(self._grammar.iter_errors(filter))
        if errors:
            extra = next((e for e in errors if e.validator == "additionalProperties" and _extra_members(e)), None)
            if extra:
                name = _extra_members(extra)[0]
                raise Problem("malformed-query", f"{name} is not an OpenPredicate operator.", at((*extra.absolute_path, name)))
            deepest = max(errors, key=lambda e: len(e.absolute_path))
            raise Problem("malformed-query", f"Not a well-formed OpenPredicate filter: {deepest.message}.", at(deepest.absolute_path))

        # 2. The §7 limits, before any work proportional to the filter.
        depth, clauses = _measure(filter)
        if depth > self._limits["maxDepth"] or clauses > self._limits["maxClauses"]:
            raise Problem(
                "query-too-complex",
                f"The filter is {depth} deep with {clauses} clauses; the limits are "
                f"{self._limits['maxDepth']} and {self._limits['maxClauses']}.",
                self._prefix,
            )
        length, where = _longest_set(filter)
        if length > self._limits["maxSetLength"]:
            raise Problem("query-too-complex", f"A set of {length} members; the limit is {self._limits['maxSetLength']}.", at(where))

        # 3. The resource's generated schema. A disallowed `$` member is an operator this
        # endpoint does not offer, any other disallowed member a path it does not expose, and
        # anything else an operand outside the field's domain.
        if self._resource is not None:
            errors = _all_errors(self._resource.iter_errors(filter))
            if errors:
                self._raise_resource(errors, at)

        # 4. The one §5.5 rule a schema cannot state.
        bad = _bad_like(filter)
        if bad:
            raise Problem("invalid-operand", f"{bad[-1]}: a \\ may only escape %, _ or \\.", at(bad))

    def _raise_resource(self, errors: list[ValidationError], at) -> None:
        rejected = next((e for e in errors if e.validator == "additionalProperties" and _extra_members(e)), None)
        if rejected:
            name = _extra_members(rejected)[0]
            where = at((*rejected.absolute_path, name))
            if name.startswith("$") and not name.startswith("$$"):
                offered = f" This endpoint offers {', '.join(self._profiles)}." if self._profiles else ""
                raise Problem("unsupported-operator", f"{name} is not available on this field.{offered}", where)
            # The filter level that refused it lists what may be named there: the record's paths, or,
            # inside a quantifier, the members of that array's elements as written there (§3.5, §8).
            here = [k for k in (rejected.schema.get("properties") or {}) if not k.startswith("$")]
            raise Problem("unknown-field", f'"{name}" is not a queryable path.', where, queryableFields=here or self._fields)
        deepest = max(errors, key=lambda e: len(e.absolute_path))
        path = deepest.absolute_path
        here = [e for e in errors if e.absolute_path == path]
        accepted: list[Any] = []
        for e in here:
            for value in [e.validator_value] if e.validator == "const" else e.validator_value if e.validator == "enum" else []:
                if value not in accepted:
                    accepted.append(value)
        reason = next((e for e in here if e.validator not in ("anyOf", "oneOf")), deepest)
        where = "/".join(escape(p) for p in path)
        if accepted:
            detail = f"/{where} must be one of: {', '.join(json.dumps(v) for v in accepted)}."
            raise Problem("invalid-operand", detail, at(path), accepted=accepted)
        raise Problem("invalid-operand", f"/{where}: {reason.message}.", at(path))
