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

Two engines are supported, named by ``Binding.dialect``. On SQLite, documents are read with the
JSON1 functions (``json_type``, ``json_extract``, ``json_each``); on PostgreSQL, from a ``jsonb``
column with ``->``, ``jsonb_typeof`` and ``jsonb_array_elements``, and equality is jsonb's own,
which is already structural. Operands and JSON paths are always bound parameters (§7); a path not
in ``fields`` is ``unknown-field``.

Run ``validate.Validator`` first: it checks the §7 limits and every operand's type. The compiler
still refuses on its own whatever it would otherwise compile to a wrong answer: a path §3.2 does not
produce or an operator the language does not have (``malformed-query``), and an operator outside
its profiles, a ``$field`` or ``$literal`` included (``unsupported-operator``).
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
    Text,
    and_,
    bindparam,
    case,
    cast,
    exists,
    false,
    func,
    literal,
    literal_column,
    not_,
    null,
    or_,
    select,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB

from . import grammar
from .problem import Problem, escape

PROFILES = {
    "core": {"$and", "$or", "$nor", "$not", "$eq", "$ne", "$in", "$nin", "$gt", "$gte", "$lt", "$lte", "$exists", "$isNull", "$unknownAs"},
    "strings": {"$like", "$nlike", "$ilike", "$nilike", "$startsWith", "$endsWith", "$contains"},
    "ranges": {"$between", "$nbetween"},
    "collections": {"$some", "$every", "$hasAll", "$size"},
}
IMPLEMENTED = ("core", "strings", "ranges", "collections")
"""The profiles this compiler implements in full (§2.1): those the generator offers by default."""

_GRAMMAR = grammar()
_LANGUAGE = set().union(*_GRAMMAR["x-profiles"].values())
"""Every operator of the language, implemented here or not."""
_ON_A_FIELD = set(_GRAMMAR["$defs"]["ConstraintObject"]["properties"])
"""The operators a constraint object may hold: the language's, less the logical and reference ones."""
_REFERENCES = tuple(_GRAMMAR["x-profiles"]["refs"])

DIALECTS = ("sqlite", "postgresql")

_ORDER = {"$gt": "__gt__", "$gte": "__ge__", "$lt": "__lt__", "$lte": "__le__"}
_JSON_TYPES = {"string": ["text"], "number": ["integer", "real"], "boolean": ["true", "false"], "null": ["null"], "array": ["array"], "object": ["object"]}


_ESCAPED = ".[]\\"
"""The characters §3.2 escapes with a ``\\``, and the only ones a ``\\`` may precede."""


def parse_path(path: str) -> list[str | int]:
    """SPEC.md §3.2: keys split on ``.``; ``\\.``, ``\\[``, ``\\]`` and ``\\\\`` stand for the
    character escaped; a leading ``$$`` is a literal ``$``; ``[n]`` is an index. A string is a key
    and an int an index. Raises ``ValueError`` for a string the grammar does not produce."""
    if not path:
        raise ValueError("a path cannot be empty")
    if path.startswith("$") and not path.startswith("$$"):
        raise ValueError(f'"{path}" begins with $, which is reserved for operators (§3.3)')
    segments: list[str | int] = []
    i = 1 if path.startswith("$$") else 0
    while True:
        key = []
        while i < len(path) and path[i] not in ".[]":
            ch = path[i]
            if ch == "\\":
                escaped = path[i + 1 : i + 2]
                if not escaped or escaped not in _ESCAPED:
                    raise ValueError(f'"{path}": a \\ escapes only . [ ] or \\')
                key.append(escaped)
                i += 2
                continue
            if ch < " ":
                raise ValueError(f'"{path}" has a control character, which a key cannot hold unescaped')
            key.append(ch)
            i += 1
        if not key:
            stop = path[i : i + 1]
            raise ValueError(f'"{path}" has ' + ("an index without a key" if stop == "[" else "an unescaped ]" if stop == "]" else "an empty key"))
        segments.append("".join(key))
        while i < len(path) and path[i] == "[":
            end = path.find("]", i)
            digits = path[i + 1 : end] if end > i else ""
            if not digits or not all("0" <= d <= "9" for d in digits):
                raise ValueError(f'"{path}" has a malformed index')
            segments.append(int(digits))
            i = end + 1
        if i == len(path):
            return segments
        if path[i] != ".":
            raise ValueError(f'"{path}" has an unescaped ]' if path[i] == "]" else f'"{path}": an index is followed by . or [')
        i += 1


