"""Shared pieces for the Claude LibreOffice extension: reading the document
and selection, running `claude -p`, applying answers, and threading helpers.

Everything that touches UNO runs on LibreOffice's main thread; only the
`claude` subprocess runs in a worker thread (see run_async)."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable

import uno
import unohelper
from com.sun.star.awt import XCallback
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK

HOME = os.path.expanduser("~")
CONFIG_PATH = os.path.join(HOME, ".config", "claude-libreoffice", "config.json")
LOG_PATH = os.path.join(HOME, ".cache", "claude-libreoffice", "log.txt")
DEFAULTS: dict[str, Any] = {
    "claude": None,                       # path to the claude CLI (auto-detected)
    "model": None,                        # e.g. "claude-sonnet-5-5" for faster answers
    "mcp_server": "~/libreoffice-mcp/run.sh",
    "live_port": 2002,
    "timeout": 600,
    "max_doc_chars": 80000,
}


BUILD_INFO = os.path.join(os.path.dirname(__file__), "build_info.json")  # written by build-extension.sh


def config() -> dict:
    """Defaults, then where the repo was when the extension was built, then the user's config."""
    cfg = dict(DEFAULTS)
    try:
        with open(BUILD_INFO) as f:
            cfg.update(json.load(f))
    except Exception:
        pass
    try:
        with open(CONFIG_PATH) as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    except Exception as e:
        log(f"bad config {CONFIG_PATH}: {e}")
    return cfg


def log(msg: str) -> None:
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg.rstrip() + "\n")
    except Exception:
        pass


def find_claude(cfg: dict) -> str:
    cands = [cfg.get("claude"), shutil.which("claude"),
             f"{HOME}/.local/bin/claude", f"{HOME}/.claude/local/claude",
             "/usr/local/bin/claude", "/usr/bin/claude"]
    for c in cands:
        if c and os.path.isfile(os.path.expanduser(c)) and os.access(os.path.expanduser(c), os.X_OK):
            return os.path.expanduser(c)
    raise RuntimeError("Couldn't find the `claude` command. Set its path in " + CONFIG_PATH)


# --------------------------------------------------------------------------
# Reading the document
# --------------------------------------------------------------------------


def doc_kind(doc) -> str:
    if doc is None:
        return "none"
    if doc.supportsService("com.sun.star.presentation.PresentationDocument"):
        return "presentation"
    if doc.supportsService("com.sun.star.sheet.SpreadsheetDocument"):
        return "spreadsheet"
    if doc.supportsService("com.sun.star.text.TextDocument"):
        return "text"
    if doc.supportsService("com.sun.star.drawing.DrawingDocument"):
        return "drawing"
    return "other"


def _shape_text(sh) -> str:
    try:
        if sh.getShapeType() == "com.sun.star.drawing.GroupShape":
            return "\n".join(filter(None, (_shape_text(sh.getByIndex(i)) for i in range(sh.getCount()))))
        return sh.getString() if hasattr(sh, "getString") else ""
    except Exception:
        return ""


def _tsv(rows) -> str:
    def fmt(v):
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        return str(v)
    return "\n".join("\t".join(fmt(v) for v in row) for row in rows)


@dataclass
class Context:
    """A snapshot of where the user is, taken on the main thread."""
    doc: Any
    kind: str
    title: str
    path: str | None
    selection: str = ""            # selected text (TSV for cells)
    location: str = ""             # e.g. "slide 3" or "Sheet1.B2:C4"
    targets: list = field(default_factory=list)  # UNO objects to replace/insert at
    cursor: Any = None             # collapsed text range at the cursor (Writer)

    @property
    def has_selection(self) -> bool:
        return bool(self.selection.strip())


