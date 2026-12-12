"""The specification's own conformance runner, driven against this package over HTTP."""

import json
import shutil
import subprocess
import threading

import pytest

from openpredicate.sql import IMPLEMENTED

from conformance_server import serve
from conftest import SPEC
from store import BACKENDS


@pytest.mark.skipif(shutil.which("node") is None, reason="the runner is a Node CLI")
@pytest.mark.parametrize("profile", IMPLEMENTED)
@pytest.mark.parametrize("backend", BACKENDS)
def test_the_runner_passes_every_vector(profile, backend):
    vectors = SPEC / "conformance" / f"{profile}.json"
    server = serve(vectors, backend=backend)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        run = subprocess.run(
            ["node", str(SPEC / "tools" / "generate-filter-schema.mjs"), "conformance",
             "--url", f"http://127.0.0.1:{server.server_address[1]}/", "--vectors", str(vectors), "--json"],
            capture_output=True, text=True, timeout=120,
        )
    finally:
        server.shutdown()
    outcome = json.loads(run.stdout)
    assert outcome["failed"] == 0, json.dumps([r for r in outcome["results"] if not r["pass"]], indent=2)
    assert run.returncode == 0
