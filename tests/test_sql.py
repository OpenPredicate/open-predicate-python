"""What the vectors do not reach: GLOB escaping, the allowlist inside quantifiers, and the
operands and operators this backend rejects rather than guesses at."""

import json
import shutil
import subprocess

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import sqlite

from openpredicate import Problem
from openpredicate.sql import Binding, compile_filter, parse_path

from conftest import SPEC
from store import Store, pets

RECORDS = [
    {"id": "r1", "name": "a*b", "status": "x", "tags": ["Big", "small"], "items": [{"sku": "A1", "qty": 3}]},
    {"id": "r2", "name": "aXb", "status": "x", "tags": [], "items": [{"sku": "B1", "qty": 5}, {"sku": "A2", "qty": 1}]},
    {"id": "r3", "name": "A[b]?", "status": "y", "items": []},
    {"id": "r4", "name": "z", "status": "y", "tags": ["x"], "items": [{"sku": "C1"}]},
]
store = Store(RECORDS)


@pytest.mark.parametrize(
    "filter,ids",
    [
        ({"name": {"$like": "a*b"}}, ["r1"]),  # * is literal in a $like pattern
        ({"name": {"$like": "a_b"}}, ["r1", "r2"]),
        ({"name": {"$like": "A[b]?"}}, ["r3"]),  # [ and ? are literal too
        ({"name": {"$like": "axb"}}, []),  # case-sensitive without any pragma
        ({"name": {"$ilike": "AXB"}}, ["r2"]),
        ({"name": {"$contains": "*"}}, ["r1"]),
        ({"name": {"$endsWith": "?"}}, ["r3"]),
        ({"name": {"$startsWith": ""}}, ["r1", "r2", "r3", "r4"]),
        # §5.9: one element has to satisfy both conditions; two $some clauses may use different ones.
        ({"items": {"$some": {"sku": {"$startsWith": "A"}, "qty": {"$gt": 2}}}}, ["r1"]),
        ({"$and": [{"items": {"$some": {"sku": {"$startsWith": "A"}}}}, {"items": {"$some": {"qty": {"$gt": 2}}}}]}, ["r1", "r2"]),
        ({"tags": {"$every": {"$ne": "x"}}}, ["r1", "r2"]),  # r3 has no tags: UNKNOWN, not vacuous; r4's tag is x
        ({"tags": {"$size": 0}}, ["r2"]),
        # §5.8: two-valued over elements. r4's only item has no qty, so its condition is UNKNOWN,
        # which does not satisfy $every; r3's empty array satisfies it vacuously.
        ({"items": {"$every": {"qty": {"$gt": 0}}}}, ["r1", "r2", "r3"]),
        ({"items": {"$some": {"qty": {"$gt": 0}}}}, ["r1", "r2"]),
    ],
)
def test_matches(filter, ids):
    assert store.search(filter) == ids


def test_operands_and_paths_are_bound_not_written_into_the_sql():
    clause = compile_filter({"name": {"$in": ["'; DROP TABLE pets; --"]}}, Binding(fields=["name"], document=pets.c.doc))
    compiled = select(pets.c.id).where(clause).compile(dialect=sqlite.dialect())
    assert "DROP" not in str(compiled) and '$."name"' not in str(compiled)
    assert "'; DROP TABLE pets; --" in compiled.params.values()


def problem(filter, binding):
    with pytest.raises(Problem) as caught:
        compile_filter(filter, binding)
    return caught.value.condition, caught.value.pointer


document = Binding(fields=["name", "items", "shelter.*"], document=pets.c.doc)
typed = Binding(fields=["status"], document=pets.c.doc, columns={"status": pets.c.status})


def test_the_allowlist_is_enforced_at_every_depth():
    assert problem({"secret": 1}, document) == ("unknown-field", "/filter/secret")
    assert problem({"$or": [{"name": "a"}, {"secret": 1}]}, document) == ("unknown-field", "/filter/$or/1/secret")
    # Inside a quantifier, a path is named from the record: items.sku, not sku.
    assert problem({"items": {"$some": {"sku": "A1"}}}, document) == ("unknown-field", "/filter/items/$some/sku")
    compile_filter({"shelter.city": "Athens", "shelter.address.street": "x"}, document)  # a subtree entry


