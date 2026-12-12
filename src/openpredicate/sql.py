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

Documents are read with SQLite's JSON functions (``json_type``, ``json_extract``, ``json_each``).
Operands and JSON paths are always bound parameters (§7); a path not in ``fields`` is
``unknown-field``.

Run ``validate.Validator`` first. This module assumes a filter the grammar accepts.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import (
    Boolean,
    ColumnElement,
    Float,
    Integer,
    Numeric,
    String,
    and_,
    bindparam,
    case,
    exists,
    false,
    func,
    literal,
    not_,
    null,
    or_,
    select,
    true,
)

from .problem import Problem, escape

PROFILES = {
    "core": {"$and", "$or", "$nor", "$not", "$eq", "$ne", "$in", "$nin", "$gt", "$gte", "$lt", "$lte", "$exists", "$isNull", "$unknownAs"},
    "strings": {"$like", "$nlike", "$ilike", "$nilike", "$startsWith", "$endsWith", "$contains"},
    "ranges": {"$between", "$nbetween"},
    "collections": {"$some", "$every", "$hasAll", "$size"},
}
IMPLEMENTED = ("core", "strings", "ranges", "collections")
"""The profiles this compiler implements in full (§2.1): those the generator offers by default."""

_ORDER = {"$gt": "__gt__", "$gte": "__ge__", "$lt": "__lt__", "$lte": "__le__"}
_JSON_TYPES = {"string": ["text"], "number": ["integer", "real"], "boolean": ["true", "false"], "null": ["null"], "array": ["array"], "object": ["object"]}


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
        elif ch in ".[":
            if key:
                segments.append(key)
            key = ""
            if ch == "[":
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


def _glob(pattern: str, fold: bool) -> str:
    """§5.5: a `$like` pattern as a GLOB pattern. SQLite's LIKE ignores ASCII case unless a pragma
    says otherwise, and GLOB never does, so GLOB is case-sensitive without configuring anything.
    The validator has already rejected malformed escapes."""
    out, i = [], 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\":
            i += 1
            ch = pattern[i]
            literal_ch = ch
        elif ch == "%":
            out.append("*")
            i += 1
            continue
        elif ch == "_":
            out.append("?")
            i += 1
            continue
        else:
            literal_ch = ch
        if fold:
            literal_ch = _ascii_lower(literal_ch)
        out.append(f"[{literal_ch}]" if literal_ch in "*?[" else literal_ch)
        i += 1
    return "".join(out)


def _ascii_lower(text: str) -> str:
    """SQLite's ``lower()``, which folds ASCII only: the two sides of `$ilike` have to agree."""
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in text)


@dataclass(frozen=True)
class Binding:
    """Where each queryable path is stored.

    ``fields`` is the set of paths a filter may name, and it is required: an allowlist nobody
    configured is an allowlist that allows everything (§3.5, §7). An entry ending in ``.*`` exposes
    every path under it. Paths inside a quantifier are named from the record:
    ``vaccinations.vaccine`` for ``{"vaccinations": {"$some": {"vaccine": ...}}}``. ``columns``
    maps paths to typed columns; every other allowed path is read from ``document``, a JSON column
    holding the whole record.
    """

    fields: Iterable[str]
    document: ColumnElement | None = None
    columns: Mapping[str, ColumnElement] = field(default_factory=dict)

    def allows(self, segments: list[str | int]) -> bool:
        form = _key_form(segments)
        allowed = set(self.fields)
        return form in allowed or any(e.endswith(".*") and (form == e[:-2] or form.startswith(e[:-1])) for e in allowed)


# -- accessors: where a value comes from ----------------------------------------------------------


