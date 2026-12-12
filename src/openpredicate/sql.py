"""Compiling a filter to an SQLAlchemy Core WHERE clause, with every operand bound.

    from openpredicate.sql import Binding, compile_filter

    binding = Binding(
        fields=["name", "status", "microchip", "shelter.*"],   # what a filter may name (§3.5)
        document=pets.c.doc,                                   # a JSON column holding each record
        columns={"status": pets.c.status},                     # paths promoted to typed columns
    )
    rows = conn.execute(select(pets).where(compile_filter(filter, binding)))

SQL's NULL carries UNKNOWN (SPEC.md §4.1): a comparison with NULL is NULL, NOT NULL is NULL, and
a WHERE clause keeps only TRUE. So three-valued logic comes from SQL, and what the compiler adds is
the type guards §4.3 asks for, the missing-versus-null distinction of §4.2, and `$unknownAs`.

Documents are read with SQLite's JSON functions (``json_type``, ``json_extract``). Operands and JSON
paths are always bound parameters (§7); a path not in ``fields`` is ``unknown-field``.

Run ``validate.Validator`` first. This module assumes a filter the grammar accepts.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Boolean, ColumnElement, Float, Integer, Numeric, String, and_, bindparam, case, false, func, literal, not_, null, or_

from .problem import Problem, escape

PROFILES = {
    "core": {"$and", "$or", "$nor", "$not", "$eq", "$ne", "$in", "$nin", "$gt", "$gte", "$lt", "$lte", "$exists", "$isNull", "$unknownAs"},
}
IMPLEMENTED = ("core",)
"""The profiles this compiler implements in full (§2.1)."""


def parse_path(path: str) -> list[str | int]:
    """SPEC.md §3.2: keys split on ``.``, ``\\.`` a literal dot, a leading ``$$`` a literal ``$``,
    and ``[n]`` an index."""
    segments: list[str | int] = []
    key = ""
    i = 1 if path.startswith("$$") else 0
    while i < len(path):
        ch = path[i]
        if ch == "\\" and path[i + 1 : i + 2] == ".":
            key += "."
            i += 1
        elif ch == ".":
            if key:
                segments.append(key)
            key = ""
        elif ch == "[":
            if key:
                segments.append(key)
            key = ""
            end = path.index("]", i)
            segments.append(int(path[i + 1 : end]))
            i = end
        else:
            key += ch
        i += 1
    if key:
        segments.append(key)
    return segments


def _key_form(segments: list[str | int]) -> str:
    """The allowlist form of a path: its keys, escaped and joined with ``.``; indexes dropped."""
    keys = [s.replace(".", "\\.") for s in segments if isinstance(s, str)]
    if keys and keys[0].startswith("$"):
        keys[0] = "$" + keys[0]
    return ".".join(keys)


def _class_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    return "array" if isinstance(value, list) else "object"


def _column_class(column: ColumnElement) -> str:
    t = column.type
    if isinstance(t, Boolean):
        return "boolean"
    if isinstance(t, (Integer, Float, Numeric)):
        return "number"
    if isinstance(t, String):
        return "string"
    raise TypeError(f"column {column} must be a string, number or boolean column, not {t}")


@dataclass(frozen=True)
class Binding:
    """Where each queryable path is stored.

    ``fields`` is the set of paths a filter may name, and it is required: an allowlist nobody
    configured is an allowlist that allows everything (§3.5, §7). An entry ending in ``.*`` exposes
    every path under it. ``columns`` maps paths to typed columns; every other allowed path is read
    from ``document``, a JSON column holding the whole record.
    """

    fields: Iterable[str]
    document: ColumnElement | None = None
    columns: Mapping[str, ColumnElement] = field(default_factory=dict)

    def allows(self, segments: list[str | int]) -> bool:
        form = _key_form(segments)
        allowed = set(self.fields)
        if form in allowed:
            return True
        return any(entry.endswith(".*") and (form == entry[:-2] or form.startswith(entry[:-1])) for entry in allowed)


class _Document:
    """A path read out of a JSON document column, with SQLite's JSON functions."""

    def __init__(self, document: ColumnElement, segments: list[str | int], label: str) -> None:
        parts = ["$"]
        for s in segments:
            if isinstance(s, int):
                parts.append(f"[{s}]")
            elif '"' in s:
                raise Problem("unknown-field", f"{label}: a key containing a double quote cannot be addressed here.", "")
            else:
                parts.append(f'."{s}"')
        path = bindparam(None, "".join(parts), type_=String, unique=True)
        self.type = func.json_type(document, path)
        self.value = func.json_extract(document, path)
        self.typed = None  # a document can hold anything

    def unknown(self) -> ColumnElement:
        """Absent, or null: what makes most operators UNKNOWN (§4.2)."""
        return or_(self.type.is_(None), self.type == "null")

    def is_class(self, klass: str) -> ColumnElement:
        names = {"string": ["text"], "number": ["integer", "real"], "boolean": ["true", "false"], "null": ["null"]}[klass]
        return self.type.in_(names)