def test_what_this_backend_rejects_rather_than_guesses():
    assert problem({"status": {"$exists": True}}, typed) == ("unsupported-operator", "/filter/status/$exists")
    assert problem({"status": 3}, typed) == ("invalid-operand", "/filter/status")
    # A profile the endpoint does not offer is refused, not dropped (§2.1).
    with pytest.raises(Problem) as caught:
        compile_filter({"name": {"$like": "a%"}}, document, profiles=["core"])
    assert (caught.value.condition, caught.value.pointer) == ("unsupported-operator", "/filter/name/$like")


def test_paths():
    assert parse_path("shelter.city") == ["shelter", "city"]
    assert parse_path("vaccinations[0].vaccine") == ["vaccinations", 0, "vaccine"]
    assert parse_path("size\\.raw") == ["size.raw"]
    assert parse_path("$$rate") == ["$rate"]


# -- §5.1 structural equality with array and object operands ------------------------------------

STRUCTURED = [
    {"id": "s1", "meta": {"a": 1, "b": [1, None]}, "tags": ["Big", "small"], "items": [{"sku": "A1", "qty": 3}]},
    {"id": "s2", "meta": {"b": [1, None], "a": 1.0}, "tags": [], "items": [{"qty": 3, "sku": "A1"}, {"sku": "B"}]},
    {"id": "s3", "meta": {"a": 1}, "tags": ["x"], "items": []},
    {"id": "s4", "meta": None, "tags": ["small", "Big"]},
    {"id": "s5", "meta": {"a": "1", "b": [1, None]}},
    {"id": "s6"},
]
structured = Store(STRUCTURED)
STRUCTURAL_FILTERS = [
    {"meta": {"$eq": {"a": 1, "b": [1, None]}}},  # member order ignored, 1 == 1.0, a nested null is a value
    {"meta": {"$ne": {"a": 1}}},  # null and absent are UNKNOWN, not unequal
    {"tags": {"$eq": ["Big", "small"]}},  # arrays are order-sensitive
    {"tags": {"$in": [[], ["x"]]}},
    {"tags": {"$nin": [["x"]]}},
    {"items": {"$hasAll": [{"sku": "A1", "qty": 3}]}},
    {"items": {"$some": {"$eq": {"sku": "B"}}}},
    {"meta": {"$eq": {"a": 1, "b": [1]}}},  # a shorter array is unequal
    {"meta": {"$eq": {"a": 1, "c": None}}},  # a missing member is not a null one
]
EXPECTED = [["s1", "s2"], ["s1", "s2", "s5"], ["s1"], ["s2", "s3"], ["s1", "s2", "s4"], ["s1", "s2"], ["s2"], [], []]


@pytest.mark.parametrize("filter,ids", list(zip(STRUCTURAL_FILTERS, EXPECTED)))
def test_structural_equality(filter, ids):
    assert structured.search(filter) == ids


@pytest.mark.skipif(shutil.which("node") is None, reason="the specification's evaluator is JavaScript")
def test_structural_equality_agrees_with_the_specifications_example_evaluator():
    script = (
        f"import {{ evaluate }} from {json.dumps((SPEC / 'examples/http-server/evaluate.mjs').resolve().as_uri())};"
        f"const records = {json.dumps(STRUCTURED)}; const filters = {json.dumps(STRUCTURAL_FILTERS)};"
        "console.log(JSON.stringify(filters.map((f) => evaluate(records, f).map((r) => r.id).sort())));"
    )
    theirs = json.loads(subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert theirs == EXPECTED
    assert [structured.search(f) for f in STRUCTURAL_FILTERS] == theirs


def test_scalars_inside_an_operand_are_bound():
    clause = compile_filter({"meta": {"$eq": {"k": "'; DROP TABLE pets; --"}}}, Binding(fields=["meta"], document=pets.c.doc))
    compiled = select(pets.c.id).where(clause).compile(dialect=sqlite.dialect())
    assert "DROP" not in str(compiled)