class _Json:
    """A JSON value with a ``json_type`` and a ``json_extract``: a document path, or an element."""

    can_be_absent = True

    def __init__(self, type_: ColumnElement, value: ColumnElement, source: ColumnElement | None = None, path: Any = None) -> None:
        self.type = type_
        self.value = value
        self.source, self.path = source, path

    def unknown(self) -> ColumnElement:
        """Absent, or null: what makes most operators UNKNOWN (§4.2)."""
        return or_(self.type.is_(None), self.type == "null") if self.can_be_absent else self.type == "null"

    def is_class(self, klass: str) -> ColumnElement:
        return self.type.in_(_JSON_TYPES[klass])

    path_text = "$"

    def elements(self):
        """``json_each`` over this value, which must be an array."""
        args = (self.source, self.path) if self.path is not None else (self.source,)
        return func.json_each(*args).table_valued("value", "type").alias()

    def child(self, segment: str | int) -> _Json:
        """The member or element ``segment`` of this value, read from the same JSON."""
        return _at(self.source, self.path_text + _segment(segment, str(segment)))

    def length(self) -> ColumnElement:
        args = (self.source, self.path) if self.path is not None else (self.source,)
        return func.json_array_length(*args)

    def member_count(self) -> ColumnElement:
        args = (self.source, self.path) if self.path is not None else (self.source,)
        return select(func.count()).select_from(func.json_each(*args).table_valued("key").alias()).scalar_subquery()


def _segment(s: str | int, label: str) -> str:
    if isinstance(s, int):
        return f"[{s}]"
    if '"' in s:
        raise Problem("unknown-field", f"{label}: a key containing a double quote cannot be addressed here.", "")
    return f'."{s}"'


def _at(source: ColumnElement, path_text: str) -> _Json:
    path = bindparam(None, path_text, type_=String, unique=True)
    acc = _Json(func.json_type(source, path), func.json_extract(source, path), source, path)
    acc.path_text = path_text
    return acc


def _document(source: ColumnElement, segments: list[str | int], label: str) -> _Json:
    return _at(source, "$" + "".join(_segment(s, label) for s in segments))


class _Element(_Json):
    """One element of an array, inside a quantifier. It exists, so only null makes it UNKNOWN."""

    can_be_absent = False


