"""The conformance vectors' records in SQLite, behind the two bindings the tests run."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import JSON, Column, Float, MetaData, String, Table, create_engine, insert, select
from sqlalchemy.pool import StaticPool

from openpredicate.sql import Binding, compile_filter

metadata = MetaData()
pets = Table(
    "pets",
    metadata,
    Column("id", String, primary_key=True),
    Column("status", String),
    Column("species", String),
    Column("weight_kg", Float),
    Column("doc", JSON),
)


def key_paths(node: Any, prefix: str = "") -> set[str]:
    """Every key path in a record, as a Binding's ``fields`` names it."""
    out: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            escaped = key.replace(".", "\\.")
            escaped = "$" + escaped if escaped.startswith("$") else escaped
            path = f"{prefix}.{escaped}" if prefix else escaped
            out |= {path} | key_paths(value, path)
    elif isinstance(node, list):
        for value in node:
            out |= key_paths(value, prefix)
    return out


class Store:
    def __init__(self, records: list[dict]) -> None:
        # One shared connection: an in-memory SQLite database exists per connection, and the
        # conformance server answers from several threads.
        self.engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        metadata.create_all(self.engine)
        with self.engine.begin() as conn:
            conn.execute(
                insert(pets),
                [
                    {"id": r["id"], "status": r.get("status"), "species": r.get("species"), "weight_kg": r.get("weightKg"), "doc": r}
                    for r in records
                ],
            )
        fields = set().union(*(key_paths(r) for r in records))
        self.bindings = {
            # Every path read out of the JSON document.
            "document": Binding(fields=fields, document=pets.c.doc),
            # Three paths promoted to typed columns, the rest from the document. The vectors'
            # status is never absent, so promoting it cannot change an answer; species and
            # weightKg are absent on some records, which a column stores as NULL.
            "hybrid": Binding(fields=fields, document=pets.c.doc, columns={"status": pets.c.status, "weightKg": pets.c.weight_kg}),
        }

    def search(self, filter: dict, binding: str = "document") -> list[str]:
        clause = compile_filter(filter, self.bindings[binding])
        with self.engine.connect() as conn:
            return sorted(conn.execute(select(pets.c.id).where(clause)).scalars())


def load(path) -> dict:
    return json.loads(path.read_text("utf-8"))
