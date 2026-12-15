"""What the vectors do not reach: pattern escaping, collation, the allowlist inside quantifiers,
and the operands and operators a backend rejects rather than guesses at. Every search runs on each
backend in ``store.BACKENDS``."""

import json
import shutil
import subprocess

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite

from openpredicate import Problem, Validator
from openpredicate.sql import IMPLEMENTED, Binding, compile_filter, parse_path

from conftest import SPEC
from store import BACKENDS, Store, pets

RECORDS = [
    {"id": "r1", "name": "a*b", "status": "x", "tags": ["Big", "small"], "items": [{"sku": "A1", "qty": 3}], "pair": ["p", "q"]},
    {"id": "r2", "name": "aXb", "status": "x", "tags": [], "items": [{"sku": "B1", "qty": 5}, {"sku": "A2", "qty": 1}], "pair": {"0": "p"}},
    {"id": "r3", "name": "A[b]?", "status": "Y", "items": []},
    {"id": "r4", "name": "z", "status": "y", "tags": ["x"], "items": [{"sku": "C1"}]},
]
stores = {b: Store(RECORDS, b) for b in BACKENDS}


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
        # §5.2: code point order, whatever the database's collation. Under en_US, "A[b]?" sorts
        # after "a" and "a*b" before "Z".
        ({"name": {"$lt": "a"}}, ["r3"]),
        ({"name": {"$gt": "Z"}}, ["r1", "r2", "r4"]),
        ({"status": {"$lt": "x"}}, ["r3"]),
        # §3.4: a key needs an object and an index an array, as the specification's evaluator has it.
        ({"pair[0]": "p"}, ["r1"]),
        ({"pair.0": "p"}, ["r2"]),
        # A quantifier or $size on a value that is not an array is UNKNOWN, never an error.
        ({"name": {"$some": {"$eq": "z"}}}, []),
        ({"$not": {"name": {"$size": 1}}}, []),
        ({"pair": {"$size": 2}}, ["r1"]),
    ],
)
@pytest.mark.parametrize("backend", BACKENDS)
def test_matches(filter, ids, backend):
    assert stores[backend].search(filter) == ids


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_typed_string_column_orders_by_code_point_too(backend):
    assert stores[backend].search({"status": {"$lt": "x"}}, "hybrid") == ["r3"]


NULLABLE = [{"id": "n1", "status": "x"}, {"id": "n2", "status": ""}, {"id": "n3", "status": None}, {"id": "n4"}]
nullable = {b: Store(NULLABLE, b) for b in BACKENDS}


@pytest.mark.parametrize("op", ["$startsWith", "$endsWith", "$contains", "$like", "$ilike"])
@pytest.mark.parametrize("operand", ["", "%", "x"])
@pytest.mark.parametrize("binding", ["document", "hybrid"])
@pytest.mark.parametrize("backend", BACKENDS)
def test_a_string_operator_is_unknown_for_null_even_with_an_empty_operand(op, operand, binding, backend):
    # §4.3: defined on strings only, so null and absent are UNKNOWN. An empty operand is TRUE for
    # every string (§5.6), and that has to stop at the NULL a typed column stores for both.
    store = nullable[backend]
    if op in ("$like", "$ilike"):
        matches = {"": ["n2"], "%": ["n1", "n2"], "x": ["n1"]}[operand]
    else:
        matches = {"": ["n1", "n2"], "%": [], "x": ["n1"]}[operand]
    assert store.search({"status": {op: operand}}, binding) == matches
    negated = {"$like": "$nlike", "$ilike": "$nilike"}.get(op)
    others = sorted({"n1", "n2"} - set(matches))
    assert store.search({"status": {"$not": {op: operand}}}, binding) == others
    if negated:
        assert store.search({"status": {negated: operand}}, binding) == others
    assert store.search({"status": {op: operand, "$unknownAs": True}}, binding) == sorted([*matches, "n3", "n4"])


