"""An HTTP adapter for the specification's conformance runner.

    python tests/conformance_server.py <vectors.json> [port] [sqlite|postgresql]
    node <spec>/tools/generate-filter-schema.mjs conformance --url http://127.0.0.1:<port>/ --vectors <vectors.json>

It loads the vector file's records into the database (SQLite, or PostgreSQL at
``$OPENPREDICATE_POSTGRES_URL``) and answers ``POST {"filter": ...}`` with the
matching ids, through the same parse, validation and compiler an application would use. A
rejection is a 400, which the runner reports as that vector's failure.
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from openpredicate import Problem, Validator, parse_strict  # noqa: E402
from store import Store, load  # noqa: E402

validator = Validator()


def serve(vectors: Path, port: int = 0, backend: str = "sqlite") -> ThreadingHTTPServer:
    store = Store(load(vectors)["records"], backend)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            body = self.rfile.read(int(self.headers.get("content-length", 0)))
            try:
                filter = parse_strict(body)["filter"]
                validator.check(filter)
                status, payload = 200, store.search(filter)
            except Problem as problem:
                status, payload = 400, problem.to_dict()
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args) -> None:
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    server = serve(Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 8765, sys.argv[3] if len(sys.argv) > 3 else "sqlite")
    print(f"http://127.0.0.1:{server.server_address[1]}/", flush=True)
    server.serve_forever()
