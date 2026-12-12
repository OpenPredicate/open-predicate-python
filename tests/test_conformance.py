"""The specification's conformance vectors, through the compiler, on every backend."""

import pytest

from openpredicate.sql import IMPLEMENTED

from conftest import SPEC
from store import BACKENDS, Store, load

SUITES = {p: load(SPEC / "conformance" / f"{p}.json") for p in IMPLEMENTED}
STORES = {(p, d): Store(s["records"], d) for p, s in SUITES.items() for d in BACKENDS}
CASES = [(p, d, b, v) for p, s in SUITES.items() for d in BACKENDS for b in ("document", "hybrid") for v in s["vectors"]]


@pytest.mark.parametrize("profile,backend,binding,vector", CASES, ids=[f"{p}-{v['id']}-{d}-{b}" for p, d, b, v in CASES])
def test_vector(profile, backend, binding, vector):
    assert STORES[profile, backend].search(vector["filter"], binding) == sorted(vector["expect"]), vector["title"]


@pytest.mark.parametrize("backend", BACKENDS)
def test_the_hostile_vectors_leave_the_store_intact(backend):
    store = STORES["core", backend]
    for vector in SUITES["core"]["vectors"]:
        store.search(vector["filter"])
    first = SUITES["core"]["vectors"][0]
    assert store.search(first["filter"]) == sorted(first["expect"])
