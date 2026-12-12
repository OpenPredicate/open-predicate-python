import pytest

from openpredicate import Problem, parse_strict


def pointer_of(text):
    with pytest.raises(Problem) as caught:
        parse_strict(text)
    assert caught.value.condition == "malformed-query"
    return caught.value.pointer


def test_parses_what_json_parses():
    assert parse_strict('{"a": [1, "x,]}", {}], "b": {"c": null}}') == {"a": [1, "x,]}", {}], "b": {"c": None}}


def test_a_repeated_member_is_rejected_where_it_repeats():
    # SPEC.md §2.3
    assert pointer_of('{"filter": {"weightKg": {"$gt": 1, "$gt": 9}}}') == "/filter/weightKg/$gt"
    assert pointer_of('{"filter": {"$or": [{"a": 1}, {"b": 1, "b": 2}]}}') == "/filter/$or/1/b"
    assert pointer_of('{"a/b": 1, "a/b": 2}') == "/a~1b"


def test_the_same_name_in_different_objects_is_fine():
    assert parse_strict('{"a": {"x": 1}, "b": {"x": 2}}') == {"a": {"x": 1}, "b": {"x": 2}}


def test_text_that_is_not_json_is_malformed():
    assert pointer_of("{nope") == ""
    assert pointer_of('{"a": NaN}') == ""
