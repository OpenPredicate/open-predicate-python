# openpredicate

[OpenPredicate](https://openpredicate.tech) for Python: validate a filter, and compile it to
SQLAlchemy Core with every operand bound as a parameter.

OpenPredicate is a JSON filter language for search APIs and MCP tools, described by one JSON Schema
and a [specification](https://openpredicate.tech/spec/). This package implements grammar `0.4.0`.

**Status: in development, not yet on PyPI.** The specification is the authority: where this package
and SPEC.md disagree, SPEC.md is right, and the disagreement is a bug here. Report it as an issue
in this repository, and as a `spec ambiguity` in
[OpenPredicate/open-predicate](https://github.com/OpenPredicate/open-predicate/issues) if the prose
is what is unclear.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
git clone https://github.com/OpenPredicate/open-predicate ../open-predicate   # the vectors
.venv/bin/pytest
```

The tests read the specification's conformance vectors from a checkout of
[OpenPredicate/open-predicate](https://github.com/OpenPredicate/open-predicate), at
`$OPENPREDICATE_SPEC` or `../open-predicate`.

## License

MIT
