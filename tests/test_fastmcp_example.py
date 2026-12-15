"""examples/fastmcp: the tool carries the generated schema verbatim, every rejection is an
isError result naming its §8 condition, and its answers agree with the specification's own
examples, which are an independent implementation over the same records."""

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastmcp")
from fastmcp import Client  # noqa: E402

from conftest import SPEC, spec_json  # noqa: E402

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "fastmcp"
sys.path.insert(0, str(EXAMPLE))
import server  # noqa: E402


def call(filter, **extra):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool("search_pets", {"filter": filter, **extra}, raise_on_error=False)

    return asyncio.run(go())


def test_the_vendored_files_are_the_specifications():
    for name in ("pet.filter.json", "pet.capabilities.json"):
        assert json.loads((EXAMPLE / name).read_text()) == spec_json("examples", name), name


def test_the_tool_schema_is_the_generated_schema_verbatim():
    async def go():
        async with Client(server.mcp) as client:
            return (await client.list_tools())[0].input_schema

    schema = asyncio.run(go())
    assert schema["properties"]["filter"] == spec_json("examples", "pet.filter.json")
    assert schema["required"] == ["filter"]


@pytest.mark.parametrize(
    "filter,condition,pointer",
    [
        ({"name": {"$eqq": "Ada"}}, "malformed-query", "/filter/name/$eqq"),
        ({"internalNotes": "x"}, "unknown-field", "/filter/internalNotes"),
        ({"name": {"$regex": "^A"}}, "unsupported-operator", "/filter/name/$regex"),
        ({"status": "Available"}, "invalid-operand", "/filter/status"),
    ],
)
def test_a_rejection_is_an_is_error_result_naming_its_condition(filter, condition, pointer):
    result = call(filter)
    assert result.is_error
    problem = json.loads(result.content[0].text)
    assert (problem["type"].rsplit("/", 1)[1], problem["pointer"]) == (condition, pointer)


def test_the_tool_names_its_capability_document_and_the_server_serves_it():
    # SPEC.md §2.2: a tool has no collection URL, so the document is a resource the tool names.
    async def go():
        async with Client(server.mcp) as client:
            [tool] = await client.list_tools()
            uri = (tool.meta or {}).get("tech.openpredicate/capabilities")
            listed = await client.list_resources()
            contents = await client.read_resource(uri) if uri else []
            return uri, listed, contents

    uri, listed, contents = asyncio.run(go())
    assert uri, "search_pets does not name its capability document in _meta"
    assert any(str(r.uri) == uri and r.mime_type == "application/json" for r in listed)
    [content] = contents
    assert content.mime_type == "application/json"
    assert json.loads(content.text) == spec_json("examples", "pet.capabilities.json")


def test_the_capability_document_lists_only_what_the_tool_accepts():
    # SPEC.md §2.1, §2.2: a published document lists only accepted operators, and `profiles` only
    # profiles implemented in full. $exists is the operator a typed column cannot answer (§4.2).
    document = json.loads(server.CAPABILITIES_TEXT)
    listing = [path for path, field in document["fields"].items() if "$exists" in field["operators"]]
    assert "weightKg" in listing
    for path in listing:
        for present in (True, False):
            result = call({path: {"$exists": present}})
            assert not result.is_error, (path, result.content[0].text)
    for path in server.BINDING.columns:
        assert "$exists" not in document["fields"][path]["operators"], path


def test_internal_notes_are_never_returned():
    pets = call({"name": {"$startsWith": ""}}, limit=50).structured_content["data"]
    assert len(pets) == len(server.RECORDS)
    assert all("internalNotes" not in p for p in pets)


FILTERS = [
    {"$and": [{"status": "available"}, {"species": {"$in": ["cat", "dog"]}}, {"born": {"$gte": "2019-01-01"}}]},
    {"vaccinations": {"$some": {"vaccine": "rabies", "boosterDue": {"$lt": "2026-01-01"}}}},
    {"microchip": {"$ne": "CHIP-0001"}},
    {"microchip": {"$ne": "CHIP-0001", "$unknownAs": True}},
    {"tags": {"$every": {"$ne": "indoor"}}},
    {"name": {"$ilike": "%o%"}},
    {"weightKg": {"$between": [2, 10]}},
]


@pytest.mark.skipif(shutil.which("node") is None, reason="the specification's evaluator is JavaScript")
def test_answers_agree_with_the_specifications_example_evaluator():
    script = (
        # file:// URLs: a relative $OPENPREDICATE_SPEC would otherwise read as a package name.
        f"import {{ RECORDS }} from {json.dumps((SPEC / 'examples/mcp-server/pets.mjs').resolve().as_uri())};"
        f"import {{ evaluate }} from {json.dumps((SPEC / 'examples/http-server/evaluate.mjs').resolve().as_uri())};"
        f"const filters = {json.dumps(FILTERS)};"
        "console.log(JSON.stringify({ records: RECORDS, ids: filters.map((f) => evaluate(RECORDS, f).map((r) => r.id).sort()) }));"
    )
    theirs = json.loads(subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True).stdout)
    assert theirs["records"] == server.RECORDS, "examples/fastmcp/pets.json has drifted from the specification's pets.mjs"
    for filter, expected in zip(FILTERS, theirs["ids"]):
        ours = sorted(p["id"] for p in call(filter, limit=50).structured_content["data"])
        assert ours == expected, filter
