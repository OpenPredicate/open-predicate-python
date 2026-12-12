"""What the vectors do not reach: GLOB escaping, the allowlist inside quantifiers, and the
operands and operators this backend rejects rather than guesses at."""

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import sqlite

from openpredicate import Problem
from openpredicate.sql import Binding, compile_filter, parse_path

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
    assert problem({"name": {"$eq": ["a"]}}, document) == ("unsupported-operator", "/filter/name/$eq")
    # A profile the endpoint does not offer is refused, not dropped (§2.1).
    with pytest.raises(Problem) as caught:
        compile_filter({"name": {"$like": "a%"}}, document, profiles=["core"])
    assert (caught.value.condition, caught.value.pointer) == ("unsupported-operator", "/filter/name/$like")


def test_paths():
    assert parse_path("shelter.city") == ["shelter", "city"]
    assert parse_path("vaccinations[0].vaccine") == ["vaccinations", 0, "vaccine"]
    assert parse_path("size\\.raw") == ["size.raw"]
    assert parse_path("$$rate") == ["$rate"]
