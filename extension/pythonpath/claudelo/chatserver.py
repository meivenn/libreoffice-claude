"""Local web server behind the Claude chat window.

Runs inside LibreOffice (in a background thread), bound to 127.0.0.1 on a
random port. Every API call must carry a random per-session token, and the
Host header must be the loopback address, so web pages in a browser can't
drive it. UNO work is handed to LibreOffice's main thread via call_main().
"""

from __future__ import annotations

import json
import mimetypes
import os
import secrets
import shutil
import subprocess
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from . import core

HERE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(HERE)), "web")
DEFAULT_LOGO = os.path.join(os.path.dirname(os.path.dirname(HERE)), "icons", "claude-64.png")
DEFAULT_THINKING = os.path.join(os.path.dirname(os.path.dirname(HERE)), "icons", "thinking.svg")

SYSTEM = """You are Claude, chatting with the user in a window next to LibreOffice. A message
may start with a [LibreOffice ...] block describing their current document and selection;
use it as context. You can use Markdown (it is rendered).

When the user wants text for their document (a rewrite, a paragraph, a list...), reply with
just that text, without a preamble and without Markdown formatting, so they can click
Insert or Replace to put it into the document as-is."""

EDIT_SYSTEM = """

You also have `libreoffice` tools that change the document directly, and the user has
allowed you to use them. The document is open in the user's LibreOffice window: use the
live tools (get_active_document, read_active_document, get_selection, insert_text) or, if
it has a path, the path-based tools with that path. Changes appear immediately. Don't save
unless asked. After making changes, say briefly what you changed."""

KIND_NAMES = {"text": "Writer", "spreadsheet": "Calc", "presentation": "Impress", "drawing": "Draw"}


def call_main(uno_ctx, fn: Callable[[], Any], timeout: float = 15) -> Any:
    """Run fn on LibreOffice's main thread and wait for its result."""
    done = threading.Event()
    box: dict = {}

    def run():
        try:
            box["value"] = fn()
        except Exception as e:
            box["error"] = e
        finally:
            done.set()

    core.on_main_thread(uno_ctx, run)
    if not done.wait(timeout):
        raise RuntimeError("LibreOffice is busy (is a dialog open?). Try again.")
    if "error" in box:
        raise box["error"]
    return box.get("value")


class ChatState:
    def __init__(self, uno_ctx):
        self.ctx = uno_ctx
        self.session_id: str | None = None
        self.procs: list = []
        self.busy = False
        self.lock = threading.Lock()

    # ---- document access (main thread)

    def _doc(self):
        desk = self.ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", self.ctx)
        doc = desk.getCurrentComponent()
        if doc is None or core.doc_kind(doc) not in KIND_NAMES:
            raise RuntimeError("Open a Writer, Calc, Impress or Draw document first.")
        return doc

    def context(self):
        return core.get_context(self._doc())

    def summary(self) -> dict:
        try:
            c = self.context()
        except Exception as e:
            return {"kind": None, "title": "", "line": str(e)}
        parts = [KIND_NAMES.get(c.kind, "Document")]
        if c.location:
            parts.append(c.location.replace("slide", "Slide"))
        if c.has_selection:
            n = len(c.selection)
            parts.append(f"{n} characters selected" if c.kind == "text" else "selection")
        return {"kind": c.kind, "title": c.title, "line": " · ".join(parts),
                "has_selection": c.has_selection}


def _user_file(w: dict, key: str) -> str | None:
    p = os.path.expanduser(w.get(key) or "")
    return p if p and os.path.isfile(p) else None


def logo_path(w: dict, thinking: bool = False) -> tuple[str, bool]:
    """The logo to show, and whether it is the bundled animated thinking icon.
    While thinking: the user's logo_thinking, else their own logo (animated with
    CSS), else the bundled animation."""
    if thinking:
        own = _user_file(w, "logo_thinking") or _user_file(w, "logo")
        return (own, False) if own else (DEFAULT_THINKING, True)
    return _user_file(w, "logo") or DEFAULT_LOGO, False


def look() -> dict:
    """Personal look from ~/.config/claude-libreoffice/config.json -> "window"."""
    w = core.config().get("window") or {}
    return {
        "name": w.get("name", "Claude"),
        "theme": w.get("theme", "auto"),
        "colors": w.get("colors", {}),
        "colors_dark": w.get("colors_dark", {}),
        "font": w.get("font"),
        "response_font": w.get("response_font"),
        "greeting": w.get("greeting"),
        "has_logo": True,
        # the bundled thinking icon animates itself, so no extra CSS motion by default
        "thinking_animation": w.get("thinking_animation",
                                    "none" if logo_path(w, thinking=True)[1] else "pulse"),
    }