def get_context(doc) -> Context:
    kind = doc_kind(doc)
    title = doc.getTitle() if hasattr(doc, "getTitle") else ""
    url = doc.getURL() if hasattr(doc, "getURL") else ""
    ctx = Context(doc, kind, title, uno.fileUrlToSystemPath(url) if url else None)
    ctrl = doc.getCurrentController() if hasattr(doc, "getCurrentController") else None
    sel = ctrl.getSelection() if ctrl is not None else None
    try:
        if kind == "text":
            if sel is not None and hasattr(sel, "getCount") and sel.supportsService("com.sun.star.text.TextRanges"):
                ranges = [sel.getByIndex(i) for i in range(sel.getCount())]
                texts = [r.getString() for r in ranges]
                ctx.targets = [r for r, t in zip(ranges, texts) if t]
                ctx.selection = "\n".join(t for t in texts if t)
                if ranges:
                    ctx.cursor = ranges[-1].getEnd()
            if ctx.cursor is None:
                ctx.cursor = ctrl.getViewCursor().getEnd()
        elif kind == "spreadsheet":
            if sel is not None and hasattr(sel, "getDataArray") and not sel.supportsService("com.sun.star.sheet.SheetCellRanges"):
                ctx.targets = [sel]
                ctx.location = sel.AbsoluteName.replace("$", "")
                ctx.selection = _tsv(sel.getDataArray())
        elif kind in ("presentation", "drawing"):
            page = ctrl.getCurrentPage()
            ctx.location = f"slide {page.Number}"
            if sel is not None and hasattr(sel, "getCount") and sel.getCount():
                shapes = [sel.getByIndex(i) for i in range(sel.getCount())]
                shapes = [s for s in shapes if hasattr(s, "getString")]
                ctx.targets = shapes[:1]
                ctx.selection = "\n".join(filter(None, (_shape_text(s) for s in shapes)))
    except Exception:
        log("get_context: " + traceback.format_exc())
    return ctx


def document_text(doc, limit: int) -> str:
    kind = doc_kind(doc)
    if kind == "text":
        text = doc.getText().getString()
    elif kind == "spreadsheet":
        sheet = doc.getCurrentController().getActiveSheet()
        cur = sheet.createCursor()
        cur.gotoEndOfUsedArea(False)
        a = cur.getRangeAddress()
        rng = sheet.getCellRangeByPosition(0, 0, a.EndColumn, a.EndRow)
        text = f"(active sheet: {sheet.getName()})\n" + _tsv(rng.getDataArray())
    elif kind in ("presentation", "drawing"):
        pages = doc.getDrawPages()
        parts = []
        for i in range(pages.getCount()):
            p = pages.getByIndex(i)
            body = "\n".join(filter(None, (_shape_text(p.getByIndex(j)) for j in range(p.getCount()))))
            parts.append(f"--- Slide {i + 1}\n{body}")
        text = "\n\n".join(parts)
    else:
        text = ""
    if len(text) > limit:
        text = text[:limit] + f"\n[... truncated, {len(text) - limit} more characters]"
    return text


def describe(ctx: Context, include_selection: bool, include_doc: bool, limit: int) -> str:
    """The document context block sent along with the user's request."""
    names = {"text": "Writer document", "spreadsheet": "Calc spreadsheet",
             "presentation": "Impress presentation", "drawing": "Draw drawing"}
    lines = [f"[LibreOffice {names.get(ctx.kind, 'document')}: {ctx.title}"
             + (f" ({ctx.path})" if ctx.path else " (not saved yet)")
             + (f", at {ctx.location}" if ctx.location else "") + "]"]
    if include_selection and ctx.has_selection:
        lines.append("Selected:\n<<<\n" + ctx.selection + "\n>>>")
    elif include_selection:
        lines.append("(Nothing is selected.)")
    if include_doc:
        lines.append("Full document text:\n<<<\n" + document_text(ctx.doc, limit) + "\n>>>")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Running claude
# --------------------------------------------------------------------------