class _Typed:
    """A value of a known class: a typed column, or an array's length. NULL stands for absent and
    null alike, so ``$exists`` cannot be answered and is rejected (§4.2)."""

    def __init__(self, value: ColumnElement, klass: str) -> None:
        self.value = value
        self.typed = klass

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

    def filter(self, node: Mapping[str, Any], path: tuple = (), scope: tuple[list, _Json] | None = None) -> ColumnElement:
        """A filter over the record, or, with ``scope``, over one element of an array (§5.9)."""
        parts = []
        for key, member in node.items():
            here = (*path, key)
            if key in ("$and", "$or", "$nor"):
                self.offered(key, here)
                inner = [self.filter(m, (*here, n), scope) for n, m in enumerate(member)]
                parts.append(and_(*inner) if key == "$and" else or_(*inner) if key == "$or" else not_(or_(*inner)))
            elif key == "$not":
                self.offered(key, here)
                parts.append(not_(self.filter(member, here, scope)))
            elif key.startswith("$") and not key.startswith("$$"):
                raise Problem("malformed-query", f"{key} is not a logical operator.", self.at(here))
            else:
                parts.append(self.constraint(self.accessor(key, here, scope), member, here, scope))
        return and_(*parts) if len(parts) != 1 else parts[0]

    def accessor(self, key: str, path: tuple, scope):
        segments = parse_path(key)
        outer = scope[0] if scope else []
        if not self.binding.allows([*outer, *segments]):
            raise Problem("unknown-field", f'"{key}" is not a queryable path.', self.at(path), queryableFields=sorted(self.binding.fields))
        if scope:
            acc = _document(scope[1].value, segments, key)  # §3.4: paths resolve against the element
            acc.segments = segments
            return acc
        if key in self.binding.columns:
            column = self.binding.columns[key]
            return _Typed(column, _column_class(column))
        if self.binding.document is None:
            raise Problem("unknown-field", f'"{key}" is not stored anywhere this endpoint can read.', self.at(path))
        acc = _document(self.binding.document, segments, key)
        acc.segments = segments
        return acc

    # -- constraints ----------------------------------------------------------------------------

    def constraint(self, acc, node: Any, path: tuple, scope=None) -> ColumnElement:
        if not isinstance(node, dict):
            return self.eq(acc, node, path)  # §5.1: a bare scalar is $eq
        parts = []
        for op, operand in node.items():
            here = (*path, op)
            self.offered(op, here)
            if op != "$unknownAs":
                parts.append(self.operator(acc, op, operand, here, scope))
        clause = and_(*parts) if len(parts) != 1 else parts[0]
        if "$unknownAs" in node:
            # §4.6: resolves this constraint object's UNKNOWN, after any $not in it.
            clause = func.coalesce(clause, literal(bool(node["$unknownAs"]), Boolean))
        return clause

    def operator(self, acc, op: str, operand: Any, path: tuple, scope) -> ColumnElement:
        if op == "$eq":
            return self.eq(acc, operand, path)
        if op == "$ne":
            return not_(self.eq(acc, operand, path))
        if op in ("$in", "$nin"):
            members = or_(*[self.eq(acc, m, (*path, n)) for n, m in enumerate(operand)])
            return members if op == "$in" else not_(members)
        if op in _ORDER:
            return self.order(acc, op, operand, path)
        if op == "$exists":
            if not isinstance(acc, _Json) or not acc.can_be_absent:
                raise Problem("unsupported-operator", "$exists cannot be answered here: absent and null are stored alike.", self.at(path))
            return acc.type.is_not(None) if operand else acc.type.is_(None)
        if op == "$isNull":
            if isinstance(acc, _Typed):
                return acc.value.is_(None) if operand else acc.value.is_not(None)
            is_null = acc.type == "null" if operand else acc.type != "null"
            return case((acc.type.is_(None), null()), else_=is_null) if acc.can_be_absent else is_null
        if op == "$not":
            return not_(self.constraint(acc, operand, path, scope))  # §5.13
        if op in ("$like", "$nlike", "$ilike", "$nilike"):
            return self.like(acc, op, operand)
        if op in ("$startsWith", "$endsWith", "$contains"):
            return self.substring(acc, op, operand)
        if op in ("$between", "$nbetween"):
            lo, hi = operand
            if _class_of(lo) != _class_of(hi):
                return null()  # §5.3: mixed-type bounds are UNKNOWN
            inside = and_(self.order(acc, "$gte", lo, path), self.order(acc, "$lte", hi, path))
            return inside if op == "$between" else not_(inside)
        if op in PROFILES["collections"]:
            return self.collection(acc, op, operand, path, scope)
        raise Problem("unsupported-operator", f"{op} is not implemented here.", self.at(path))

    # -- core -----------------------------------------------------------------------------------

    def eq(self, acc, operand: Any, path: tuple) -> ColumnElement:
        """§5.1, §4.2, §4.3: absent is UNKNOWN; null is UNKNOWN unless the operand is null; a
        different type is FALSE."""
        klass = _class_of(operand)
        if isinstance(acc, _Typed):
            if klass == "null":
                return acc.value.is_(None)
            self.check_class(acc, klass, path)
            return acc.value == literal(operand)
        if klass == "null":
            return case((acc.type.is_(None), null()), else_=acc.type == "null") if acc.can_be_absent else acc.type == "null"
        if klass in ("array", "object"):
            compared = func.coalesce(self.structural(acc, operand, path), false())
        elif klass == "boolean":
            compared = acc.type == ("true" if operand else "false")
        else:
            compared = case((acc.is_class(klass), acc.value == literal(operand)), else_=false())
        return case((acc.unknown(), null()), else_=compared)

    def structural(self, acc: _Json, operand: Any, path: tuple) -> ColumnElement:
        """§5.1: structural equality with a value present at the top. Object members compare
        irrespective of order, arrays element by element, numbers by value, and a null nested
        inside is a value like any other. The operand is a literal, so its shape is unrolled into
        SQL; every scalar in it is still a bound parameter. NULL here means a member is missing,
        and the caller reads it as FALSE."""
        klass = _class_of(operand)
        if klass == "null":
            return acc.type == "null"
        if klass == "boolean":
            return acc.type == ("true" if operand else "false")
        if klass in ("number", "string"):
            return and_(acc.is_class(klass), acc.value == literal(operand))
        if klass == "array":
            members = [self.structural(acc.child(i), m, path) for i, m in enumerate(operand)]
            return and_(acc.type == "array", acc.length() == len(operand), *members)
        members = [self.structural(acc.child(k), v, path) for k, v in operand.items()]
        return and_(acc.type == "object", acc.member_count() == len(operand), *members)

    def order(self, acc, op: str, operand: Any, path: tuple) -> ColumnElement:
        """§5.2: two numbers or two strings, otherwise UNKNOWN. SQLite compares text byte by byte
        in UTF-8, which is Unicode code point order."""
        klass = _class_of(operand)
        if klass not in ("number", "string"):
            return null()
        if isinstance(acc, _Typed):
            self.check_class(acc, klass, path)
            return getattr(acc.value, _ORDER[op])(literal(operand))
        return case((acc.is_class(klass), getattr(acc.value, _ORDER[op])(literal(operand))), else_=null())

    def check_class(self, acc: _Typed, klass: str, path: tuple) -> None:
        # §4.3: an operand a typed column could never hold is rejected at the boundary.
        if klass != acc.typed:
            raise Problem("invalid-operand", f"This field holds a {acc.typed}; got a {klass}.", self.at(path))

    # -- strings (§5.5, §5.6) -------------------------------------------------------------------

    def on_string(self, acc, test) -> ColumnElement:
        """A string operator: UNKNOWN for any other type, null and absent included (§4.3)."""
        if isinstance(acc, _Typed):
            return test(acc.value) if acc.typed == "string" else null()
        return case((acc.is_class("string"), test(acc.value)), else_=null())

    def like(self, acc, op: str, pattern: str) -> ColumnElement:
        fold = op in ("$ilike", "$nilike")
        glob = literal(_glob(pattern, fold))
        matched = self.on_string(acc, lambda v: (func.lower(v) if fold else v).op("GLOB")(glob))
        return matched if op in ("$like", "$ilike") else not_(matched)

    def substring(self, acc, op: str, text: str) -> ColumnElement:
        """Literal and case-sensitive; `%` and `_` mean nothing here. An empty operand is TRUE for
        any string."""
        if text == "":
            return self.on_string(acc, lambda v: true())
        p = literal(text)
        tests = {
            "$startsWith": lambda v: func.instr(v, p) == 1,
            "$endsWith": lambda v: func.substr(v, func.length(v) - func.length(p) + 1) == p,
            "$contains": lambda v: func.instr(v, p) > 0,
        }
        return self.on_string(acc, tests[op])

    # -- collections (§5.8, §5.9) ---------------------------------------------------------------

    def collection(self, acc, op: str, operand: Any, path: tuple, scope) -> ColumnElement:
        if not isinstance(acc, _Json):
            return null()  # a typed column never holds an array
        each = acc.elements()
        element = _Element(each.c.type, each.c.value, each.c.value)
        if op == "$size":
            body = self.constraint(_Typed(acc.length(), "number"), operand, path)
        elif op == "$hasAll":
            # Every member of the operand equals some element: set semantics, two-valued.
            body = and_(*[self.has(acc, m, (*path, n)) for n, m in enumerate(operand)])
        else:
            outer = [*(scope[0] if scope else []), *getattr(acc, "segments", [])]
            if isinstance(operand, dict) and _is_filter(operand):
                condition = self.filter(operand, path, (outer, element))
            else:
                condition = self.constraint(element, operand, path, (outer, element))
            # Two-valued over elements: only TRUE satisfies, so UNKNOWN never makes the quantifier UNKNOWN.
            satisfied = func.coalesce(condition, false())
            if op == "$some":
                body = exists(select(literal(1)).select_from(each).where(satisfied == true()))
            else:
                body = not_(exists(select(literal(1)).select_from(each).where(satisfied == false())))
        return case((acc.is_class("array"), body), else_=null())

    def has(self, acc: _Json, member: Any, path: tuple) -> ColumnElement:
        each = acc.elements()
        element = _Element(each.c.type, each.c.value, each.c.value)
        return exists(select(literal(1)).select_from(each).where(func.coalesce(self.eq(element, member, path), false()) == true()))


def _is_filter(node: Mapping[str, Any]) -> bool:
    """§5.8: a quantifier's operand is a Filter if the first member that can only belong to one
    is a field path, `$and`, `$or` or `$nor`, looking through `$not`; otherwise a constraint."""
    def classify(n: Mapping[str, Any]) -> bool | None:
        for key, member in n.items():
            if not key.startswith("$") or key.startswith("$$") or key in ("$and", "$or", "$nor"):
                return True
            if key == "$not" and isinstance(member, dict):
                inner = classify(member)
                if inner is not None:
                    return inner
                continue
            return False
        return None

    return classify(node) or False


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
