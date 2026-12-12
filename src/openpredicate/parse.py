"""Reading a request body, so that the filter that is validated is the filter that runs."""

from __future__ import annotations

import json
from typing import Any

from .problem import Problem, escape


class _Repeated(dict):
    """An object in which a member name occurred twice. Holds the name until its path is known."""

    repeated: str


def _pairs(pairs: list[tuple[str, Any]]) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            marked = _Repeated(out)
            marked.repeated = key
            return marked
        out[key] = value
    return out


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _find(node: Any, path: str) -> str | None:
    if isinstance(node, _Repeated):
        return f"{path}/{escape(node.repeated)}"
    if isinstance(node, dict):
        for key, value in node.items():
            found = _find(value, f"{path}/{escape(key)}")
            if found:
                return found
    elif isinstance(node, list):
        for n, value in enumerate(node):
            found = _find(value, f"{path}/{n}")
            if found:
                return found
    return None


def parse_strict(text: str | bytes) -> Any:
    """``json.loads``, except that a repeated member name is rejected with ``malformed-query``.

    SPEC.md §2.3 requires it. A JSON parser that keeps the last occurrence, as ``json.loads`` does,
    would validate ``{"$gt": 1}`` from ``{"$gt": 9, "$gt": 1}`` while a component that keeps the
    first ran ``{"$gt": 9}``. ``NaN`` and ``Infinity``, which ``json.loads`` accepts and JSON does
    not, are rejected too.
    """
    try:
        value = json.loads(text, object_pairs_hook=_pairs, parse_constant=_reject_constant)
    except ValueError as error:
        raise Problem("malformed-query", f"The body is not JSON: {error}", "") from None
    repeated = _find(value, "")
    if repeated is not None:
        name = repeated.rsplit("/", 1)[1].replace("~1", "/").replace("~0", "~")
        raise Problem("malformed-query", f'The member "{name}" appears twice.', repeated)
    return value
