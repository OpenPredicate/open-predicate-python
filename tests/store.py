"""The conformance vectors' records in a database, behind the two bindings the tests run.

SQLite always; PostgreSQL too when ``$OPENPREDICATE_POSTGRES_URL`` names a database, for example
``postgresql+psycopg://postgres:op@localhost:5432/op``. Each store is its own table there.
"""

from __future__ import annotations

import atexit
import itertools
import json
import os
from typing import Any

from sqlalchemy import JSON, Column, Float, MetaData, String, Table, create_engine, insert, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.pool import StaticPool

from openpredicate.sql import Binding, compile_filter

POSTGRES_URL = os.environ.get("OPENPREDICATE_POSTGRES_URL")
BACKENDS = ["sqlite", *(["postgresql"] if POSTGRES_URL else [])]

_counter = itertools.count()
_engines: dict[str, Any] = {}


def _table(name: str, document_type) -> Table:
    return Table(
        name,
        MetaData(),
        Column("id", String, primary_key=True),
        Column("status", String),
        Column("species", String),
        Column("weight_kg", Float),
        Column("doc", document_type),
    )


# The SQLite table the compile-only tests bind against.
pets = _table("pets", JSON)


def key_paths(node: Any, prefix: str = "") -> set[str]:
    """Every key path in a record, as a Binding's ``fields`` names it."""
    out: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            escaped = "".join("\\" + c if c in ".[]\\" else c for c in key)
            escaped = "$" + escaped if escaped.startswith("$") else escaped
            path = f"{prefix}.{escaped}" if prefix else escaped
            out |= {path} | key_paths(value, path)
    elif isinstance(node, list):
        for value in node:
            out |= key_paths(value, prefix)
    return out


class Store:
    def __init__(self, records: list[dict], backend: str = "sqlite") -> None:
        if backend == "postgresql":
            if not POSTGRES_URL:
                raise RuntimeError("set OPENPREDICATE_POSTGRES_URL to run against PostgreSQL")
            if "postgresql" not in _engines:
                _engines["postgresql"] = create_engine(POSTGRES_URL)
            self.engine = _engines["postgresql"]
            table = _table(f"op_pets_{os.getpid()}_{next(_counter)}", JSONB)
            table.drop(self.engine, checkfirst=True)
            atexit.register(table.drop, self.engine, checkfirst=True)
        else:
            # One shared connection: an in-memory SQLite database exists per connection, and the
            # conformance server answers from several threads.
            self.engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
            table = pets
        self.table = table
        table.create(self.engine)
        with self.engine.begin() as conn:
            conn.execute(
                insert(table),
                [
                    {"id": r["id"], "status": r.get("status"), "species": r.get("species"), "weight_kg": r.get("weightKg"), "doc": r}
                    for r in records
                ],
            )
        fields = set().union(*(key_paths(r) for r in records))
        c = table.c
        self.bindings = {
            # Every path read out of the JSON document.
            "document": Binding(fields=fields, document=c.doc, dialect=backend),
            # Two paths promoted to typed columns, the rest from the document. The vectors' status
            # and weightKg are never absent or null, so promoting them cannot change an answer. The
            # table's species column is not bound: species is absent on a record, and a column
            # would store that as NULL, which cannot be told from null (§4.2).
            "hybrid": Binding(fields=fields, document=c.doc, columns={"status": c.status, "weightKg": c.weight_kg}, dialect=backend),
        }

    def search(self, filter: dict, binding: str = "document") -> list[str]:
        clause = compile_filter(filter, self.bindings[binding])
        with self.engine.connect() as conn:
            return sorted(conn.execute(select(self.table.c.id).where(clause)).scalars())


def load(path) -> dict:
    return json.loads(path.read_text("utf-8"))