ESCAPES = [{"id": "e1", "s": "100%"}, {"id": "e2", "s": "1000"}, {"id": "e3", "s": "a_b"}, {"id": "e4", "s": "axb"}, {"id": "e5", "s": "back\\slash"}]
escapes = {b: Store(ESCAPES, b) for b in BACKENDS}


@pytest.mark.parametrize(
    "filter,ids",
    [
        ({"s": {"$like": "100\\%"}}, ["e1"]),
        ({"s": {"$like": "100%"}}, ["e1", "e2"]),
        ({"s": {"$like": "a\\_b"}}, ["e3"]),
        ({"s": {"$like": "a_b"}}, ["e3", "e4"]),
        ({"s": {"$like": "back\\\\slash"}}, ["e5"]),
        ({"s": {"$ilike": "A\\_B"}}, ["e3"]),
        ({"s": {"$contains": "_"}}, ["e3"]),
    ],
)
@pytest.mark.parametrize("backend", BACKENDS)
def test_like_escapes(filter, ids, backend):
    assert escapes[backend].search(filter) == ids


def test_operands_and_paths_are_bound_not_written_into_the_sql():
    clause = compile_filter({"name": {"$in": ["'; DROP TABLE pets; --"]}}, Binding(fields=["name"], document=pets.c.doc))
    compiled = select(pets.c.id).where(clause).compile(dialect=sqlite.dialect())
    assert "DROP" not in str(compiled) and '$."name"' not in str(compiled)
    assert "'; DROP TABLE pets; --" in compiled.params.values()


def test_operands_and_paths_are_bound_on_postgresql_too():
    hostile = "'; DROP TABLE pets; --"
    filter = {"$and": [{"name": {"$in": [hostile]}}, {"name": {"$like": hostile}}, {"name": {"$lt": hostile}}, {"meta": {"$eq": {"k": hostile}}}, {"name": {"$contains": hostile}}]}
    clause = compile_filter(filter, Binding(fields=["name", "meta"], document=pets.c.doc, dialect="postgresql"))
    compiled = select(pets.c.id).where(clause).compile(dialect=postgresql.dialect())
    assert "DROP" not in str(compiled) and "name" not in str(compiled).replace("pets.", "")
    assert "name" in compiled.params.values()


@pytest.mark.skipif("postgresql" not in BACKENDS, reason="needs OPENPREDICATE_POSTGRES_URL")
def test_a_json_column_is_cast_to_jsonb():
    from sqlalchemy import JSON, Column, MetaData, String, Table

    store = stores["postgresql"]
    table = Table("op_json_doc", MetaData(), Column("id", String, primary_key=True), Column("doc", JSON))
    table.drop(store.engine, checkfirst=True)
    table.create(store.engine)
    try:
        with store.engine.begin() as conn:
            conn.execute(table.insert(), [{"id": r["id"], "doc": r} for r in RECORDS])
            clause = compile_filter({"tags": {"$eq": ["Big", "small"]}, "name": {"$like": "a_b"}}, Binding(fields=["tags", "name"], document=table.c.doc, dialect="postgresql"))
            assert list(conn.execute(select(table.c.id).where(clause)).scalars()) == ["r1"]
            clause = compile_filter({"items": {"$some": {"qty": {"$gt": 4}}}}, Binding(fields=["items.*"], document=table.c.doc, dialect="postgresql"))
            assert list(conn.execute(select(table.c.id).where(clause)).scalars()) == ["r2"]
    finally:
        table.drop(store.engine)


def test_a_dialect_is_checked():
    with pytest.raises(ValueError):
        Binding(fields=["a"], dialect="mysql")


def problem(filter, binding):
    with pytest.raises(Problem) as caught:
        compile_filter(filter, binding)
    return caught.value.condition, caught.value.pointer


document = Binding(fields=["name", "items", "shelter.*"], document=pets.c.doc)
typed = Binding(fields=["status"], document=pets.c.doc, columns={"status": pets.c.status})


