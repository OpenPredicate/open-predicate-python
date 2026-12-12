"""Drives examples/fastmcp/server.py in process, and prints what an agent would see.

    python examples/fastmcp/demo.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from fastmcp import Client

sys.path.insert(0, str(Path(__file__).parent))
from server import mcp  # noqa: E402

CALLS = [
    ("available cats and dogs born since 2019", {"$and": [{"status": "available"}, {"species": {"$in": ["cat", "dog"]}}, {"born": {"$gte": "2019-01-01"}}]}),
    ("a single vaccination that is rabies with a booster due before 2026", {"vaccinations": {"$some": {"vaccine": "rabies", "boosterDue": {"$lt": "2026-01-01"}}}}),
    ("a misspelled operator", {"name": {"$eqq": "Ada"}}),
    ("an operator this endpoint does not offer", {"name": {"$regex": "^A"}}),
    ("a field search does not expose", {"internalNotes": {"$contains": "Pip"}}),
    ("a value outside the field's domain", {"status": "Available"}),
]


async def main() -> None:
    async with Client(mcp) as client:
        tools = await client.list_tools()
        size = len(json.dumps(tools[0].input_schema))
        print(f"tools/list: {tools[0].name}, inputSchema {size:,} characters\n")
        for title, filter in CALLS:
            print(f"— {title}\n  filter: {json.dumps(filter)}")
            result = await client.call_tool("search_pets", {"filter": filter}, raise_on_error=False)
            if result.is_error:
                problem = json.loads(result.content[0].text)
                print(f"  isError: {problem['type'].rsplit('/', 1)[1]} at {problem['pointer']}\n  {problem['detail']}\n")
            else:
                names = [p["name"] for p in result.structured_content["data"]]
                print(f"  {len(names)} pets: {', '.join(names) or '(none)'}\n")


if __name__ == "__main__":
    asyncio.run(main())
