"""Dashboard HTTP server (stdlib). Read-only JSON API + single-page UI; approvals are done via the CLI."""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HTML = (Path(__file__).parent / "index.html").read_text()


def serve(orch, host: str = "127.0.0.1", port: int = 8765) -> None:
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/":
                return self._send(200, HTML.encode(), "text/html; charset=utf-8")
            if u.path == "/api/summary":
                return self._send(200, json.dumps(orch.summary(), default=list).encode(), "application/json")
            if u.path == "/api/tasks":
                rows = [t.__dict__ for t in orch.store.tasks()]
                return self._send(200, json.dumps(rows, default=str).encode(), "application/json")
            if u.path == "/api/events":
                tid = parse_qs(u.query).get("task", [None])[0]
                rows = orch.store.q("SELECT * FROM events WHERE (? IS NULL OR task_id=?) ORDER BY id DESC LIMIT 300", (tid, tid))
                return self._send(200, json.dumps(rows).encode(), "application/json")
            self._send(404, b"not found", "text/plain")

    srv = ThreadingHTTPServer((host, port), H)
    print(f"dashboard: http://{host}:{port}")
    srv.serve_forever()