@dataclass
class Answer:
    text: str = ""
    session_id: str | None = None
    error: str | None = None


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def user_installation(uno_ctx) -> str | None:
    """URL of this office's profile (the -env:UserInstallation value). Main thread."""
    try:
        subst = uno_ctx.ServiceManager.createInstanceWithContext("com.sun.star.util.PathSubstitution", uno_ctx)
        user = subst.substituteVariables("$(user)", True)  # <profile>/user
        return user.rstrip("/").rsplit("/", 1)[0]
    except Exception:
        log("user_installation: " + traceback.format_exc())
        return None


def ensure_live_port(port: int, profile_url: str | None = None) -> None:
    """Make this LibreOffice listen on 127.0.0.1:port so the MCP server can
    reach it. A second `soffice --accept=...` with the same profile forwards
    the request to the running office. Call from a worker thread."""
    if port_open(port):
        return
    soffice = shutil.which("soffice") or "/usr/lib/libreoffice/program/soffice"
    cmd = [soffice]
    if profile_url:
        cmd.append(f"-env:UserInstallation={profile_url}")
    subprocess.run(cmd + [f"--accept=socket,host=127.0.0.1,port={port};urp;StarOffice.ComponentContext"],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    for _ in range(40):
        if port_open(port):
            return
        time.sleep(0.25)
    raise RuntimeError(f"LibreOffice didn't open control port {port}.")


# LibreOffice MCP tools that only read; in "ask" mode everything else needs the user's OK
READ_ONLY_TOOLS = ("read_document", "list_slides", "read_sheet", "get_active_document",
                   "read_active_document", "get_selection", "get_presentation_info", "list_shapes")


def run_claude(prompt: str, system: str, session_id: str | None = None,
               allow_edit: bool = False, cfg: dict | None = None,
               procs: list | None = None,
               on_event: Callable[[dict], None] | None = None,
               approval: tuple[str, str] | None = None) -> Answer:
    """Run `claude -p` and return its answer. Blocking: call from a worker thread.
    With allow_edit, Claude gets only the LibreOffice MCP tools, pre-approved.
    With approval=(url, token) as well, only the read-only tools are pre-approved;
    anything else is put to the user via approver.py, which POSTs to url.
    With on_event, the answer streams: on_event({"type": "delta", "text": ...})
    for each chunk of text and {"type": "tool", "name": ...} when a tool starts."""
    cfg = cfg or config()
    try:
        exe = find_claude(cfg)
        fmt = ["--output-format", "stream-json", "--verbose", "--include-partial-messages"] if on_event \
            else ["--output-format", "json"]
        cmd = [exe, "-p", *fmt, "--permission-mode", "default",
               "--system-prompt", system, "--tools", "", "--strict-mcp-config"]
        if allow_edit:
            ensure_live_port(int(cfg["live_port"]), cfg.get("user_installation"))
            server = os.path.expanduser(cfg["mcp_server"])
            if not os.path.exists(server):
                raise RuntimeError(f"LibreOffice MCP server not found at {server} (set mcp_server in {CONFIG_PATH}).")
            mcp = {"mcpServers": {"libreoffice": {"type": "stdio", "command": server,
                                                  "env": {"LO_MCP_LIVE_PORT": str(cfg["live_port"])}}}}
            if approval:
                mcp["mcpServers"]["claudelo"] = {
                    "type": "stdio", "command": shutil.which("python3") or "/usr/bin/python3",
                    "args": [os.path.join(os.path.dirname(os.path.abspath(__file__)), "approver.py")],
                    "env": {"CLAUDELO_URL": approval[0], "CLAUDELO_TOKEN": approval[1]}}
                allowed = ",".join("mcp__libreoffice__" + t for t in READ_ONLY_TOOLS)
                cmd += ["--mcp-config", json.dumps(mcp), "--allowedTools", allowed,
                        "--disallowedTools", "mcp__claudelo__approve",
                        "--permission-prompt-tool", "mcp__claudelo__approve"]
            else:
                cmd += ["--mcp-config", json.dumps(mcp), "--allowedTools", "mcp__libreoffice"]
        if session_id:
            cmd += ["--resume", session_id]
        if cfg.get("model"):
            cmd += ["--model", cfg["model"]]
        workdir = os.path.join(HOME, ".cache", "claude-libreoffice", "work")
        os.makedirs(workdir, exist_ok=True)
        env = dict(os.environ)
        env["PATH"] = env.get("PATH", "/usr/bin:/bin") + f":{HOME}/.local/bin"
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             cwd=workdir, env=env, text=True, start_new_session=True)
        if procs is not None:
            procs.append(p)
        killer = threading.Timer(float(cfg["timeout"]), p.kill)
        killer.start()
        try:
            if on_event is None:
                out, err = p.communicate(prompt)
                lines = [out]
            else:
                p.stdin.write(prompt)
                p.stdin.close()
                lines = []
                for line in p.stdout:
                    lines.append(line)
                    _forward(line, on_event)
                err = p.stderr.read()
                p.wait()
        finally:
            killer.cancel()
            if procs is not None and p in procs:
                procs.remove(p)
        if p.returncode is not None and p.returncode < 0:
            return Answer(error="Stopped.")
        data = None
        for line in reversed(lines):
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if d.get("type") == "result" or on_event is None:
                data = d
                break
        if data is None:
            msg = (err or "".join(lines)).strip()[-800:] or f"claude exited with code {p.returncode}"
            log(f"claude failed: {msg}")
            return Answer(error=msg)
        text = (data.get("result") or "").strip()
        if data.get("is_error"):
            return Answer(error=text or "Claude returned an error.", session_id=data.get("session_id"))
        return Answer(text=text, session_id=data.get("session_id"))
    except Exception as e:
        log("run_claude: " + traceback.format_exc())
        return Answer(error=str(e))


