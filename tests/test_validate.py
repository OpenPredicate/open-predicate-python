"""The validator agrees with the specification's fixtures, and maps each rejection to its §8 condition."""

import pytest

from openpredicate import Problem, Validator

from conftest import SPEC, spec_json

FIXTURES = SPEC / "tests" / "fixtures"
grammar_only = Validator()


@pytest.mark.parametrize("name", sorted(p.name for p in (FIXTURES / "valid").glob("*.json")))
def test_every_valid_fixture_passes_the_grammar(name):
    fixture = spec_json("tests", "fixtures", "valid", name)
    assert grammar_only.validate(fixture.get("query", fixture)) is None


@pytest.mark.parametrize("name", sorted(p.name for p in (FIXTURES / "invalid").glob("*.json")))
def test_every_invalid_fixture_is_malformed(name):
    problem = grammar_only.validate(spec_json("tests", "fixtures", "invalid", name)["query"])
    assert problem is not None and problem.condition == "malformed-query"


pets = Validator(spec_json("examples", "pet.filter.json"), capabilities=spec_json("examples", "pet.capabilities.json"))

REJECTED = [
    ("a misspelled operator", {"name": {"$eqq": "Ada"}}, "malformed-query", "/filter/name/$eqq"),
    ("a field that is not queryable", {"internalNotes": "x"}, "unknown-field", "/filter/internalNotes"),
    ("an operator outside the profiles", {"name": {"$regex": "^A"}}, "unsupported-operator", "/filter/name/$regex"),
    ("a value outside a closed domain", {"status": "Available"}, "invalid-operand", "/filter/status"),
    ("a date that is not a date", {"born": {"$gte": "yesterday"}}, "invalid-operand", "/filter/born/$gte"),
    ("a malformed $like escape", {"name": {"$like": "a\\b"}}, "invalid-operand", "/filter/name/$like"),
    ("a trailing $like backslash", {"name": {"$ilike": "a\\\\\\"}}, "invalid-operand", "/filter/name/$ilike"),
    ("nesting past maxDepth", {"$not": {"$not": {"$not": {"$not": {"$not": {"$not": {"$not": {"$not": {"$not": {"$not": {"neutered": True}}}}}}}}}}}, "query-too-complex", "/filter"),
    ("a set past maxSetLength", {"name": {"$in": [str(n) for n in range(1001)]}}, "query-too-complex", "/filter/name/$in"),
]


@pytest.mark.parametrize("name,filter,condition,pointer", REJECTED, ids=[r[0] for r in REJECTED])
def test_rejections_name_their_condition_and_clause(name, filter, condition, pointer):
    problem = pets.validate(filter)
    assert problem is not None, "accepted"
    assert (problem.condition, problem.pointer) == (condition, pointer)
    assert problem.to_dict()["type"] == f"https://openpredicate.tech/problems/{condition}"


def test_well_formed_filters_pass():
    for filter in [
        {"status": "available", "species": {"$in": ["cat", "dog"]}},
        {"tags": {"$some": {"$in": ["rescue", "senior"]}}},
        {"name": {"$like": "50\\%%"}},
        {"name": {"$like": "back\\\\slash"}},
        {"$or": [{"microchip": {"$ne": "X"}}, {"microchip": {"$isNull": True}}]},
    ]:
        assert pets.validate(filter) is None, filter


def test_a_rejection_says_what_would_have_been_accepted():
    assert "status" in pets.validate({"colour": "red"}).extra["queryableFields"]
    assert pets.validate({"status": "Available"}).extra["accepted"] == ["available", "pending", "sold"]
    with pytest.raises(Problem):
        pets.check({"colour": "red"})


def test_inside_a_quantifier_the_queryable_fields_are_the_elements_members():
    # §3.5, §8: an element's members come with the array, and are named there as they are written.
    problem = pets.validate({"vaccinations": {"$some": {"$and": [{"vacine": "rabies"}]}}})
    assert problem.condition == "unknown-field"
    assert problem.pointer == "/filter/vaccinations/$some/$and/0/vacine"
    assert problem.extra["queryableFields"] == ["vaccine", "administeredAt", "boosterDue"]
    assert "vaccinations.vaccine" not in pets.validate({"colour": "red"}).extra["queryableFields"]


def test_a_constraint_is_reported_in_the_form_its_type_selects():
    # SPEC §4.7: an object is a constraint object, anything else is the shorthand's scalar.
    as_object = grammar_only.validate({"address": {"city": "Athens"}})
    assert (as_object.condition, as_object.pointer) == ("malformed-query", "/filter/address/city")
    assert "operator" in as_object.detail
    as_scalar = grammar_only.validate({"tags": ["a", "b"]})
    assert (as_scalar.condition, as_scalar.pointer) == ("malformed-query", "/filter/tags")
    assert "'string', 'number', 'boolean', 'null'" in as_scalar.detail