def _key_form(segments: list[str | int]) -> str:
    """The allowlist form of a path: its keys, escaped and joined with ``.``; indexes dropped."""
    keys = ["".join("\\" + c if c in _ESCAPED else c for c in s) for s in segments if isinstance(s, str)]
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
    every path under it. Exposing an array exposes its elements' members (§3.5), so a path inside
    a quantifier over an allowed array is allowed with it. An endpoint whose array elements hold a
    member it keeps private does not allow the array. ``columns``
    maps paths to typed columns; every other allowed path is read from ``document``, a JSON column
    holding the whole record.

    ``dialect`` is the engine the clause will run on, ``"sqlite"`` or ``"postgresql"``
    (``engine.dialect.name``). On PostgreSQL ``document`` should be ``jsonb``; a ``json`` column
    is cast to it.
    """

    fields: Iterable[str]
    document: ColumnElement | None = None
    columns: Mapping[str, ColumnElement] = field(default_factory=dict)
    dialect: str = "sqlite"

    def __post_init__(self) -> None:
        if self.dialect not in DIALECTS:
            raise ValueError(f"dialect must be one of {', '.join(DIALECTS)}, not {self.dialect!r}")

    def allows(self, segments: list[str | int]) -> bool:
        form = _key_form(segments)
        allowed = set(self.fields)
        return form in allowed or any(e.endswith(".*") and (form == e[:-2] or form.startswith(e[:-1])) for e in allowed)


# -- accessors: where a value comes from ----------------------------------------------------------
#
# A JSON value, read from a document or as an array's element. The compiler asks each one the same
# questions (is it missing, null, of a class; does it equal or order against an operand), and each
# engine answers in its own SQL.


class _SqliteJson:
    """A value with a ``json_type`` and a ``json_extract``: a document path, or an element."""

    def __init__(self, type_: ColumnElement | None, value: ColumnElement | None, source: ColumnElement, path: Any = None, path_text: str = "$", can_be_absent: bool = True) -> None:
        self.type, self.value = type_, value
        self.source, self.path, self.path_text = source, path, path_text
        self.can_be_absent = can_be_absent

    def missing(self) -> ColumnElement:
        return self.type.is_(None)

    def is_null(self) -> ColumnElement:
        return self.type == "null"

    def unknown(self) -> ColumnElement:
        """Absent, or null: what makes most operators UNKNOWN (§4.2)."""
        return or_(self.missing(), self.is_null()) if self.can_be_absent else self.is_null()

    def is_class(self, klass: str) -> ColumnElement:
        return self.type.in_(_JSON_TYPES[klass])

    def is_bool(self, value: bool) -> ColumnElement:
        return self.type == ("true" if value else "false")

    def equals(self, operand: str | int | float) -> ColumnElement:
        """Equal to a string or number, given that the value is of the operand's class."""
        return self.value == literal(operand)

    def ordered(self, op: str, operand: str | int | float) -> ColumnElement:
        """SQLite compares text byte by byte in UTF-8, which is Unicode code point order."""
        return getattr(self.value, _ORDER[op])(literal(operand))

    def text(self) -> ColumnElement:
        return self.value

    def at(self, segments: list[str | int], label: str) -> _SqliteJson:
        """The value at ``segments`` below this one."""
        path_text = self.path_text + "".join(_segment(s, label) for s in segments)
        path = bindparam(None, path_text, type_=String, unique=True)
        return _SqliteJson(func.json_type(self.source, path), func.json_extract(self.source, path), self.source, path, path_text)

    def _args(self) -> tuple:
        return (self.source, self.path) if self.path is not None else (self.source,)

    def each(self) -> tuple[Any, _SqliteJson]:
        """``json_each`` over this value, which must be an array, and its element."""
        table = func.json_each(*self._args()).table_valued("value", "type").alias()
        return table, _SqliteJson(table.c.type, table.c.value, table.c.value, can_be_absent=False)

    def length(self) -> ColumnElement:
        return func.json_array_length(*self._args())

    def structural(self, operand: Any) -> ColumnElement:
        """§5.1: structural equality with a value present at the top. Object members compare
        irrespective of order, arrays element by element, numbers by value, and a null nested
        inside is a value like any other. The operand is a literal, so its shape is unrolled into
        SQL; every scalar in it is still a bound parameter. NULL here means a member is missing,
        and the caller reads it as FALSE."""
        klass = _class_of(operand)
        if klass == "null":
            return self.is_null()
        if klass == "boolean":
            return self.is_bool(operand)
        if klass in ("number", "string"):
            return and_(self.is_class(klass), self.equals(operand))
        if klass == "array":
            members = [self.at([i], "").structural(m) for i, m in enumerate(operand)]
            return and_(self.type == "array", self.length() == len(operand), *members)
        members = [self.at([k], k).structural(v) for k, v in operand.items()]
        count = select(func.count()).select_from(func.json_each(*self._args()).table_valued("key").alias()).scalar_subquery()
        return and_(self.type == "object", count == len(operand), *members)