def _forward(line: str, on_event: Callable[[dict], None]) -> None:
    """Turn one stream-json line into a simple event."""
    try:
        e = json.loads(line)
    except json.JSONDecodeError:
        return
    if e.get("type") != "stream_event":
        return
    ev = e.get("event", {})
    if ev.get("type") == "content_block_delta" and ev.get("delta", {}).get("type") == "text_delta":
        on_event({"type": "delta", "text": ev["delta"]["text"]})
    elif ev.get("type") == "content_block_start":
        block = ev.get("content_block", {})
        if block.get("type") == "tool_use":
            on_event({"type": "tool", "name": block.get("name", "").replace("mcp__libreoffice__", "")})
        elif block.get("type") == "text":
            on_event({"type": "block"})


def md_to_plain(text: str) -> str:
    """Markdown answer -> plain text for putting into a document."""
    out = []
    for line in text.split("\n"):
        if line.strip().startswith("```"):
            continue
        line = re.sub(r"^\s{0,3}#{1,6}\s+", "", line)
        line = re.sub(r"^(\s*)[-*+]\s+", r"\1• ", line)
        line = re.sub(r"(\*\*|__)(.+?)\1", r"\2", line)
        line = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", line)
        line = re.sub(r"`([^`]+)`", r"\1", line)
        line = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line)
        out.append(line)
    return "\n".join(out).strip()


# --------------------------------------------------------------------------
# Applying answers (main thread)
# --------------------------------------------------------------------------


class Undo:
    """Group everything done inside into one Undo step named `title`."""

    def __init__(self, doc, title: str):
        self.um = doc.getUndoManager() if hasattr(doc, "getUndoManager") else None
        self.title = title

    def __enter__(self):
        if self.um is not None:
            self.um.enterUndoContext(self.title)

    def __exit__(self, *exc):
        if self.um is not None:
            self.um.leaveUndoContext()


def _insert_text(text_obj, cursor, s: str) -> None:
    """Insert s at cursor, turning newlines into real paragraph breaks."""
    for i, line in enumerate(s.split("\n")):
        if i:
            text_obj.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        text_obj.insertString(cursor, line, False)


