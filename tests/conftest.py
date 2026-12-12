"""Where the specification checkout is.

The conformance vectors and fixtures are the specification's, not this package's, so the tests
read them from a checkout of OpenPredicate/open-predicate: ``$OPENPREDICATE_SPEC``, or a sibling
directory named ``open-predicate``. CI checks one out.
"""

import json
import os
from pathlib import Path

import pytest

SPEC = Path(os.environ.get("OPENPREDICATE_SPEC", Path(__file__).resolve().parents[2] / "open-predicate"))


def spec_file(*parts: str) -> Path:
    path = SPEC.joinpath(*parts)
    if not path.exists():
        pytest.fail(f"{path} not found: set OPENPREDICATE_SPEC to a checkout of OpenPredicate/open-predicate")
    return path


def spec_json(*parts: str):
    return json.loads(spec_file(*parts).read_text("utf-8"))
