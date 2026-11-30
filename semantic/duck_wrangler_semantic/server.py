"""The semantic layer's HTTP server, reached only by the web app over the internal network.

It has no public port and never sees an API token: the web app checks the token and its scope, then posts
{"op", "run_id", "args", "token"} to /v1/call, where `token` is the read-scaling token the worker sealed for this
service, still sealed. Answers are {"result": …} or {"error": {"kind", "message"}}.
"""

import argparse
import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from duck_wrangler_semantic.service import Service, ServiceError

log = logging.getLogger("duck_wrangler_semantic")

STATUS = {"invalid": 400, "forbidden": 403, "not_found": 404, "timeout": 504, "unavailable": 503}
MAX_BODY = 256 * 1024


def make_handler(service: Service) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send(self, status: int, body: dict[str, Any]) -> None:
            data = json.dumps(body, default=str).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _error(self, status: int, kind: str, message: str) -> None:
            self._send(status, {"error": {"kind": kind, "message": message}})

        def do_GET(self) -> None:
            if self.path == "/healthz":
                self._send(200, {"ok": True})
            else:
                self._error(404, "not_found", "Not found.")

        def do_POST(self) -> None:
            if self.path != "/v1/call":
                self._error(404, "not_found", "Not found.")
                return
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_BODY:
                self._error(400, "invalid", "Send a JSON body.")
                return
            try:
                body = json.loads(self.rfile.read(length))
                op, run_id = body["op"], int(body["run_id"])
                args = body.get("args") or {}
                assert isinstance(op, str) and isinstance(args, dict)
            except ValueError, KeyError, TypeError, AssertionError:
                self._error(400, "invalid", "Send {op, run_id, args, token} as JSON.")
                return
            try:
                result = service.call(op, run_id, args, body.get("token"))
            except ServiceError as e:
                self._error(STATUS.get(e.kind, 400), e.kind, e.message)
                return
            except Exception:
                log.exception("%s on run %s failed", op, run_id)
                self._error(500, "error", "The semantic layer failed; its log says why.")
                return
            self._send(200, {"result": result})

        def log_message(self, format: str, *args: Any) -> None:
            log.info("%s %s", self.address_string(), format % args)

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(prog="duck-wrangler-semantic")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # MetricFlow logs each plan it makes at INFO, which would drown out the requests.
    logging.getLogger("metricflow").setLevel(logging.WARNING)
    logging.getLogger("metricflow_semantics").setLevel(logging.WARNING)
    service = Service(
        artifacts_dir=Path(os.environ.get("DUCK_WRANGLER_ARTIFACTS_DIR", "/var/lib/duck-wrangler/artifacts")),
        private_key=os.environ.get("DUCK_WRANGLER_SEMANTIC_PRIVATE_KEY") or None,
    )
    if service.box is None:
        log.warning(
            "DUCK_WRANGLER_SEMANTIC_PRIVATE_KEY isn't set: metrics can be listed and compiled, not run"
        )
    server = ThreadingHTTPServer((args.host, args.port), make_handler(service))
    log.info("Semantic layer listening on %s:%s", args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Stopped")
