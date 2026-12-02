"""Local web server behind the Claude chat window.

Runs inside LibreOffice (in a background thread), bound to 127.0.0.1 on a
random port. Every API call must carry a random per-session token, and the
Host header must be the loopback address, so web pages in a browser can't
drive it. UNO work is handed to LibreOffice's main thread via call_main().
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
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
unless asked. After making changes, say briefly what you changed.

For presentations you can change the whole design: backgrounds (set_background), layouts
and master pages (set_layout, get_presentation_info), shapes (list_shapes, add_shape,
edit_shape, delete_shape), text formatting (format_text, and format_all_text for
deck-wide changes like "make every title dark blue"), transitions, slide size and notes.
Omit path in these tools to work on the presentation open in the window. Look at the
result with export_slide_images when the change is visual."""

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
    if tool in DESIGN_TOOLS:
        return _describe_design(tool, a)
    return f"Use {tool}", _clip(json.dumps(a, ensure_ascii=False, indent=1))


# ---- presentation design tools

DESIGN_TOOLS = ("duplicate_slide", "set_background", "set_layout", "set_transition", "set_slide_size",
                "add_shape", "edit_shape", "delete_shape", "format_text", "format_all_text")


def _slides(v) -> str:
    """'slide 3', 'slides 1, 2 and 5', 'every slide'."""
    if v in (None, "all"):
        return "every slide"
    nums = [v] if isinstance(v, (int, str)) else list(v)
    if len(nums) == 1:
        return f"slide {nums[0]}"
    return "slides " + ", ".join(str(n) for n in nums[:-1]) + f" and {nums[-1]}"


def _where(a: dict) -> str:
    if a.get("master") is not None:
        return "every slide using master “all”" if a["master"] == "all" else f"master page “{a['master']}”"
    return f"slide {a['slide']}" if a.get("slide") is not None else "the current slide"


def _shape(a: dict) -> str:
    v = a.get("shape")
    return f"shape {v}" if isinstance(v, int) or str(v).strip().isdigit() else f"“{v}”"


def _of(a: dict) -> str:
    return f" of {_name(a['path'])}" if a.get("path") else ""


def _settings(a: dict, keys: tuple) -> str:
    out = []
    for k in keys:
        v = a.get(k)
        if v is None or v == "" or v is False and k not in ("bold", "italic", "underline", "shadow"):
            continue
        label = k.replace("_", " ")
        if k in ("x", "y", "width", "height") and isinstance(v, (int, float)):
            v = f"{v:g} cm"
        elif k in ("size", "line_width", "space_before", "space_after") and isinstance(v, (int, float)):
            v = f"{v:g} pt"
        elif k in ("rotation", "gradient_angle") and isinstance(v, (int, float)):
            v = f"{v:g}°"
        elif k in ("duration", "advance_after") and isinstance(v, (int, float)):
            v = "on click" if k == "advance_after" and not v else f"{v:g} s"
        elif isinstance(v, bool):
            v = "yes" if v else "no"
        elif isinstance(v, list):
            v = ", ".join(map(str, v))
        out.append(f"{label}: {_clip(v, 200)}")
    return "\n".join(out)


TEXT_KEYS = ("font", "size", "bold", "italic", "underline", "color", "align")


