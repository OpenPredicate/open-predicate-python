"""An MCP server whose search tool takes an OpenPredicate filter, with FastMCP.

    pip install 'openpredicate[mcp]'
    python examples/fastmcp/server.py          # stdio, for an MCP client
    python examples/fastmcp/demo.py            # drives it, and prints what an agent sees

The Python counterpart of the specification's ``examples/mcp-server``: the same tool, the same
eight pets, the same generated schema. Three things make it work, and each one is a place an
implementation goes wrong:

1. **The generated schema is the tool's ``inputSchema.properties.filter``, verbatim, ``$id``
   included,** so its internal references resolve against it. FastMCP derives a tool's schema from
   the function's type hints through pydantic, which cannot embed a schema that refers to its own
   root (``"$ref": "#"``), and every recursive filter schema does. So the tool is built from the
   function and its ``parameters`` are then replaced with the exact schema.
2. **A rejected filter is a tool result with ``isError: true``,** carrying the §8 problem as
   JSON, so the model reads which condition applies and where. A JSON-RPC error would not reach
   it. ``ToolError`` does this in FastMCP.
3. **Validation is the server's, not the client's.** FastMCP checks the arguments against the
   function's signature (``filter: dict``), which accepts any object, so the tool runs the
   two-stage validation itself before compiling.

The capability document, which SPEC.md §2.2 makes optional, is an MCP resource here, because a tool
call has no collection URL to append ``/capabilities`` to. The tool names the resource's URI in
its ``_meta``, under ``tech.openpredicate/capabilities``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool
from sqlalchemy import JSON, Column, MetaData, String, Table, create_engine, insert, select
from sqlalchemy.pool import StaticPool

from openpredicate import Problem, Validator
from openpredicate.sql import Binding, compile_filter

HERE = Path(__file__).parent
FILTER_SCHEMA = json.loads((HERE / "pet.filter.json").read_text("utf-8"))
CAPABILITIES = json.loads((HERE / "pet.capabilities.json").read_text("utf-8"))
RECORDS = json.loads((HERE / "pets.json").read_text("utf-8"))

# -- the store: a document column, and one path promoted to a typed column -------------------------
#
# A typed column stores an absent field and a null one alike, as NULL, so it cannot answer `$exists`
# (SPEC.md §4.2) and the compiler rejects it there. So only `status` is promoted: the capability
# document and the filter schema offer `$exists` on every other path, and a published document
# lists only what the server accepts (§2.1, §2.2). A path promoted to a column would have to leave
# `$exists` out of its `operators`, and the document `core` out of its `profiles`.

metadata = MetaData()
pets = Table(
    "pets",
    metadata,
    Column("id", String, primary_key=True),
    Column("status", String, nullable=False),
    Column("doc", JSON, nullable=False),
)
engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
metadata.create_all(engine)
with engine.begin() as conn:
    conn.execute(
        insert(pets),
        [{"id": r["id"], "status": r["status"], "doc": r} for r in RECORDS],
    )

# What a filter may name: the capability document's fields, with the two objects exposed whole so
# that paths inside them, and inside vaccinations' elements, resolve. internalNotes is not there.
FIELDS = [*CAPABILITIES["fields"], "shelter.*", "vaccinations.*"]
BINDING = Binding(fields=FIELDS, document=pets.c.doc, columns={"status": pets.c.status})
VALIDATOR = Validator(FILTER_SCHEMA, capabilities=CAPABILITIES)
PUBLIC = [k for k, v in json.loads((HERE / "pet.filter.json").read_text("utf-8")).get("properties", {}).items() if not k.startswith("$") and "." not in k]

# -- the tool --------------------------------------------------------------------------------------


def search_pets(filter: dict, limit: int = 20) -> dict[str, Any]:
    try:
        VALIDATOR.check(filter)
        clause = compile_filter(filter, BINDING)
    except Problem as problem:
        raise ToolError(json.dumps(problem.to_dict())) from None
    with engine.connect() as conn:
        docs = conn.execute(select(pets.c.doc).where(clause).order_by(pets.c.id).limit(limit)).scalars()
        return {"data": [{k: d[k] for k in PUBLIC if k in d} for d in docs]}


DESCRIPTION = (
    "Search the pets. `filter` is an OpenPredicate filter (https://openpredicate.tech/llms.txt): "
    "its schema lists the queryable fields, the operators each takes, and the values it accepts. "
    "A rejected filter returns the problem, with a JSON Pointer at the clause to fix."
)

# SPEC.md §2.2: the capability document, as a resource the tool names.
CAPABILITIES_URI = "openpredicate://pets/capabilities"
CAPABILITIES_TEXT = (HERE / "pet.capabilities.json").read_text("utf-8")

tool = Tool.from_function(
    search_pets,
    name="search_pets",
    description=DESCRIPTION,
    meta={"tech.openpredicate/capabilities": CAPABILITIES_URI},
)
tool = tool.model_copy(
    update={
        "parameters": {
            "type": "object",
            "properties": {
                "filter": FILTER_SCHEMA,  # verbatim, $id and all
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
            },
            "required": ["filter"],
            "additionalProperties": False,
        }
    }
)

mcp = FastMCP("openpredicate-pets")
mcp.add_tool(tool)


@mcp.resource(
    CAPABILITIES_URI,
    name="pets-capabilities",
    title="What a pet filter may say",
    description="The OpenPredicate capability document for search_pets: profiles, queryable paths with their operators and value domains, and limits.",
    mime_type="application/json",
)
def capabilities() -> str:
    return CAPABILITIES_TEXT

if __name__ == "__main__":
    mcp.run()