def test_the_allowlist_is_enforced_at_every_depth():
    assert problem({"secret": 1}, document) == ("unknown-field", "/filter/secret")
    assert problem({"$or": [{"name": "a"}, {"secret": 1}]}, document) == ("unknown-field", "/filter/$or/1/secret")
    # Inside a quantifier over an allowed array, the elements' members come with it (§3.5).
    compile_filter({"items": {"$some": {"sku": "A1"}}}, document)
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
    assert parse_path("$$") == ["$"]
    assert parse_path("a.$b") == ["a", "$b"]
    assert parse_path("m[0][12]") == ["m", 0, 12]


def test_every_escape_of_the_path_grammar():
    # §3.2: a \ escapes . [ ] and \ itself, each standing for the literal character.
    assert parse_path("l\\[0\\]") == ["l[0]"]
    assert parse_path("back\\\\slash.x") == ["back\\slash", "x"]
    assert parse_path("a\\]\\[\\.\\\\[3]") == ["a][.\\", 3]
    assert parse_path("x.\\\\") == ["x", "\\"]


@pytest.mark.parametrize(
    "path",
    [
        "",
        "a\\",  # a trailing \
        "a\\b",  # \ before a character it does not escape
        "\\$a",
        "a..b",
        ".a",
        "a.",
        "[0]",
        "a.[0]",
        "a]",
        "a[",
        "a[]",
        "a[x]",
        "a[-1]",
        "a[١]",  # an Arabic-Indic digit: the grammar's DIGIT is ASCII
        "a[0]b",
        "$a",
        "a\tb",  # unescaped excludes the control characters
    ],
)
def test_what_the_path_grammar_does_not_produce(path):
    with pytest.raises(ValueError):
        parse_path(path)


def test_a_malformed_path_is_malformed_query():
    # §8: unknown-field is for a path that is well-formed; one that is not is malformed.
    binding = Binding(fields=["a\\b", "a"], document=pets.c.doc)
    assert problem({"a\\b": 1}, binding) == ("malformed-query", "/filter/a\\b")
    assert problem({"$or": [{"a": 1}, {"a[x]": 1}]}, binding) == ("malformed-query", "/filter/$or/1/a[x]")


KEYS = [
    {"id": "k1", "l[0]": 1, "back\\slash": {"x": 2}, "a.b": 3, "]": 4},
    {"id": "k2", "l": [1], "back": {"slash": 2}, "a": {"b": 3}},
]
keys = {b: Store(KEYS, b) for b in BACKENDS}


@pytest.mark.parametrize(
    "filter,ids",
    [
        ({"l\\[0\\]": 1}, ["k1"]),
        ({"l[0]": 1}, ["k2"]),
        ({"back\\\\slash.x": 2}, ["k1"]),
        ({"a\\.b": 3}, ["k1"]),
        ({"a.b": 3}, ["k2"]),
        ({"\\]": 4}, ["k1"]),
    ],
)
@pytest.mark.parametrize("backend", BACKENDS)
def test_escaped_keys_are_read(filter, ids, backend):
    assert keys[backend].search(filter) == ids


def test_an_escaped_key_is_allowed_by_its_escaped_name():
    # §3.5: the allowlist names a key as a path does, escapes included.
    binding = Binding(fields=["l\\[0\\]"], document=pets.c.doc)
    compile_filter({"l\\[0\\]": 1}, binding)
    assert problem({"l[0]": 1}, binding) == ("unknown-field", "/filter/l[0]")


# -- §2.1, §5.11: refs is not implemented, so a reference is refused, not compared as data -------