class _Column:
    """A path promoted to a typed column. NULL stands for both absent and null, so ``$exists``
    cannot be answered and is rejected (§4.2); ``$isNull`` reports NULL as null."""

    def __init__(self, column: ColumnElement) -> None:
        self.value = column
        self.typed = _column_class(column)

    def unknown(self) -> ColumnElement:
        return self.value.is_(None)


class _Compiler:
    def __init__(self, binding: Binding, profiles: Iterable[str], prefix: str) -> None:
        self.binding = binding
        self.prefix = prefix
        unknown = set(profiles) - set(IMPLEMENTED)
        if unknown:
            raise ValueError(f"this compiler does not implement {', '.join(sorted(unknown))}")
        self.operators = set().union(*(PROFILES[p] for p in profiles))

    def at(self, path: tuple) -> str:
        return self.prefix + "".join(f"/{escape(p)}" for p in path)

    def offered(self, op: str, path: tuple) -> None:
        if op not in self.operators:
            raise Problem("unsupported-operator", f"{op} is not offered here.", self.at(path))

    # -- filters --------------------------------------------------------------------------------

    def filter(self, node: Mapping[str, Any], path: tuple = ()) -> ColumnElement:
        parts = []
        for key, member in node.items():
            here = (*path, key)
            if key in ("$and", "$or", "$nor"):
                self.offered(key, here)
                inner = [self.filter(m, (*here, n)) for n, m in enumerate(member)]
                parts.append(and_(*inner) if key == "$and" else or_(*inner) if key == "$or" else not_(or_(*inner)))
            elif key == "$not":
                self.offered(key, here)
                parts.append(not_(self.filter(member, here)))
            elif key.startswith("$") and not key.startswith("$$"):
                raise Problem("malformed-query", f"{key} is not a logical operator.", self.at(here))
            else:
                parts.append(self.constraint(self.accessor(key, here), member, here))
        return and_(*parts) if len(parts) != 1 else parts[0]

    def accessor(self, key: str, path: tuple):
        segments = parse_path(key)
        if not self.binding.allows(segments):
            raise Problem("unknown-field", f'"{key}" is not a queryable path.', self.at(path), queryableFields=sorted(self.binding.fields))
        if key in self.binding.columns:
            return _Column(self.binding.columns[key])
        if self.binding.document is None:
            raise Problem("unknown-field", f'"{key}" is not stored anywhere this endpoint can read.', self.at(path))
        return _Document(self.binding.document, segments, key)

    # -- constraints ----------------------------------------------------------------------------

    def constraint(self, acc, node: Any, path: tuple) -> ColumnElement:
        if not isinstance(node, dict):
            return self.eq(acc, node, path)  # §5.1: a bare scalar is $eq
        parts = []
        for op, operand in node.items():
            if op == "$unknownAs":
                self.offered(op, (*path, op))
                continue
            here = (*path, op)
            self.offered(op, here)
            parts.append(self.operator(acc, op, operand, here))
        clause = and_(*parts) if len(parts) != 1 else parts[0]
        if "$unknownAs" in node:
            # §4.6: resolves this constraint object's UNKNOWN, after any $not in it.
            clause = func.coalesce(clause, literal(bool(node["$unknownAs"]), Boolean))
        return clause

    def operator(self, acc, op: str, operand: Any, path: tuple) -> ColumnElement:
        if op == "$eq":
            return self.eq(acc, operand, path)
        if op == "$ne":
            return not_(self.eq(acc, operand, path))
        if op in ("$in", "$nin"):
            members = or_(*[self.eq(acc, m, (*path, n)) for n, m in enumerate(operand)])
            return members if op == "$in" else not_(members)
        if op in ("$gt", "$gte", "$lt", "$lte"):
            return self.order(acc, op, operand, path)
        if op == "$exists":
            if isinstance(acc, _Column):
                raise Problem("unsupported-operator", "$exists cannot be answered for a column, which stores absent and null alike.", self.at(path))
            return acc.type.is_not(None) if operand else acc.type.is_(None)
        if op == "$isNull":
            if isinstance(acc, _Column):
                return acc.value.is_(None) if operand else acc.value.is_not(None)
            is_null = acc.type == "null" if operand else acc.type != "null"
            return case((acc.type.is_(None), null()), else_=is_null)
        if op == "$not":
            return not_(self.constraint(acc, operand, path))  # §5.13
        raise Problem("unsupported-operator", f"{op} is not implemented here.", self.at(path))

    def eq(self, acc, operand: Any, path: tuple) -> ColumnElement:
        """§5.1, §4.2, §4.3: absent is UNKNOWN; null is UNKNOWN unless the operand is null; a
        different type is FALSE."""
        klass = _class_of(operand)
        if klass in ("array", "object"):
            raise Problem("unsupported-operator", "Comparing with an array or object operand is not supported by this backend.", self.at(path))
        if isinstance(acc, _Column):
            if klass == "null":
                return acc.value.is_(None)
            self.check_class(acc, klass, path)
            return acc.value == literal(operand)
        if klass == "null":
            return case((acc.type.is_(None), null()), else_=acc.type == "null")
        if klass == "boolean":
            compared = acc.type == ("true" if operand else "false")
        else:
            compared = case((acc.is_class(klass), acc.value == literal(operand)), else_=false())
        return case((acc.unknown(), null()), else_=compared)

    def order(self, acc, op: str, operand: Any, path: tuple) -> ColumnElement:
        """§5.2: defined for two numbers or two strings, otherwise UNKNOWN. SQLite compares text
        byte by byte in UTF-8, which is Unicode code point order."""
        klass = _class_of(operand)
        compare = {"$gt": "__gt__", "$gte": "__ge__", "$lt": "__lt__", "$lte": "__le__"}[op]
        if klass not in ("number", "string"):
            return null()
        if isinstance(acc, _Column):
            self.check_class(acc, klass, path)
            return getattr(acc.value, compare)(literal(operand))
        return case((acc.is_class(klass), getattr(acc.value, compare)(literal(operand))), else_=null())

    def check_class(self, acc: _Column, klass: str, path: tuple) -> None:
        # §4.3: an operand a typed column could never hold is rejected at the boundary.
        if klass != acc.typed:
            raise Problem("invalid-operand", f"This field holds a {acc.typed}; got a {klass}.", self.at(path))


def compile_filter(
    filter: Mapping[str, Any],
    binding: Binding,
    *,
    profiles: Iterable[str] = IMPLEMENTED,
    pointer_prefix: str = "/filter",
) -> ColumnElement[bool]:
    """``filter`` as a WHERE clause. Raises ``Problem`` for a path ``binding`` does not allow, an
    operator outside ``profiles``, or an operand this backend cannot evaluate. Never drops a
    clause it cannot compile: that would widen the result set (§2.1)."""
    return _Compiler(binding, profiles, pointer_prefix).filter(filter)


__all__ = ["Binding", "IMPLEMENTED", "PROFILES", "compile_filter", "parse_path"]