def _segment(s: str | int, label: str) -> str:
    if isinstance(s, int):
        return f"[{s}]"
    if '"' in s:
        raise Problem("unknown-field", f"{label}: a key containing a double quote cannot be addressed here.", "")
    # SQLite reads a backslash in a quoted label as an escape, as JSON does.
    return '."' + s.replace("\\", "\\\\") + '"'


_EMPTY_PATH = literal_column("'{}'::text[]")


def _jsonb(value: Any) -> ColumnElement:
    return bindparam(None, value, type_=JSONB, unique=True)


class _PgJson:
    """A ``jsonb`` value: a document path, or an element. SQL NULL is a missing member; JSON null
    is the jsonb value ``null``."""

    def __init__(self, expr: ColumnElement, can_be_absent: bool = True) -> None:
        self.expr = expr
        self.type = func.jsonb_typeof(expr)
        self.can_be_absent = can_be_absent

    def missing(self) -> ColumnElement:
        return self.expr.is_(None)

    def is_null(self) -> ColumnElement:
        return self.type == "null"

    def unknown(self) -> ColumnElement:
        return or_(self.missing(), self.is_null()) if self.can_be_absent else self.is_null()

    def is_class(self, klass: str) -> ColumnElement:
        return self.type == klass  # jsonb_typeof's names are §4.3's classes

    def is_bool(self, value: bool) -> ColumnElement:
        return self.expr == _jsonb(value)

    def equals(self, operand: Any) -> ColumnElement:
        return self.expr == _jsonb(operand)

    def ordered(self, op: str, operand: str | int | float) -> ColumnElement:
        """Numbers as jsonb, which orders them numerically. Strings as text under the "C"
        collation: jsonb and text otherwise order by the database's collation, and §5.2 asks for
        code point order, which is UTF-8 byte order."""
        if isinstance(operand, str):
            return getattr(self.text().collate("C"), _ORDER[op])(literal(operand, String))
        return getattr(self.expr, _ORDER[op])(_jsonb(operand))

    def text(self) -> ColumnElement:
        """A string value as text, without its quotes."""
        return self.expr.op("#>>", return_type=Text)(_EMPTY_PATH)

    def at(self, segments: list[str | int], label: str) -> _PgJson:
        """``->`` per segment: a key as text, which only an object answers, and an index as an
        integer, which only an array answers. ``#>`` would let a key "0" index an array."""
        expr = self.expr
        for s in segments:
            key = bindparam(None, s, type_=Integer if isinstance(s, int) else Text, unique=True)
            expr = expr.op("->", return_type=JSONB)(key)
        return _PgJson(expr)

    # Both raise on anything but an array. The compiler only reaches them inside a CASE whose
    # condition is that the value is one, and PostgreSQL evaluates a CASE branch only when it is
    # taken (the exception, constant folding, cannot apply to a value read from a row).

    def each(self) -> tuple[Any, _PgJson]:
        table = func.jsonb_array_elements(self.expr).table_valued("value").render_derived().alias()
        return table, _PgJson(table.c.value, can_be_absent=False)

    def length(self) -> ColumnElement:
        return func.jsonb_array_length(self.expr)

    def structural(self, operand: Any) -> ColumnElement:
        """§5.1 is jsonb equality: members irrespective of order, numbers by value."""
        return self.equals(operand)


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
        self.pg = binding.dialect == "postgresql"
        self.root: _SqliteJson | _PgJson | None = None
        if binding.document is not None:
            if self.pg:
                document = binding.document if isinstance(binding.document.type, JSONB) else cast(binding.document, JSONB)
                self.root = _PgJson(document)
            else:
                self.root = _SqliteJson(None, None, binding.document)

    def at(self, path: tuple) -> str:
        return self.prefix + "".join(f"/{escape(p)}" for p in path)

    def offered(self, op: str, path: tuple) -> None:
        if op not in _LANGUAGE:
            raise Problem("malformed-query", f"{op} is not an OpenPredicate operator.", self.at(path))
        if op not in self.operators:
            raise Problem("unsupported-operator", f"{op} is not offered here.", self.at(path))

    # -- filters --------------------------------------------------------------------------------

    def filter(self, node: Mapping[str, Any], path: tuple = (), scope: tuple[list, _SqliteJson | _PgJson] | None = None) -> ColumnElement:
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

    def queryable_at(self, outer: list) -> list[str]:
        """The paths exposed where an unknown one was written (§8): the allowlist, or, inside a
        quantifier, the members of that array's elements as they are written there (§3.5)."""
        if not outer:
            return sorted(self.binding.fields)
        prefix = _key_form(outer) + "."
        return sorted(f[len(prefix):] for f in self.binding.fields if f.startswith(prefix) and f != prefix + "*")

    def accessor(self, key: str, path: tuple, scope):
        try:
            segments = parse_path(key)
        except ValueError as malformed:
            raise Problem("malformed-query", f"{malformed}.", self.at(path)) from None
        outer = scope[0] if scope else []
        # §3.5: inside a quantifier, the array's exposure covers its elements' members.
        if not scope and not self.binding.allows(segments):
            raise Problem("unknown-field", f'"{key}" is not a queryable path.', self.at(path), queryableFields=self.queryable_at(outer))
        if scope:
            acc = scope[1].at(segments, key)  # §3.4: paths resolve against the element
            acc.segments = segments
            return acc
        if key in self.binding.columns:
            column = self.binding.columns[key]
            return _Typed(column, _column_class(column))
        if self.root is None:
            raise Problem("unknown-field", f'"{key}" is not stored anywhere this endpoint can read.', self.at(path))
        acc = self.root.at(segments, key)
        acc.segments = segments
        return acc

    # -- constraints ----------------------------------------------------------------------------

    def constraint(self, acc, node: Any, path: tuple, scope=None) -> ColumnElement:
        if not isinstance(node, dict):
            return self.eq(acc, node, path)  # §5.1: a bare scalar is $eq
        parts = []
        for op, operand in node.items():
            here = (*path, op)
            if op in _LANGUAGE and op not in _ON_A_FIELD:
                raise Problem("malformed-query", f"{op} is not an operator on a field.", self.at(here))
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
            if isinstance(acc, _Typed) or not acc.can_be_absent:
                raise Problem("unsupported-operator", "$exists cannot be answered here: absent and null are stored alike.", self.at(path))
            return not_(acc.missing()) if operand else acc.missing()
        if op == "$isNull":
            if isinstance(acc, _Typed):
                return acc.value.is_(None) if operand else acc.value.is_not(None)
            is_null = acc.is_null() if operand else not_(acc.is_null())
            return case((acc.missing(), null()), else_=is_null) if acc.can_be_absent else is_null
        if op == "$not":
            return not_(self.constraint(acc, operand, path, scope))  # §5.13
        if op in ("$like", "$nlike", "$ilike", "$nilike"):
            return self.like(acc, op, operand)
        if op in ("$startsWith", "$endsWith", "$contains"):
            return self.substring(acc, op, operand)
        if op in ("$between", "$nbetween"):
            lo, hi = operand
            self.plain(lo, (*path, 0))
            self.plain(hi, (*path, 1))
            if _class_of(lo) != _class_of(hi):
                return null()  # §5.3: mixed-type bounds are UNKNOWN
            if lo > hi:
                # §5.3: an empty range is FALSE for every value, absent, null and mistyped
                # included. The bound types are still checked against the field's.
                self.order(acc, "$gte", lo, path)
                self.order(acc, "$lte", hi, path)
                return false() if op == "$between" else true()
            inside = and_(self.order(acc, "$gte", lo, path), self.order(acc, "$lte", hi, path))
            return inside if op == "$between" else not_(inside)
        if op in PROFILES["collections"]:
            return self.collection(acc, op, operand, path, scope)
        raise Problem("unsupported-operator", f"{op} is not implemented here.", self.at(path))

    # -- core -----------------------------------------------------------------------------------

    def plain(self, operand: Any, path: tuple) -> None:
        """An operand has to be a value. `refs` is not implemented (§5.11), so a `$field` or a
        `$literal` is refused rather than compared as an object holding that member (§2.1); and
        no other object operand may have a `$` member, which is reserved for those two."""
        if not isinstance(operand, dict):
            return
        reserved = [k for k in operand if k.startswith("$")]
        if len(operand) == 1 and reserved and reserved[0] in _REFERENCES:
            self.offered(reserved[0], (*path, reserved[0]))
        if reserved:
            raise Problem("malformed-query", "An object operand's members cannot begin with $ unless it is a $field or a $literal.", self.at(path))

    def eq(self, acc, operand: Any, path: tuple) -> ColumnElement:
        """§5.1, §4.2, §4.3: absent is UNKNOWN; null is UNKNOWN unless the operand is null; a
        different type is FALSE."""
        self.plain(operand, path)
        klass = _class_of(operand)
        if isinstance(acc, _Typed):
            if klass == "null":
                return acc.value.is_(None)
            self.check_class(acc, klass, path)
            return acc.value == literal(operand)
        if klass == "null":
            return case((acc.missing(), null()), else_=acc.is_null()) if acc.can_be_absent else acc.is_null()
        if klass in ("array", "object"):
            compared = func.coalesce(acc.structural(operand), false())
        elif klass == "boolean":
            compared = acc.is_bool(operand)
        else:
            compared = case((acc.is_class(klass), acc.equals(operand)), else_=false())
        return case((acc.unknown(), null()), else_=compared)

    def order(self, acc, op: str, operand: Any, path: tuple) -> ColumnElement:
        """§5.2: two numbers or two strings, otherwise UNKNOWN. Strings by code point."""
        self.plain(operand, path)
        klass = _class_of(operand)
        if klass not in ("number", "string"):
            return null()
        if isinstance(acc, _Typed):
            self.check_class(acc, klass, path)
            value = acc.value.collate("C") if self.pg and klass == "string" else acc.value
            return getattr(value, _ORDER[op])(literal(operand))
        return case((acc.is_class(klass), acc.ordered(op, operand)), else_=null())

    def check_class(self, acc: _Typed, klass: str, path: tuple) -> None:
        # §4.3: an operand a typed column could never hold is rejected at the boundary.
        if klass != acc.typed:
            raise Problem("invalid-operand", f"This field holds a {acc.typed}; got a {klass}.", self.at(path))

    # -- strings (§5.5, §5.6) -------------------------------------------------------------------

    def on_string(self, acc, test) -> ColumnElement:
        """A string operator: UNKNOWN for any other type, null and absent included (§4.3). A typed
        column's NULL is guarded too: not every test is NULL for NULL, as an empty operand's is not."""
        if isinstance(acc, _Typed):
            return case((acc.unknown(), null()), else_=test(acc.value)) if acc.typed == "string" else null()
        return case((acc.is_class("string"), test(acc.text())), else_=null())

    def like(self, acc, op: str, pattern: str) -> ColumnElement:
        fold = op in ("$ilike", "$nilike")
        if self.pg:
            # PostgreSQL's LIKE is case-sensitive, and its default escape character is §5.5's `\`.
            # ILIKE folds case as the database's LC_CTYPE does.
            p = literal(pattern, String)
            matched = self.on_string(acc, lambda v: v.ilike(p, escape="\\") if fold else v.like(p, escape="\\"))
        else:
            glob = literal(_glob(pattern, fold))
            matched = self.on_string(acc, lambda v: (func.lower(v) if fold else v).op("GLOB", is_comparison=True)(glob))
        return matched if op in ("$like", "$ilike") else not_(matched)

    def substring(self, acc, op: str, text: str) -> ColumnElement:
        """Literal and case-sensitive; `%` and `_` mean nothing here. An empty operand is TRUE for
        any string."""
        if text == "":
            return self.on_string(acc, lambda v: true())
        p = literal(text, String)
        find = func.strpos if self.pg else func.instr
        tests = {
            "$startsWith": lambda v: find(v, p) == 1,
            "$endsWith": (lambda v: func.right(v, func.length(p)) == p) if self.pg else (lambda v: func.substr(v, func.length(v) - func.length(p) + 1) == p),
            "$contains": lambda v: find(v, p) > 0,
        }
        return self.on_string(acc, tests[op])

    # -- collections (§5.8, §5.9) ---------------------------------------------------------------

    def collection(self, acc, op: str, operand: Any, path: tuple, scope) -> ColumnElement:
        if isinstance(acc, _Typed):
            return null()  # a typed column never holds an array
        each, element = acc.each()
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

    def has(self, acc: _SqliteJson | _PgJson, member: Any, path: tuple) -> ColumnElement:
        each, element = acc.each()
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


__all__ = ["Binding", "DIALECTS", "IMPLEMENTED", "PROFILES", "compile_filter", "parse_path"]
