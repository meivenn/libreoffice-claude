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
use it as context. You can use Markdown (it is rendered)."""

CHAT_ONLY_SYSTEM = """

In this mode you cannot change the document. If the user wants changes, give them the text
to use, and mention once that they can let you edit by switching the mode menu (below the
message box) to "Ask before edits" or "Edit automatically"."""

EDIT_SYSTEM = """

You have `libreoffice` tools that change the document directly. When the user asks you to
write, rewrite, fix or add something in their document, make the change with the tools
instead of only replying with the text. The document is open in the user's LibreOffice
window: use the live tools (get_active_document, read_active_document, get_selection,
insert_text; insert_text with replace_selection=true replaces their selection) or, if it
has a path, the path-based tools with that path. Changes appear immediately. Don't save
unless asked. After making changes, say briefly what you changed."""

ASK_SYSTEM = """ Reading is always allowed; the user is asked to approve each change. If they
decline, don't try again or work around it: ask what they would like instead."""

MODES = ("ask", "auto", "chat")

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
        mode = (core.config().get("window") or {}).get("edit_mode", "ask")
        self.mode = mode if mode in MODES else "ask"
        self.emit: Callable[[dict], None] | None = None  # the open answer stream
        self.pending: dict[str, dict] = {}                # permission id -> {event, decision}
        self.always: set[str] = set()                     # tools allowed for this chat

    def answer_all(self, decision: str):
        for p in list(self.pending.values()):
            p["decision"] = decision
            p["event"].set()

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
        "edit_mode_default": w.get("edit_mode", "ask"),
        "thinking_animation": w.get("thinking_animation",
                                    "none" if logo_path(w, thinking=True)[1] else "pulse"),
    }


def _clip(text, n: int = 600) -> str:
    text = str(text if text is not None else "")
    return text if len(text) <= n else text[:n].rstrip() + "…"


def _name(path) -> str:
    return os.path.basename(str(path or "")) or "the document"


def describe_tool(tool: str, a: dict) -> tuple[str, str]:
    """A plain-language title and preview for a permission card."""
    if tool == "insert_text":
        where = ("Replace your selection with" if a.get("replace_selection") else
                 {"start": "Add at the start of the document", "end": "Add at the end of the document"}
                 .get(a.get("at"), "Insert at the cursor"))
        return where, _clip(a.get("text"))
    if tool == "find_replace":
        return (f"Replace text in {_name(a.get('path'))}",
                f"“{_clip(a.get('search'), 200)}”  →  “{_clip(a.get('replace'), 200)}”")
    if tool == "edit_slide":
        parts = [f"{k.title()}: {_clip(a.get(k), 300)}" for k in ("title", "body", "notes") if a.get(k) is not None]
        return f"Edit slide {a.get('slide')} of {_name(a.get('path'))}", "\n".join(parts)
    if tool == "add_slide":
        pos = f" at position {a['position']}" if a.get("position") else ""
        return (f"Add a slide{pos} to {_name(a.get('path'))}",
                "\n".join(x for x in (_clip(a.get("title"), 200), _clip(a.get("body"), 400)) if x))
    if tool == "delete_slide":
        return f"Delete slide {a.get('slide')} of {_name(a.get('path'))}", ""
    if tool == "move_slide":
        return f"Move slide {a.get('slide')} to position {a.get('to')} in {_name(a.get('path'))}", ""
    if tool == "write_cells":
        rows = a.get("rows") or []
        preview = "\n".join("\t".join("" if v is None else str(v) for v in r) for r in rows[:8])
        more = f"\n… {len(rows) - 8} more rows" if len(rows) > 8 else ""
        sheet = f" ({a['sheet']})" if a.get("sheet") else ""
        return f"Write cells from {a.get('start_cell')}{sheet} in {_name(a.get('path'))}", _clip(preview + more)
    if tool == "create_document":
        return f"Create {a.get('path')}", _clip(a.get("content"))
    if tool == "convert":
        return f"Convert {_name(a.get('path'))} to {a.get('format')}", ""
    if tool == "export_slide_images":
        return f"Save slide images of {_name(a.get('path'))}", str(a.get("out_dir") or "")
    if tool == "save_active":
        return ("Save the document" + (f" as {a['path']}" if a.get("path") else "")), ""
    if tool == "open_file":
        return f"Open {a.get('path')}", ""
    return f"Use {tool}", _clip(json.dumps(a, ensure_ascii=False, indent=1))


