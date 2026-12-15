"""The five rejection conditions of SPEC.md §8, as an exception that renders as RFC 9457."""

from __future__ import annotations

from typing import Any, Literal

Condition = Literal[
    "malformed-query",
    "unknown-field",
    "unsupported-operator",
    "invalid-operand",
    "query-too-complex",
]

TITLES: dict[str, str] = {
    "malformed-query": "Malformed query",
    "unknown-field": "Unknown field",
    "unsupported-operator": "Unsupported operator",
    "invalid-operand": "Invalid operand",
    "query-too-complex": "Query too complex",
}

PROBLEM_BASE = "https://openpredicate.tech/problems/"


def escape(token: object) -> str:
    """One RFC 6901 reference token."""
    return str(token).replace("~", "~0").replace("/", "~1")


def pointer(path: list[object] | tuple[object, ...], prefix: str = "") -> str:
    return prefix + "".join(f"/{escape(p)}" for p in path)


class Problem(Exception):
    """A rejected filter. ``condition`` is one of the five §8 conditions; ``pointer`` is a JSON
    Pointer into the request body. ``extra`` carries the recovery members §8 recommends:
    ``queryableFields`` for ``unknown-field``, ``acceptedOperators`` for ``unsupported-operator``
    (the operators accepted where the clause was written: the path's, or the logical operators),
    and ``accepted`` for ``invalid-operand``."""

    def __init__(self, condition: Condition, detail: str, pointer: str = "", **extra: Any) -> None:
        super().__init__(f"{condition}: {detail}")
        self.condition = condition
        self.detail = detail
        self.pointer = pointer
        self.extra = extra

    def to_dict(self) -> dict[str, Any]:
        """The problem as RFC 9457 Problem Details, for ``application/problem+json``."""
        return {
            "type": PROBLEM_BASE + self.condition,
            "title": TITLES[self.condition],
            "status": 400,
            "detail": self.detail,
            "pointer": self.pointer,
            **self.extra,
        }

    def __repr__(self) -> str:
        return f"Problem({self.condition!r}, {self.detail!r}, pointer={self.pointer!r})"
