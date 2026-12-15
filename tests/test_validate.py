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


def _nested(levels: int, inner):
    for _ in range(levels):
        inner = {"$some": inner}
    return inner


QUANTIFIED_PAST_THE_LIMITS = [
    ("150 clauses inside a $some", {"vaccinations": {"$some": {"$or": [{"vaccine": "rabies"}] * 150}}}),
    ("150 clauses inside an $every", {"vaccinations": {"$every": {"$and": [{"vaccine": "rabies"}] * 150}}}),
    ("$some nested past maxDepth", {"m": _nested(10, {"$eq": 1})}),
    ("quantified filters nested past maxDepth", {"a": {"$some": {"b": {"$some": {"c": {"$some": {"d": {"$some": {"e": {"$some": {"f": {"$some": {"g": {"$some": {"h": {"$some": {"i": {"$some": {"j": {"$some": {"k": 1}}}}}}}}}}}}}}}}}}}}}),
    ("a $some under field-level $not past maxDepth", {"m": {"$not": _nested(9, {"$eq": 1})}}),
]


@pytest.mark.parametrize("name,filter", QUANTIFIED_PAST_THE_LIMITS, ids=[q[0] for q in QUANTIFIED_PAST_THE_LIMITS])
def test_quantifiers_count_toward_the_limits_like_any_other_clause(name, filter):
    # §7: $some and $every count toward the nesting-depth and clause limits. Limits are checked
    # before the resource's schema, so the record need not have these paths.
    problem = pets.validate(filter)
    assert problem is not None, "accepted"
    assert (problem.condition, problem.pointer) == ("query-too-complex", "/filter")


def test_quantifiers_within_the_limits_pass():
    assert pets.validate({"vaccinations": {"$some": {"$or": [{"vaccine": "rabies"}] * 90}}}) is None
    assert grammar_only.validate({"m": _nested(9, {"$eq": 1})}) is None  # ten deep, the limit
    tight = Validator(limits={"maxClauses": 3})
    assert tight.validate({"tags": {"$some": {"$eq": "a"}}, "name": "x"}) is None  # tags, its condition, name
    assert tight.validate({"tags": {"$some": {"$eq": "a"}}, "name": "x", "id": 1}).condition == "query-too-complex"


def test_an_unsupported_operator_lists_what_is_accepted_where_it_was_written():
    # §8: acceptedOperators is what the path accepts, or, for a logical operator, the logical ones.
    problem = pets.validate({"name": {"$regex": "^A"}})
    assert problem.condition == "unsupported-operator"
    assert problem.extra["acceptedOperators"] == spec_json("examples", "pet.capabilities.json")["fields"]["name"]["operators"]
    inside = pets.validate({"tags": {"$some": {"$gt": "a"}}})
    assert (inside.condition, inside.pointer) == ("unsupported-operator", "/filter/tags/$some/$gt")
    assert "$startsWith" in inside.extra["acceptedOperators"] and "$gt" not in inside.extra["acceptedOperators"]
    schema = spec_json("examples", "pet.filter.json")
    no_nor = {**schema, "properties": {k: v for k, v in schema["properties"].items() if k != "$nor"}}
    logical = Validator(no_nor).validate({"$nor": [{"name": "x"}]})
    assert (logical.condition, logical.pointer) == ("unsupported-operator", "/filter/$nor")
    assert logical.extra["acceptedOperators"] == ["$and", "$or", "$not"]


def test_inside_a_quantifier_over_scalars_there_are_no_member_paths():
    # §8: inside a quantifier the list is of the members its elements hold; a string has none.
    problem = pets.validate({"tags": {"$some": {"colour": "red"}}})
    assert (problem.condition, problem.pointer) == ("unknown-field", "/filter/tags/$some/colour")
    assert problem.extra["queryableFields"] == []