ALWAYS_LABELS = {
    "insert_text": "Always allow text changes", "find_replace": "Always allow find & replace",
    "edit_slide": "Always allow slide edits", "write_cells": "Always allow cell edits",
    "save_active": "Always allow saving",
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
                return self._json({"doc": doc, "look": look(), "busy": state.busy, "mode": state.mode,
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
                if path == "/api/permission":
                    return self._permission(body)
                if path == "/api/permission/answer":
                    p = state.pending.get(str(body.get("id")))
                    if not p:
                        return self._json({"error": "That request has expired."}, 404)
                    decision = body.get("decision")
                    if decision == "always":
                        state.always.add(p["tool"])
                    p["decision"] = "allow" if decision in ("allow", "always") else "deny"
                    p["event"].set()
                    return self._json({"ok": True})
                if path == "/api/mode":
                    if body.get("mode") not in MODES:
                        return self._json({"error": "unknown mode"}, 400)
                    state.mode = body["mode"]
                    return self._json({"ok": True, "mode": state.mode})
                if path == "/api/stop":
                    state.answer_all("deny")
                    for p in list(state.procs):
                        try:
                            p.kill()
                        except Exception:
                            pass
                    return self._json({"ok": True})
                if path == "/api/new":
                    state.session_id = None
                    state.always.clear()
                    return self._json({"ok": True})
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
                mode = opts.get("mode") if opts.get("mode") in MODES else state.mode
                edit = mode in ("ask", "auto")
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
                state.emit = emit
                system = SYSTEM + (EDIT_SYSTEM + (ASK_SYSTEM if mode == "ask" else "") if edit else CHAT_ONLY_SYSTEM)
                approval = (f"http://127.0.0.1:{port_box['port']}/api/permission", token) if mode == "ask" else None
                ans = core.run_claude(prompt, system, state.session_id, allow_edit=edit, cfg=cfg,
                                      procs=state.procs, on_event=emit, approval=approval)
                if ans.session_id:
                    state.session_id = ans.session_id
                emit({"type": "error", "message": ans.error} if ans.error
                     else {"type": "done", "text": ans.text})
            finally:
                state.emit = None
                state.answer_all("deny")
                state.busy = False
                state.lock.release()

        def _permission(self, body: dict):
            """From approver.py: may Claude run this tool? Asks the user in the window."""
            name = str(body.get("tool_name") or "")
            short = name.rsplit("__", 1)[-1]
            args = body.get("input") if isinstance(body.get("input"), dict) else {}
            deny = {"behavior": "deny", "message": "The user did not allow this change."}
            if state.mode == "auto" or short in state.always:
                return self._json({"behavior": "allow"})
            emit = state.emit
            if emit is None or state.mode != "ask":
                return self._json(deny)
            pid = secrets.token_hex(6)
            p = state.pending[pid] = {"event": threading.Event(), "decision": "deny", "tool": short}
            title, detail = describe_tool(short, args)
            emit({"type": "permission", "id": pid, "tool": short, "title": title, "detail": detail,
                  "always_label": ALWAYS_LABELS.get(short, "Always allow this")})
            try:
                p["event"].wait(float(core.config().get("timeout", 600)))
            finally:
                state.pending.pop(pid, None)
            emit({"type": "permission_done", "id": pid, "decision": p["decision"]})
            return self._json({"behavior": "allow"} if p["decision"] == "allow" else deny)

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
