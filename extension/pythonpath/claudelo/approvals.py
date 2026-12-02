"""Receives permission requests from approver.py for the sidebar panels.

One small HTTP server per LibreOffice process, bound to 127.0.0.1 on a random
port. Each panel registers a handler and gets its own random token; approver.py
sends that token, so a request reaches the panel whose Claude asked, and nothing
else on the machine can answer for it. The handler blocks until the user
decides and returns {"behavior": "allow"} or {"behavior": "deny", ...}."""

from __future__ import annotations

import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

from . import core

Handler = Callable[[dict], dict]

_lock = threading.Lock()
_handlers: dict[str, Handler] = {}
_server: ThreadingHTTPServer | None = None


class _Req(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _reply(self, code: int, obj: dict):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        port = self.server.server_address[1]
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return self._reply(403, {"error": "forbidden"})
        token = self.headers.get("X-Token", "")
        with _lock:
            fn = next((h for t, h in _handlers.items() if secrets.compare_digest(t, token)), None)
        if fn is None:
            return self._reply(403, {"error": "forbidden"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            return self._reply(200, fn(body))
        except Exception as e:
            core.log(f"approvals: {e!r}")
            return self._reply(200, {"behavior": "deny", "message": "Could not ask the user."})


def register(fn: Handler) -> tuple[str, str]:
    """Start the server if needed; returns (url, token) for run_claude(approval=...)."""
    global _server
    with _lock:
        if _server is None:
            _server = ThreadingHTTPServer(("127.0.0.1", 0), _Req)
            _server.daemon_threads = True
            threading.Thread(target=_server.serve_forever, daemon=True).start()
        token = secrets.token_urlsafe(24)
        _handlers[token] = fn
        return f"http://127.0.0.1:{_server.server_address[1]}/", token


def unregister(token: str) -> None:
    with _lock:
        _handlers.pop(token, None)
