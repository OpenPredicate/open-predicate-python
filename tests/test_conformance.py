"""The specification's conformance vectors, through the compiler and SQLite."""

import pytest

from openpredicate.sql import IMPLEMENTED

from conftest import SPEC
from store import Store, load

SUITES = {p: load(SPEC / "conformance" / f"{p}.json") for p in IMPLEMENTED}
STORES = {p: Store(s["records"]) for p, s in SUITES.items()}
CASES = [(p, b, v) for p, s in SUITES.items() for b in ("document", "hybrid") for v in s["vectors"]]


@pytest.mark.parametrize("profile,binding,vector", CASES, ids=[f"{p}-{v['id']}-{b}" for p, b, v in CASES])
def test_vector(profile, binding, vector):
    assert STORES[profile].search(vector["filter"], binding) == sorted(vector["expect"]), vector["title"]


def test_the_hostile_vectors_leave_the_store_intact():
    store = STORES["core"]
    for vector in SUITES["core"]["vectors"]:
        store.search(vector["filter"])
    first = SUITES["core"]["vectors"][0]
    assert store.search(first["filter"]) == sorted(first["expect"])
