from openpredicate import GRAMMAR_VERSION, grammar

from conftest import spec_json


def test_the_shipped_grammar_is_the_specifications():
    assert grammar() == spec_json("open-predicate-schema.json")


def test_the_grammar_version_is_the_one_in_the_id():
    assert f"/v{GRAMMAR_VERSION}/" in grammar()["$id"]