def make_handler(state: ChatState, token: str, port_box: dict):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # keep LibreOffice's stderr quiet
            pass

        # ---- guards

        def _host_ok(self) -> bool:
            return self.headers.get("Host") in (f"127.0.0.1:{port_box['port']}", f"localhost:{port_box['port']}")

        def _token_ok(self) -> bool:
            return secrets.compare_digest(self.headers.get("X-Token", ""), token)

        def _send(self, code: int, body: bytes, ctype: str = "application/json", extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200):
            self._send(code, json.dumps(obj).encode())

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}") if n else {}

        # ---- GET: page, assets, logo, state

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, b"forbidden", "text/plain")
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                if not secrets.compare_digest(parse_qs(urlparse(self.path).query).get("t", [""])[0], token):
                    return self._send(403, b"forbidden", "text/plain")
                return self._file(os.path.join(WEB_DIR, "index.html"), csp=True)
            if path.startswith("/assets/"):
                name = os.path.basename(path)
                return self._file(os.path.join(WEB_DIR, name))
            if path == "/logo":
                # ?state=thinking -> the "logo_thinking" image if set (e.g. an animated one)
                w = core.config().get("window") or {}
                thinking = parse_qs(urlparse(self.path).query).get("state", [""])[0] == "thinking"
                return self._file(logo_path(w, thinking)[0])
            if path == "/api/state":
                if not self._token_ok():
                    return self._send(403, b"forbidden", "text/plain")
                try:
                    doc = call_main(state.ctx, state.summary)
                except Exception as e:
                    doc = {"kind": None, "title": "", "line": str(e)}
                return self._json({"doc": doc, "look": look(), "busy": state.busy,
                                   "has_session": bool(state.session_id)})
            self._send(404, b"not found", "text/plain")

        def _file(self, path: str, csp: bool = False):
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                return self._send(404, b"not found", "text/plain")
            ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
            extra = {"Content-Security-Policy": "default-src 'self'; img-src 'self' data:; "
                     "style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'"} if csp else None
            self._send(200, data, ctype, extra)

        # ---- POST: send / stop / apply / new

        def do_POST(self):
            if not (self._host_ok() and self._token_ok()):
                return self._send(403, b"forbidden", "text/plain")
            path = urlparse(self.path).path
            try:
                body = self._body()
            except Exception:
                return self._json({"error": "bad request"}, 400)
            try:
                if path == "/api/send":
                    return self._stream(body)
                if path == "/api/stop":
                    for p in list(state.procs):
                        try:
                            p.kill()
                        except Exception:
                            pass
                    return self._json({"ok": True})
                if path == "/api/new":
                    state.session_id = None
                    return self._json({"ok": True})
                if path == "/api/apply":
                    text = core.md_to_plain(body.get("text", ""))
                    mode = body.get("mode", "cursor")

                    def do():
                        c = state.context()
                        if mode == "replace" and not c.has_selection:
                            raise RuntimeError("Select something in the document to replace first.")
                        return core.apply(c, text, mode)
                    return self._json({"ok": True, "message": call_main(state.ctx, do)})
            except Exception as e:
                core.log("chat api: " + traceback.format_exc())
                return self._json({"error": str(e)}, 500)
            self._send(404, b"not found", "text/plain")

        def _stream(self, body: dict):
            msg = (body.get("message") or "").strip()
            if not msg:
                return self._json({"error": "empty message"}, 400)
            if not state.lock.acquire(blocking=False):
                return self._json({"error": "Claude is still answering."}, 409)
            try:
                opts = body.get("options") or {}
                edit = bool(opts.get("edit"))
                cfg = core.config()

                def gather():
                    cfg["user_installation"] = core.user_installation(state.ctx)
                    return core.describe(state.context(), bool(opts.get("selection", True)),
                                         bool(opts.get("document")), int(cfg["max_doc_chars"]))
                try:
                    header = call_main(state.ctx, gather)
                except Exception as e:
                    header = f"[No document context: {e}]"
                prompt = header + "\n\n" + msg

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                wlock = threading.Lock()

                def emit(ev: dict):
                    with wlock:
                        try:
                            self.wfile.write(b"data: " + json.dumps(ev).encode() + b"\n\n")
                            self.wfile.flush()
                        except Exception:
                            pass

                state.busy = True
                ans = core.run_claude(prompt, SYSTEM + (EDIT_SYSTEM if edit else ""), state.session_id,
                                      allow_edit=edit, cfg=cfg, procs=state.procs, on_event=emit)
                if ans.session_id:
                    state.session_id = ans.session_id
                emit({"type": "error", "message": ans.error} if ans.error
                     else {"type": "done", "text": ans.text})
            finally:
                state.busy = False
                state.lock.release()

    return Handler


class ChatServer:
    def __init__(self, uno_ctx):
        self.state = ChatState(uno_ctx)
        self.token = secrets.token_urlsafe(24)
        port_box: dict = {}
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.state, self.token, port_box))
        self.httpd.daemon_threads = True
        self.port = port_box["port"] = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?t={self.token}"


_server: ChatServer | None = None
_window: subprocess.Popen | None = None


def open_window(uno_ctx) -> str:
    """Start the server if needed and open (or raise) the chat window."""
    global _server, _window
    if _server is None:
        _server = ChatServer(uno_ctx)
    window_py = os.path.join(HERE, "window.py")
    python = shutil.which("python3") or "/usr/bin/python3"
    icon = logo_path(core.config().get("window") or {})[0]
    os.makedirs(os.path.dirname(core.LOG_PATH), exist_ok=True)
    # window.py is single-instance: a second launch just raises the open window
    with open(core.LOG_PATH, "a") as errlog:
        _window = subprocess.Popen([python, window_py, _server.url, look()["name"], icon],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=errlog, start_new_session=True)
    return _server.url