def _parse_cell(v: str):
    s = v.strip()
    try:
        if s and s.lstrip("-").replace(".", "", 1).isdigit():
            return float(s)
    except ValueError:
        pass
    return v


def _write_tsv(sheet, col: int, row: int, text: str) -> None:
    for r, line in enumerate(text.split("\n")):
        for c, v in enumerate(line.split("\t")):
            cell = sheet.getCellByPosition(col + c, row + r)
            val = _parse_cell(v)
            if isinstance(val, float):
                cell.setValue(val)
            elif v.startswith("="):
                cell.setFormula(v)
            else:
                cell.setString(v)


def apply(ctx: Context, text: str, mode: str) -> str:
    """mode: 'replace' (the selection), 'after' (after the selection), or
    'cursor' (at the cursor / selected cell / selected text box)."""
    with Undo(ctx.doc, "Claude"):
        if ctx.kind == "text":
            if mode == "replace" and ctx.targets:
                first = ctx.targets[0]
                for extra in ctx.targets[1:]:
                    extra.setString("")
                t = first.getText()
                cur = t.createTextCursorByRange(first)
                cur.setString("")
                _insert_text(t, cur, text)
                return "Replaced the selection."
            anchor = ctx.targets[-1].getEnd() if (mode == "after" and ctx.targets) else ctx.cursor
            t = anchor.getText()
            cur = t.createTextCursorByRange(anchor)
            if mode == "after":
                t.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
            _insert_text(t, cur, text)
            return "Inserted."
        if ctx.kind == "spreadsheet":
            if not ctx.targets:
                raise RuntimeError("Select a cell first.")
            rng = ctx.targets[0]
            a = rng.getRangeAddress()
            sheet = ctx.doc.getSheets().getByIndex(a.Sheet)
            if mode == "after":
                _write_tsv(sheet, a.StartColumn, a.EndRow + 1, text)
                return "Inserted below the selection."
            if mode == "replace":
                for r in range(a.StartRow, a.EndRow + 1):
                    for c in range(a.StartColumn, a.EndColumn + 1):
                        sheet.getCellByPosition(c, r).setString("")
            _write_tsv(sheet, a.StartColumn, a.StartRow, text)
            return "Written to the sheet."
        if ctx.kind in ("presentation", "drawing"):
            if not ctx.targets:
                raise RuntimeError("Select a text box on the slide first.")
            sh = ctx.targets[0]
            if mode == "replace":
                sh.setString(text)
            else:
                t = sh.getText()
                cur = t.createTextCursor()
                cur.gotoEnd(False)
                if sh.getString():
                    t.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
                _insert_text(t, cur, text)
            return "Updated the text box."
    raise RuntimeError("Can't insert into this kind of document.")


# --------------------------------------------------------------------------
# Threading
# --------------------------------------------------------------------------

_pending: set = set()  # keep callbacks alive until LibreOffice runs them


class _Callback(unohelper.Base, XCallback):
    def __init__(self, fn: Callable[[], None]):
        self.fn = fn

    def notify(self, data) -> None:
        _pending.discard(self)
        try:
            self.fn()
        except Exception:
            log("main-thread callback: " + traceback.format_exc())


def on_main_thread(uno_ctx, fn: Callable[[], None]) -> None:
    cb = _Callback(fn)
    _pending.add(cb)
    uno_ctx.ServiceManager.createInstanceWithContext(
        "com.sun.star.awt.AsyncCallback", uno_ctx).addCallback(cb, None)


def run_async(uno_ctx, work: Callable[[], Any], done: Callable[[Any], None]) -> threading.Thread:
    """Run work() in a thread, then done(result) on LibreOffice's main thread."""
    def runner():
        try:
            res = work()
        except Exception as e:
            log("worker: " + traceback.format_exc())
            res = Answer(error=str(e))
        on_main_thread(uno_ctx, lambda: done(res))
    th = threading.Thread(target=runner, daemon=True)
    th.start()
    return th