def _describe_design(tool: str, a: dict) -> tuple[str, str]:
    if tool == "duplicate_slide":
        return f"Duplicate slide {a.get('slide')}{_of(a)}", ""
    if tool == "set_background":
        target = (_slides(a.get("slides")) if a.get("master") is None else
                  "all master pages" if a["master"] == "all" else f"master page “{a['master']}”")
        if a.get("use_master"):
            what = "Use the master's background"
        elif a.get("image"):
            what = f"Picture: {a['image']} ({a.get('image_mode') or 'stretch'})"
        elif a.get("gradient_to"):
            what = (f"Gradient: {a.get('color') or 'white'} → {a['gradient_to']}"
                    f" ({a.get('gradient_style') or 'linear'}, {a.get('gradient_angle') or 0:g}°)")
        elif a.get("color"):
            what = f"Colour: {a['color']}"
        else:
            what = ""
        extra = _settings(a, ("transparency", "show_master_objects"))
        return f"Change the background of {target}{_of(a)}", "\n".join(x for x in (what, extra) if x)
    if tool == "set_layout":
        return (f"Change the layout of {_slides(a.get('slides'))}{_of(a)}",
                _settings(a, ("layout", "master")))
    if tool == "set_transition":
        return (f"Set the transition of {_slides(a.get('slides'))}{_of(a)}",
                _settings(a, ("effect", "direction", "duration", "advance_after", "hidden")))
    if tool == "set_slide_size":
        size = a.get("size") or f"{a.get('width')} × {a.get('height')} cm"
        return (f"Change the slide size{_of(a)} to {size}" + (" (portrait)" if a.get("portrait") else ""),
                "Shapes are scaled to fit" if a.get("scale_content", True) else "Shapes keep their size and place")
    if tool == "add_shape":
        kind = (a.get("kind") or "text").replace("_", " ")
        kind = "text box" if kind == "text" else kind
        return (f"Add {'an' if kind[0] in 'aeiou' else 'a'} {kind} to {_where(a)}{_of(a)}",
                "\n".join(x for x in (_clip(a.get("text"), 300),
                                      _settings(a, ("image", "x", "y", "width", "height", "fill", "line_color",
                                                    "line_width", "rotation") + TEXT_KEYS)) if x))
    if tool == "edit_shape":
        return (f"Change {_shape(a)} on {_where(a)}{_of(a)}",
                _settings(a, ("x", "y", "width", "height", "rotation", "fill", "gradient_to", "image",
                              "transparency", "line_color", "line_width", "arrow", "shadow", "z_order",
                              "name", "text")))
    if tool == "delete_shape":
        return f"Delete {_shape(a)} from {_where(a)}{_of(a)}", ""
    if tool == "format_text":
        part = (f"“{a['match']}” in " if a.get("match") else
                f"paragraph {', '.join(map(str, a['paragraphs']))} of " if a.get("paragraphs") else "")
        return (f"Format the text of {part}{_shape(a)} on {_where(a)}{_of(a)}",
                _settings(a, TEXT_KEYS + ("bullets", "bullet_char", "indent_level", "line_spacing",
                                          "space_before", "space_after", "vertical_align", "autofit")))
    if tool == "format_all_text":
        role = {"all": "all text", "text_boxes": "text boxes", "body": "body text"}.get(a.get("role"),
                                                                                         f"{a.get('role')}s")
        scope = (" (master styles only)" if a.get("masters_only") else
                 f" on {_slides(a['slides'])}" if a.get("slides") is not None else
                 f" on slides using master “{a['master']}”" if a.get("master") else " on every slide")
        return f"Restyle {role}{scope}{_of(a)}", _settings(a, TEXT_KEYS)
    return f"Use {tool}", ""


COLOR_KEYS = ("color", "gradient_to", "fill", "line_color")
IMAGE_MAX = 3 * 1024 * 1024


def describe_visual(tool: str, a: dict) -> dict:
    """Colour swatches and a picture thumbnail for a permission card. Colours are
    sent as CSS colours (the page ignores names it doesn't know)."""
    if tool not in DESIGN_TOOLS:
        return {}
    out: dict = {}
    colors = []
    for k in COLOR_KEYS:
        v = a.get(k)
        if isinstance(v, str) and v.strip() and v.strip().lower() != "none":
            css = v.strip()
            if re.fullmatch(r"[0-9a-fA-F]{6}|[0-9a-fA-F]{3}", css):
                css = "#" + css
            elif not css.startswith(("#", "rgb")):
                css = re.sub(r"[\s_-]", "", css.lower())
            colors.append({"css": css, "label": v.strip()})
    if colors:
        out["colors"] = colors
        if a.get("gradient_to") and tool == "set_background":
            out["gradient"] = True
    img = a.get("image")
    if isinstance(img, str) and img:
        p = os.path.expanduser(img)
        mime = mimetypes.guess_type(p)[0] or ""
        try:
            if mime.startswith("image/") and mime != "image/svg+xml" and os.path.getsize(p) <= IMAGE_MAX:
                with open(p, "rb") as f:
                    out["image"] = f"data:{mime};base64," + base64.b64encode(f.read()).decode()
        except OSError:
            pass
    return out


ALWAYS_LABELS = {
    "insert_text": "Always allow text changes", "find_replace": "Always allow find & replace",
    "edit_slide": "Always allow slide edits", "write_cells": "Always allow cell edits",
    "save_active": "Always allow saving",
    "add_slide": "Always allow adding slides", "duplicate_slide": "Always allow duplicating slides",
    "set_background": "Always allow background changes", "set_layout": "Always allow layout changes",
    "set_transition": "Always allow transition changes", "set_slide_size": "Always allow slide size changes",
    "add_shape": "Always allow adding shapes", "edit_shape": "Always allow shape changes",
    "delete_shape": "Always allow deleting shapes", "format_text": "Always allow text formatting",
    "format_all_text": "Always allow deck-wide text styling",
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
                  "always_label": ALWAYS_LABELS.get(short, "Always allow this"),
                  **describe_visual(short, args)})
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