REFERENCES = [
    ({"name": {"$eq": {"$field": "status"}}}, document, "/filter/name/$eq/$field"),
    ({"name": {"$ne": {"$literal": {"a": 1}}}}, document, "/filter/name/$ne/$literal"),
    ({"name": {"$in": ["x", {"$field": "status"}]}}, document, "/filter/name/$in/1/$field"),
    ({"name": {"$nin": [{"$literal": "x"}]}}, document, "/filter/name/$nin/0/$literal"),
    ({"name": {"$gt": {"$field": "status"}}}, document, "/filter/name/$gt/$field"),
    ({"name": {"$between": [1, {"$field": "status"}]}}, document, "/filter/name/$between/1/$field"),
    ({"name": {"$nbetween": [{"$field": "status"}, "z"]}}, document, "/filter/name/$nbetween/0/$field"),
    ({"items": {"$hasAll": [{"$field": "name"}]}}, document, "/filter/items/$hasAll/0/$field"),
    ({"items": {"$some": {"$eq": {"$field": "name"}}}}, document, "/filter/items/$some/$eq/$field"),
    ({"items": {"$size": {"$gte": {"$field": "name"}}}}, document, "/filter/items/$size/$gte/$field"),
    ({"status": {"$eq": {"$field": "name"}}}, typed, "/filter/status/$eq/$field"),
    ({"status": {"$lt": {"$field": "name"}}}, typed, "/filter/status/$lt/$field"),
]


@pytest.mark.parametrize("filter,binding,where", REFERENCES)
def test_a_reference_is_unsupported_operator(filter, binding, where):
    assert problem(filter, binding) == ("unsupported-operator", where)


def test_an_object_operand_with_another_dollar_member_is_malformed():
    # §5.11, and the grammar's PlainValue: in an object operand, `$` is reserved for $field and $literal.
    assert problem({"name": {"$eq": {"$fields": "status"}}}, document) == ("malformed-query", "/filter/name/$eq")
    assert problem({"name": {"$eq": {"$field": "status", "x": 1}}}, document) == ("malformed-query", "/filter/name/$eq")
    compile_filter({"name": {"$eq": [{"$field": "status"}]}}, document)  # inside an array, it is data


# -- §3.3, §8: a misspelled operator is malformed-query, whichever component meets it ------------

MISSPELLED = [
    ({"name": {"$eqq": 1}}, "/filter/name/$eqq"),
    ({"name": {"$gt": 1, "$startswith": "a"}}, "/filter/name/$startswith"),
    ({"items": {"$some": {"$eqq": 1}}}, "/filter/items/$some/$eqq"),
    ({"name": {"$not": {"$likee": "a"}}}, "/filter/name/$not/$likee"),
    ({"name": {"$and": [{"name": 1}]}}, "/filter/name/$and"),  # a logical operator is not a field's
    ({"name": {"$field": "status"}}, "/filter/name/$field"),  # nor is a reference
]


@pytest.mark.parametrize("filter,where", MISSPELLED)
def test_a_misspelled_operator_is_malformed_query(filter, where):
    assert problem(filter, document) == ("malformed-query", where)
    assert Validator().validate(filter).condition == "malformed-query"  # as the validator has it


def test_an_operator_of_the_language_not_offered_is_still_unsupported():
    assert problem({"name": {"$regex": "^a"}}, document) == ("unsupported-operator", "/filter/name/$regex")
    assert problem({"name": {"$type": "string"}}, document) == ("unsupported-operator", "/filter/name/$type")


# -- §5.1 structural equality with array and object operands ------------------------------------

STRUCTURED = [
    {"id": "s1", "meta": {"a": 1, "b": [1, None]}, "tags": ["Big", "small"], "items": [{"sku": "A1", "qty": 3}]},
    {"id": "s2", "meta": {"b": [1, None], "a": 1.0}, "tags": [], "items": [{"qty": 3, "sku": "A1"}, {"sku": "B"}]},
    {"id": "s3", "meta": {"a": 1}, "tags": ["x"], "items": []},
    {"id": "s4", "meta": None, "tags": ["small", "Big"]},
    {"id": "s5", "meta": {"a": "1", "b": [1, None]}},
    {"id": "s6"},
]
structured = {b: Store(STRUCTURED, b) for b in BACKENDS}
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
@pytest.mark.parametrize("backend", BACKENDS)
def test_structural_equality(filter, ids, backend):
    assert structured[backend].search(filter) == ids


