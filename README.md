# openpredicate

[OpenPredicate](https://openpredicate.tech) for Python: validate a filter, and compile it to
SQLAlchemy Core with every operand bound as a parameter.

OpenPredicate is a JSON filter language for search APIs and MCP tools, described by one JSON Schema
and a [specification](https://openpredicate.tech/spec/). The released 0.2.0 ships grammar `v0.4.0`;
`main`, and so the next release, ships `v0.8.0`. The two grammars accept the same filters, but the
next release answers some of them as specification 0.8.0 does: an empty range (`$between` with its
low bound above its high one) is FALSE for every record, absent and null included (§5.3), and
exposing an array exposes its elements' members inside a quantifier (§3.5).

**Status: 0.2.0** (`pip install openpredicate`). It validates filters in every profile, and
compiles `core`, `strings`, `ranges` and `collections` to SQLite and PostgreSQL. The specification
is the authority: where this package and SPEC.md disagree, SPEC.md is right, and the disagreement
is a bug here. Report it as an issue in this repository, and as a `spec ambiguity` in
[OpenPredicate/open-predicate](https://github.com/OpenPredicate/open-predicate/issues) if the prose
is what is unclear.

## Use

```python
from sqlalchemy import select
from openpredicate import Problem, Validator, parse_strict
from openpredicate.sql import Binding, compile_filter

validator = Validator(pet_filter_schema, capabilities=pet_capabilities)   # see below; capabilities= is optional
binding = Binding(
    fields=["name", "status", "microchip", "tags", "shelter.*"],  # what a filter may name
    document=pets.c.doc,                                          # a JSON column holding each record
    columns={"status": pets.c.status},                            # paths promoted to typed columns
    dialect=engine.dialect.name,                                  # "sqlite" or "postgresql"
)

try:
    filter = parse_strict(request_body)["filter"]   # a repeated member name is malformed-query
    validator.check(filter)                         # grammar, then limits, then the generated schema
    rows = conn.execute(select(pets).where(compile_filter(filter, binding)))
except Problem as problem:
    return 400, problem.to_dict()                   # application/problem+json, SPEC.md §8
```

- **`parse_strict`** rejects a repeated member name, which SPEC.md §2.3 requires and `json.loads`
  does not do.
- **`Validator`** checks the published grammar, then the §7 limits, then the resource's generated
  filter schema, and raises a `Problem` naming one of the five §8 conditions, with a JSON Pointer
  at the offending clause and the recovery member §8 recommends: `queryableFields`,
  `acceptedOperators` or `accepted`. Generate the filter schema from the resource's JSON Schema
  with `npx @open-predicate/open-predicate <resource.schema.json> --out <resource>.filter.json`.
  `capabilities=`, the matching §2.2 capability document, is optional: when given, its `limits`
  replace the §7 defaults and its `profiles` are named in an `unsupported-operator` problem.
- **`compile_filter`** returns an SQLAlchemy Core WHERE clause. Every operand and every JSON path
  is a bound parameter. `Binding.fields` is required: a path outside it is `unknown-field`.

## Backends

| | SQLite | PostgreSQL |
| --- | --- | --- |
| Install | `pip install openpredicate` | `pip install 'openpredicate[postgresql]'` (psycopg 3) |
| `Binding.dialect` | `"sqlite"`, the default | `"postgresql"` |
| `Binding.document` | a JSON column, read with JSON1 | a `jsonb` column (a `json` one is cast) |
| Tested against | the SQLite Python ships | PostgreSQL 15 and 18 |
| String order (§5.2) | byte order, which is code point order | `COLLATE "C"`, whatever the database's collation |
| `$ilike` folding (§5.5) | ASCII letters only | `ILIKE`, folding as the database's `LC_CTYPE` does |

Both run every vector of the four profiles, under a document binding and a hybrid of document and
typed columns, and pass the specification's runner. §5.5 leaves `$ilike`'s collation to the server
and asks it to say which one it uses: the last row is what to say.

**What it implements:** `core`, `strings`, `ranges` and `collections`, the profiles the generator
offers by default, over SQLite and PostgreSQL: documents in a JSON column, and typed columns. Every
vector of the four profiles passes. Equality is structural for array and object operands too (§5.1): the
operand is a literal, so its shape is unrolled into SQL, and every scalar in it is still bound.
What it does not do, and rejects rather than guesses at:

- `$exists` on a typed column, which stores absent and null alike (§4.2): `unsupported-operator`.
  A capability document for that endpoint leaves `$exists` out of the path's `operators`.
- `regex`, `types`, `refs` and `text`: not offered, so `unsupported-operator`.

Every `unsupported-operator` it raises carries `acceptedOperators` (§8): the operators accepted on
that path, or, for a logical operator, the logical operators accepted.

**A typed column reports an absent field as null.** A column stores an absent field and a null one
alike, as `NULL`, and §4.2 asks a store that can't tell them apart to say which state it reports.
On a path in `Binding.columns`, this package reports null: `$isNull: true` and `$eq: null` are TRUE
for a record that lacks the field, where §4.2 makes them UNKNOWN, so `{"x": {"$isNull": true}}`
matches it. `$isNull: false` and `$ne: null` are FALSE for it rather than UNKNOWN, which shows under
`$not`, `$nor` and `$unknownAs`. Promote a path to a column where the field is never absent, or
where reading absent as null is what the endpoint means. §2.1 would also let such a store decline
`$isNull` on the path; this package doesn't, and how the conformance vectors treat a store that
answers it this way is an open question in the specification
([decisions/0011](https://github.com/OpenPredicate/open-predicate/blob/main/decisions/0011-conformance-does-not-require-core.md#open-question)).
A path read from the document keeps the two apart.

On SQLite, `$like` compiles to `GLOB`, which is case-sensitive without the `case_sensitive_like`
pragma, and `$ilike` folds ASCII letters only, because SQLite's `lower()` does: say so in your
capability document (§5.5).

## An MCP server

[`examples/fastmcp/`](./examples/fastmcp/server.py) is the Python counterpart of the
specification's
[`examples/mcp-server`](https://github.com/OpenPredicate/open-predicate/tree/main/examples/mcp-server):
one `search_pets` tool, the same eight pets, the same generated `pet.filter.json`.

```bash
pip install 'openpredicate[mcp]'
python examples/fastmcp/demo.py      # drives the server, and prints what an agent sees
python examples/fastmcp/server.py    # stdio, for an MCP client
```

Two things in it are easy to get wrong:

- **FastMCP can't take the filter schema from a type hint.** It builds a tool's schema through
  pydantic, which can't embed a schema that refers to its own root (`"$ref": "#"`), and every
  recursive filter schema does. So the example builds the tool from the function, then replaces
  its `parameters` with the generated schema, verbatim and with its `$id`.
- **Report a rejection as a `ToolError`.** FastMCP turns it into a tool result with
  `isError: true`, so the model reads the §8 problem, condition and pointer included. A JSON-RPC
  error would never reach the model.

The server also publishes the capability document, which SPEC.md §2.2 makes optional. It serves
the specification's `pet.capabilities.json` unchanged, and that is only true because the server
promotes no path that document offers `$exists` on to a typed column: only `status` is a column. A tool call has no
collection URL to append `/capabilities` to, so the document is a resource,
`openpredicate://pets/capabilities` (`application/json`). The tool names that URI in its `_meta`
under `tech.openpredicate/capabilities`.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
git clone https://github.com/OpenPredicate/open-predicate ../open-predicate   # the vectors
.venv/bin/pytest
```

The tests run every conformance vector through SQLite, under a document-only binding and a hybrid
of document and typed columns, and drive the specification's own conformance runner against the
package over HTTP (`tests/conformance_server.py`). To run them on PostgreSQL as well:

```bash
.venv/bin/pip install -e '.[dev,postgresql]'
docker run -d --name op-pg -e POSTGRES_PASSWORD=op -e POSTGRES_DB=op -p 5432:5432 postgres:18
OPENPREDICATE_POSTGRES_URL=postgresql+psycopg://postgres:op@localhost:5432/op .venv/bin/pytest
```
 They read the vectors from a checkout of
[OpenPredicate/open-predicate](https://github.com/OpenPredicate/open-predicate), at
`$OPENPREDICATE_SPEC` or `../open-predicate`.

## Releasing

See [RELEASING.md](./RELEASING.md). PyPI publishing is by trusted publishing from `release.yml`;
[`openpredicate`](https://pypi.org/project/openpredicate/) is on PyPI.

## License

MIT