@pytest.mark.skipif(shutil.which("node") is None, reason="the specification's evaluator is JavaScript")
def test_structural_equality_agrees_with_the_specifications_example_evaluator():
    script = (
        f"import {{ evaluate }} from {json.dumps((SPEC / 'examples/http-server/evaluate.mjs').resolve().as_uri())};"
        f"const records = {json.dumps(STRUCTURED)}; const filters = {json.dumps(STRUCTURAL_FILTERS)};"
        "console.log(JSON.stringify(filters.map((f) => evaluate(records, f).map((r) => r.id).sort())));"
    )
    theirs = json.loads(subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert theirs == EXPECTED
    for store in structured.values():
        assert [store.search(f) for f in STRUCTURAL_FILTERS] == theirs


def test_scalars_inside_an_operand_are_bound():
    clause = compile_filter({"meta": {"$eq": {"k": "'; DROP TABLE pets; --"}}}, Binding(fields=["meta"], document=pets.c.doc))
    compiled = select(pets.c.id).where(clause).compile(dialect=sqlite.dialect())
    assert "DROP" not in str(compiled)


def test_exposing_an_array_exposes_its_elements_members():
    # §3.5: allowing vaccinations allows every member of its elements, at every depth.
    binding = Binding(fields=["vaccinations", "name"], document=pets.c.doc)
    compile_filter({"vaccinations": {"$some": {"vaccine": "rabies"}}}, binding)
    compile_filter({"vaccinations": {"$every": {"boosterDue": {"$exists": True}}}}, binding)
    with pytest.raises(Problem) as raised:
        compile_filter({"colour": "red"}, binding)
    assert raised.value.condition == "unknown-field"
    assert raised.value.extra["queryableFields"] == ["name", "vaccinations"]


# -- §8: an unsupported operator says what is accepted where it was written ----------------------


def test_an_unsupported_operator_carries_the_accepted_operators():
    def accepted(filter, binding, profiles=IMPLEMENTED):
        with pytest.raises(Problem) as caught:
            compile_filter(filter, binding, profiles=profiles)
        assert caught.value.condition == "unsupported-operator"
        return caught.value.extra["acceptedOperators"]

    on_name = accepted({"name": {"$like": "a%"}}, document, ["core"])
    assert on_name == ["$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$in", "$nin", "$exists", "$isNull", "$not", "$unknownAs"]
    assert accepted({"name": {"$eq": {"$field": "status"}}}, document, ["core"]) == on_name  # a reference too
    assert "$regex" not in accepted({"name": {"$regex": "^a"}}, document)
    # A typed column cannot answer $exists (§4.2), so it is not among what the column accepts.
    on_status = accepted({"status": {"$exists": True}}, typed)
    assert "$like" in on_status and "$exists" not in on_status
    # A logical operator lists the logical operators accepted: here, none.
    assert accepted({"$and": [{"name": {"$like": "a%"}}]}, document, ["strings"]) == []
    assert accepted({"name": {"$eq": "a"}}, document, ["strings"]) == ["$like", "$nlike", "$ilike", "$nilike", "$startsWith", "$endsWith", "$contains"]


@pytest.mark.parametrize("backend", BACKENDS)
def test_an_element_always_exists(backend):
    # §5.10: $exists is total, and an array's element is present. r3 has no tags; r2's are empty.
    assert stores[backend].search({"tags": {"$some": {"$exists": True}}}) == ["r1", "r4"]
    assert stores[backend].search({"tags": {"$every": {"$exists": False}}}) == ["r2"]


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_typed_column_reports_an_absent_field_as_null(backend):
    # §4.2: a store that can't tell absent from null documents which it reports. The README says
    # null; the document binding keeps them apart. n3's status is null, n4 has none.
    store = nullable[backend]
    assert store.search({"status": {"$isNull": True}}) == ["n3"]
    assert store.search({"status": {"$isNull": True}}, "hybrid") == ["n3", "n4"]
    assert store.search({"$not": {"status": {"$ne": None}}}, "hybrid") == ["n3", "n4"]
