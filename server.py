#!/usr/bin/env python3
"""LibreOffice MCP server.

Gives Claude tools to read, create, edit, convert and render LibreOffice
documents (Writer, Calc, Impress, Draw, plus .docx/.xlsx/.pptx), and to work
with the document you have open in a running LibreOffice window.

Two LibreOffice instances may be used:
  * "live"   - your normal LibreOffice, started with the `lo-live` launcher so it
               listens on 127.0.0.1:2002. Needed only for the live tools.
  * "worker" - a hidden headless LibreOffice with its own profile on port 2003,
               started on demand for files that are not open in your window.

If a file a tool is pointed at is already open in your live window, the tool
edits that open copy (you see the change at once; it is not saved for you).
"""

from __future__ import annotations

import atexit
import csv
import gc
import io
import os
import re
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Literal

import uno
from com.sun.star.beans import PropertyValue
from com.sun.star.connection import NoConnectException
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK

import functools

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

LIVE_PORT = int(os.environ.get("LO_MCP_LIVE_PORT", "2002"))
WORKER_PORT = int(os.environ.get("LO_MCP_WORKER_PORT", "2003"))
CACHE_DIR = os.path.expanduser(os.environ.get("LO_MCP_CACHE", "~/.cache/libreoffice-mcp"))
SOFFICE = shutil.which("soffice") or "/usr/bin/soffice"

mcp = MCPServer(
    "libreoffice",
    instructions=(
        "Tools for LibreOffice documents. Paths may be absolute or start with ~. "
        "Slide numbers are 1-based. Use export_slide_images to look at a deck after editing it. "
        "Presentation design (backgrounds, layouts, master pages, shapes, text formatting, "
        "transitions, slide size): get_presentation_info and list_shapes first, then the set_*, "
        "*_shape, format_text and format_all_text tools. Slide and design tools work on the "
        "presentation open in LibreOffice when path is omitted. "
        "Live tools (get_active_document, read_active_document, get_selection, insert_text, "
        "save_active, open_file) "
        "need LibreOffice started with the lo-live launcher."
    ),
)

def _hints(read_only: bool, destructive: bool, idempotent: bool) -> ToolAnnotations:
    # Every tool works on local files and the local LibreOffice only: never open-world.
    return ToolAnnotations(readOnlyHint=read_only, destructiveHint=destructive,
                           idempotentHint=idempotent, openWorldHint=False)


# Reads documents; changes no file. (May start the hidden headless LibreOffice
# worker to do so, which is not a change to anything the user owns.)
READ = _hints(read_only=True, destructive=False, idempotent=True)
# Sets content, formatting or an output file to the given value: may replace what
# was there, but repeating the same call changes nothing more.
OVERWRITE = _hints(read_only=False, destructive=True, idempotent=True)
# Removes or replaces content; repeating the call removes more.
DESTRUCTIVE = _hints(read_only=False, destructive=True, idempotent=False)
# Adds or reorders content without removing any; repeating the call adds more.
ADD = _hints(read_only=False, destructive=False, idempotent=False)
# Opens a file in the LibreOffice window; changes no file.
OPEN = _hints(read_only=False, destructive=False, idempotent=True)


def tool(hints: ToolAnnotations):
    """Register a tool with its behaviour hints (all four are required)."""
    given = hints.model_dump(by_alias=True)
    missing = [k for k in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
               if not isinstance(given.get(k), bool)]
    if missing:
        raise TypeError(f"tool hints missing: {missing}")
    return lambda fn: _register(fn, hints)


def _register(fn, hints: ToolAnnotations):
    """Register a tool, passing its error messages through to Claude (the SDK
    would otherwise replace them with a generic 'Error executing tool'), and close
    the worker documents it used once it has returned (see _close_pending)."""
    @functools.wraps(fn)
    def wrapper(*a, **k):
        try:
            try:
                return fn(*a, **k)
            except ToolError as e:
                msg = str(e)
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"
            # raised outside the except block, so the tool's frame (and the UNO
            # objects in it) isn't kept alive by the traceback
            raise ToolError(msg)
        finally:
            _close_pending()
    mcp.tool(annotations=hints)(wrapper)
    return wrapper


_lock = threading.RLock()
_worker_proc: subprocess.Popen | None = None
_pending_close: list = []


def _close_pending() -> None:
    """Close the worker documents used by the last tool. This waits until the tool
    has returned: if Python releases a shape (e.g. a custom shape) after its
    document is closed, LibreOffice aborts."""
    if not _pending_close:
        return
    gc.collect()
    with _lock:
        while _pending_close:
            doc = _pending_close.pop()
            try:
                doc.close(True)
            except Exception:
                pass

# --------------------------------------------------------------------------
# UNO plumbing
# --------------------------------------------------------------------------


def _props(**kw: Any) -> tuple:
    out = []
    for k, v in kw.items():
        p = PropertyValue()
        p.Name, p.Value = k, v
        out.append(p)
    return tuple(out)


def _connect(port: int, timeout: float = 0.0):
    """Return (desktop, ctx) for the office on `port`, or (None, None)."""
    local = uno.getComponentContext()
    resolver = local.ServiceManager.createInstanceWithContext(
        "com.sun.star.bridge.UnoUrlResolver", local
    )
    deadline = time.time() + timeout
    while True:
        try:
            ctx = resolver.resolve(
                f"uno:socket,host=127.0.0.1,port={port};urp;StarOffice.ComponentContext"
            )
            desk = ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
            return desk, ctx
        except NoConnectException:
            if time.time() >= deadline:
                return None, None
            time.sleep(0.3)


def _live(required: bool = True):
    desk, ctx = _connect(LIVE_PORT)
    if desk is None and required:
        raise RuntimeError(
            f"No live LibreOffice is listening on port {LIVE_PORT}. Run the `lo-live` launcher "
            "(it also works while LibreOffice is already open), then retry."
        )
    return desk, ctx


def _worker():
    """Connect to (starting if needed) the hidden headless LibreOffice."""
    global _worker_proc
    desk, ctx = _connect(WORKER_PORT)
    if desk is not None:
        return desk, ctx
    profile = os.path.join(CACHE_DIR, "profile")
    os.makedirs(profile, exist_ok=True)
    _worker_proc = subprocess.Popen(
        [
            SOFFICE,
            f"-env:UserInstallation={uno.systemPathToFileUrl(profile)}",
            "--headless", "--invisible", "--nologo", "--norestore", "--nodefault",
            f"--accept=socket,host=127.0.0.1,port={WORKER_PORT};urp;StarOffice.ComponentContext",
        ],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    desk, ctx = _connect(WORKER_PORT, timeout=45)
    if desk is None:
        raise RuntimeError("Could not start a headless LibreOffice worker.")
    return desk, ctx


@atexit.register
def _stop_worker() -> None:
    if _worker_proc is None:
        return
    try:
        desk, _ = _connect(WORKER_PORT)
        if desk is not None:
            desk.terminate()
    except Exception:
        pass
    try:
        _worker_proc.wait(timeout=5)
    except Exception:
        _worker_proc.kill()


def _abs(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def _url(path: str) -> str:
    return uno.systemPathToFileUrl(_abs(path))


def _find_open(desk, url: str):
    comps = desk.getComponents().createEnumeration()
    while comps.hasMoreElements():
        c = comps.nextElement()
        if hasattr(c, "getURL") and c.getURL() == url:
            return c
    return None


@dataclass
class Doc:
    doc: Any
    ctx: Any
    live: bool  # True when this is the copy open in the user's window

    @property
    def kind(self) -> str:
        return _kind(self.doc)

    def note(self) -> str:
        return " (edited in your open LibreOffice window - not saved yet)" if self.live else ""


@contextmanager
def _open(path: str, save: bool = False, view: bool = False) -> Iterator[Doc]:
    """Yield a document for `path`, preferring the copy open in the live window."""
    p = _abs(path)
    if not os.path.exists(p):
        raise FileNotFoundError(f"No such file: {p}")
    url = uno.systemPathToFileUrl(p)
    with _lock:
        live, live_ctx = _connect(LIVE_PORT)
        if live is not None:
            d = _find_open(live, url)
            if d is not None:
                yield Doc(d, live_ctx, True)
                return
        desk, ctx = _worker()
        # Hidden avoids warning dialogs that would block a headless office. Slide
        # moves need a real view to dispatch to; the worker is headless, so a
        # non-hidden load still shows nothing.
        d = _find_open(desk, url) or desk.loadComponentFromURL(
            url, "_blank", 0, () if view else _props(Hidden=True))
        lockfile = os.path.join(os.path.dirname(p), f".~lock.{os.path.basename(p)}#")
        if d is None and os.path.exists(lockfile):
            if save:
                raise RuntimeError(
                    f"{p} is open in LibreOffice (or was left locked by a crash: {lockfile}). "
                    "Close it there, or start LibreOffice with `lo-live` so changes go to "
                    "the open copy.")
            d = desk.loadComponentFromURL(url, "_blank", 0, _props(Hidden=True, ReadOnly=True))
        if d is None:
            raise RuntimeError(f"LibreOffice could not open {p}")
        try:
            yield Doc(d, ctx, False)
            if save:
                d.store()
        finally:
            if d not in _pending_close:
                _pending_close.append(d)  # closed by _close_pending()


def _kind(doc) -> str:
    if doc.supportsService("com.sun.star.presentation.PresentationDocument"):
        return "presentation"
    if doc.supportsService("com.sun.star.sheet.SpreadsheetDocument"):
        return "spreadsheet"
    if doc.supportsService("com.sun.star.text.TextDocument"):
        return "text"
    if doc.supportsService("com.sun.star.drawing.DrawingDocument"):
        return "drawing"
    return "unknown"


def _need(d: Doc, *kinds: str) -> None:
    if d.kind not in kinds:
        raise ValueError(f"This tool needs a {' or '.join(kinds)} document; this one is a {d.kind}.")


# Export / save filters by document kind and file extension.
FILTERS: dict[str, dict[str, tuple[str, str]]] = {
    # ext: (FilterName, FilterOptions)
    "text": {
        "pdf": ("writer_pdf_Export", ""), "odt": ("writer8", ""),
        "docx": ("MS Word 2007 XML", ""), "doc": ("MS Word 97", ""),
        "rtf": ("Rich Text Format", ""), "txt": ("Text (encoded)", "UTF8"),
        "html": ("HTML (StarWriter)", ""), "epub": ("EPUB", ""),
        "png": ("writer_png_Export", ""),
    },
    "presentation": {
        "pdf": ("impress_pdf_Export", ""), "odp": ("impress8", ""),
        "pptx": ("Impress MS PowerPoint 2007 XML", ""), "ppt": ("MS PowerPoint 97", ""),
        "html": ("impress_html_Export", ""), "svg": ("impress_svg_Export", ""),
        "png": ("impress_png_Export", ""),
    },
    "spreadsheet": {
        "pdf": ("calc_pdf_Export", ""), "ods": ("calc8", ""),
        "xlsx": ("Calc MS Excel 2007 XML", ""), "xls": ("MS Excel 97", ""),
        "csv": ("Text - txt - csv (StarCalc)", "44,34,76,1"),
        "html": ("HTML (StarCalc)", ""),
    },
    "drawing": {
        "pdf": ("draw_pdf_Export", ""), "odg": ("draw8", ""),
        "png": ("draw_png_Export", ""), "svg": ("draw_svg_Export", ""),
    },
}

KIND_BY_EXT = {
    "odt": "text", "docx": "text", "doc": "text", "rtf": "text",
    "odp": "presentation", "pptx": "presentation", "ppt": "presentation",
    "ods": "spreadsheet", "xlsx": "spreadsheet", "xls": "spreadsheet",
    "odg": "drawing",
}
FACTORY = {"text": "swriter", "presentation": "simpress", "spreadsheet": "scalc", "drawing": "sdraw"}


def _filter_props(kind: str, ext: str) -> tuple:
    try:
        name, opts = FILTERS[kind][ext]
    except KeyError:
        allowed = ", ".join(sorted(FILTERS.get(kind, {})))
        raise ValueError(f"Can't write a {kind} document as .{ext}. Options: {allowed}")
    return _props(FilterName=name, FilterOptions=opts, Overwrite=True)


# --------------------------------------------------------------------------
# Content helpers
# --------------------------------------------------------------------------

T_TITLE = "com.sun.star.presentation.TitleTextShape"
T_BODY = ("com.sun.star.presentation.OutlinerShape", "com.sun.star.presentation.SubtitleShape")
T_NOTES = "com.sun.star.presentation.NotesShape"


def _shape_text(sh) -> str:
    t = sh.getShapeType()
    if t == "com.sun.star.drawing.GroupShape":
        return "\n".join(filter(None, (_shape_text(sh.getByIndex(i)) for i in range(sh.getCount()))))
    if t == "com.sun.star.drawing.TableShape":
        m = sh.Model
        rows = []
        for r in range(m.Rows.getCount()):
            rows.append(" | ".join(m.getCellByPosition(c, r).getString() for c in range(m.Columns.getCount())))
        return "\n".join(rows)
    return sh.getString() if hasattr(sh, "getString") else ""


def _find_shape(page, types) -> Any:
    types = (types,) if isinstance(types, str) else types
    for i in range(page.getCount()):
        sh = page.getByIndex(i)
        if sh.getShapeType() in types:
            return sh
    return None


def _slide_info(page, number: int) -> dict:
    title, body, other = "", [], []
    for i in range(page.getCount()):
        sh = page.getByIndex(i)
        t, txt = sh.getShapeType(), _shape_text(sh)
        if t == T_TITLE:
            title = txt
        elif t in T_BODY:
            body.append(txt)
        elif txt:
            other.append(txt)
    notes_shape = _find_shape(page.getNotesPage(), T_NOTES)
    info = {"slide": number, "title": title, "body": "\n".join(body),
            "notes": notes_shape.getString() if notes_shape else ""}
    if other:
        info["other_text"] = other
    return info


def _set_body(shape, text: str) -> None:
    """Set an outline shape's text. Leading '-', '*' and indentation set bullet levels."""
    lines, levels = [], []
    for raw in text.split("\n"):
        indent = len(raw) - len(raw.lstrip(" \t"))
        line = raw.strip()
        line = re.sub(r"^[-*•]\s+", "", line)
        lines.append(line)
        levels.append(min(indent // 2, 8))
    shape.setString("\n".join(lines))
    if shape.getShapeType() != "com.sun.star.presentation.OutlinerShape":
        return  # a level would switch on a bullet in subtitles
    paras = shape.getText().createEnumeration()
    i = 0
    while paras.hasMoreElements() and i < len(levels):
        p = paras.nextElement()
        try:
            p.NumberingLevel = levels[i]
        except Exception:
            pass
        i += 1


def _set_slide(page, title: str | None, body: str | None, notes: str | None) -> None:
    if title is not None:
        sh = _find_shape(page, T_TITLE)
        if sh is None:
            raise ValueError("This slide has no title placeholder.")
        sh.setString(title)
    if body is not None:
        sh = _find_shape(page, T_BODY)
        if sh is None:
            raise ValueError("This slide has no body/subtitle placeholder.")
        _set_body(sh, body)
    if notes is not None:
        sh = _find_shape(page.getNotesPage(), T_NOTES)
        if sh is None:
            raise ValueError("This slide has no speaker-notes box.")
        sh.setString(notes)


def _page(doc, number: int):
    pages = doc.getDrawPages()
    if not 1 <= number <= pages.getCount():
        raise ValueError(f"Slide {number} doesn't exist; the deck has {pages.getCount()} slides.")
    return pages.getByIndex(number - 1)


# Impress AutoLayout numbers (include/xmloff/autolayout.hxx)
LAYOUTS = {
    "title": 0, "title_content": 1, "two_content": 3, "title_only": 19, "blank": 20,
    "centered_text": 32, "content_over_content": 14, "content_and_two_content": 12,
    "two_content_and_content": 15, "two_content_over_content": 16, "four_content": 18,
    "six_content": 34, "vertical_title_text": 28, "title_vertical_text": 29,
}
LAYOUT_NAMES = {v: k for k, v in LAYOUTS.items()}
LayoutName = Literal[
    "title", "title_content", "two_content", "title_only", "blank", "centered_text",
    "content_over_content", "content_and_two_content", "two_content_and_content",
    "two_content_over_content", "four_content", "six_content", "vertical_title_text",
    "title_vertical_text"]


def _writer_text(doc) -> str:
    out = []
    en = doc.getText().createEnumeration()
    while en.hasMoreElements():
        el = en.nextElement()
        if el.supportsService("com.sun.star.text.TextTable"):
            for row in el.getDataArray():
                out.append("| " + " | ".join(str(c) for c in row) + " |")
            continue
        s = el.getString()
        lvl = getattr(el, "OutlineLevel", 0) or 0
        if lvl and s:
            s = "#" * lvl + " " + s
        elif getattr(el, "NumberingIsNumber", False) and s:
            label = getattr(el, "ListLabelString", "") or ""
            s = (label if re.match(r"^\w+[.)]$", label) else "-") + " " + s
        out.append(s)
    return "\n".join(out)


def _insert_paragraphs(text_obj, cursor, s: str) -> None:
    """Insert s at cursor; each newline becomes a real paragraph break."""
    for i, line in enumerate(s.split("\n")):
        if i:
            text_obj.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        text_obj.insertString(cursor, line, False)


def _sheet(doc, name: str | None, create: bool = False):
    sheets = doc.getSheets()
    if name is None:
        return sheets.getByIndex(0)
    if not sheets.hasByName(name):
        if not create:
            raise ValueError(f"No sheet named {name!r}. Sheets: {list(sheets.getElementNames())}")
        sheets.insertNewByName(name, sheets.getCount())
    return sheets.getByName(name)


def _used_range(sheet):
    cur = sheet.createCursor()
    cur.gotoEndOfUsedArea(False)
    a = cur.getRangeAddress()
    return sheet.getCellRangeByPosition(0, 0, a.EndColumn, a.EndRow)


def _set_cell(cell, value) -> None:
    if value is None:
        cell.setString("")
    elif isinstance(value, bool):
        cell.setValue(1 if value else 0)
    elif isinstance(value, (int, float)):
        cell.setValue(value)
    elif isinstance(value, str) and value.startswith("="):
        cell.setFormula(value)
    else:
        cell.setString(str(value))


def _cell_value(cell_value):
    if isinstance(cell_value, float) and cell_value.is_integer():
        return int(cell_value)
    return cell_value


MAX_ROWS = 500


def _sheet_dump(sheet, rng=None, formulas: bool = False) -> dict:
    r = rng or _used_range(sheet)
    data = r.getFormulaArray() if formulas else r.getDataArray()
    rows = [[_cell_value(v) for v in row] for row in data]
    res = {"sheet": sheet.getName(), "range": r.AbsoluteName.split(".")[-1].replace("$", ""), "rows": rows[:MAX_ROWS]}
    if len(rows) > MAX_ROWS:
        res["truncated"] = f"showing {MAX_ROWS} of {len(rows)} rows; pass a range to see more"
    return res


def _write_rows(sheet, start: str, rows: list[list]) -> str:
    a = sheet.getCellRangeByName(start).getRangeAddress()
    for r, row in enumerate(rows):
        for c, v in enumerate(row):
            _set_cell(sheet.getCellByPosition(a.StartColumn + c, a.StartRow + r), v)
    if not rows:
        return "nothing written"
    end = sheet.getCellByPosition(
        a.StartColumn + max(len(r) for r in rows) - 1, a.StartRow + len(rows) - 1
    ).AbsoluteName.split(".")[-1].replace("$", "")
    return f"{start.upper()}:{end}"


def _fill_writer(doc, content: str) -> None:
    text = doc.getText()
    cur = text.createTextCursor()
    for i, line in enumerate(content.split("\n")):
        if i:
            text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
        style, numbering = "Text body", ""
        if m := re.match(r"^(#{1,6})\s+(.*)$", line):
            style, line = f"Heading {len(m[1])}", m[2]
        elif m := re.match(r"^\s*[-*]\s+(.*)$", line):
            style, numbering, line = "List Contents", "List 1", m[1]
        elif m := re.match(r"^\s*\d+[.)]\s+(.*)$", line):
            style, numbering, line = "List Contents", "Numbering 123", m[1]
        cur.ParaStyleName = style
        cur.NumberingStyleName = numbering
        for seg in re.split(r"(\*\*[^*]+\*\*)", line):
            if not seg:
                continue
            bold = seg.startswith("**") and seg.endswith("**") and len(seg) > 4
            cur.CharWeight = 150.0 if bold else 100.0
            text.insertString(cur, seg[2:-2] if bold else seg, False)
        cur.CharWeight = 100.0


def _parse_slides(content: str) -> list[dict]:
    slides, cur = [], None
    for raw in content.split("\n"):
        if m := re.match(r"^#\s+(.*)$", raw):
            cur = {"title": m[1].strip(), "body": [], "notes": []}
            slides.append(cur)
            continue
        if cur is None:
            if not raw.strip():
                continue
            cur = {"title": "", "body": [], "notes": []}
            slides.append(cur)
        if m := re.match(r"^\s*(?:notes?|speaker notes?):\s*(.*)$", raw, re.I):
            cur["notes"].append(m[1])
            cur["in_notes"] = True
        elif cur.get("in_notes"):
            cur["notes"].append(raw)
        elif raw.strip() or cur["body"]:
            cur["body"].append(raw.rstrip())
    for s in slides:
        while s["body"] and not s["body"][-1].strip():
            s["body"].pop()
        s["body"] = "\n".join(s["body"])
        s["notes"] = "\n".join(s["notes"]).strip()
        s.pop("in_notes", None)
    return slides


# --------------------------------------------------------------------------
# Core tools
# --------------------------------------------------------------------------


@tool(READ)
def read_document(path: str) -> str:
    """Read all text of a document: Writer/Word (headings as #, tables as |),
    Impress/PowerPoint (slide by slide with notes), Calc/Excel (each sheet as rows).
    Read-only: never changes the file (if it isn't open in LibreOffice, a hidden
    headless LibreOffice is started to read it)."""
    with _open(path) as d:
        return _read_text(d)


def _read_text(d: Doc) -> str:
    if d.kind == "text":
        return _writer_text(d.doc)
    if d.kind == "presentation":
        pages = d.doc.getDrawPages()
        parts = []
        for i in range(pages.getCount()):
            s = _slide_info(pages.getByIndex(i), i + 1)
            block = f"--- Slide {s['slide']}: {s['title']}\n{s['body']}"
            if s.get("other_text"):
                block += "\n" + "\n".join(s["other_text"])
            if s["notes"]:
                block += f"\n[Notes] {s['notes']}"
            parts.append(block.rstrip())
        return "\n\n".join(parts)
    if d.kind == "spreadsheet":
        sheets = d.doc.getSheets()
        parts = []
        for i in range(sheets.getCount()):
            dump = _sheet_dump(sheets.getByIndex(i))
            rows = "\n".join("\t".join(str(v) for v in row) for row in dump["rows"])
            parts.append(f"=== Sheet: {dump['sheet']} ({dump['range']})\n{rows}"
                         + (f"\n[{dump['truncated']}]" if "truncated" in dump else ""))
        return "\n\n".join(parts)
    pages = d.doc.getDrawPages()
    return "\n\n".join(
        "\n".join(filter(None, (_shape_text(p.getByIndex(j)) for j in range(p.getCount()))))
        for p in (pages.getByIndex(i) for i in range(pages.getCount()))
    )


@tool(OVERWRITE)
def convert(path: str, format: str, out_dir: str | None = None) -> str:
    """Export a document to another format (pdf, docx, odt, pptx, odp, xlsx, ods, csv,
    html, txt, png, svg, ...). Writes next to the source unless out_dir is given.
    Works even while LibreOffice is open. Returns the output path."""
    ext = format.lower().lstrip(".")
    src = _abs(path)
    out = os.path.join(_abs(out_dir) if out_dir else os.path.dirname(src),
                       os.path.splitext(os.path.basename(src))[0] + "." + ext)
    if out == src:
        raise ValueError("Output would overwrite the source file; pick another format or out_dir.")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with _open(path) as d:
        d.doc.storeToURL(uno.systemPathToFileUrl(out), _filter_props(d.kind, ext))
    return out


@tool(OVERWRITE)
def create_document(path: str, content: str = "", overwrite: bool = False) -> str:
    """Create a new document; the type comes from the extension (.odt/.docx,
    .odp/.pptx, .ods/.xlsx/.csv-like content).

    content format:
    - Text docs: Markdown-lite. '# ' to '###### ' headings, '- ' bullets, '1. ' numbered,
      **bold**. Each line is a paragraph.
    - Presentations: each '# Title' starts a slide; following lines are the body
      ('- ' bullets, indent 2 spaces per sub-level); a 'Notes:' line starts speaker notes.
      If the first slide has no bullets it uses the title-slide layout (body = subtitle).
    - Spreadsheets: CSV text. Cells starting with '=' are formulas; numbers stay numbers.
    """
    p = _abs(path)
    ext = os.path.splitext(p)[1].lower().lstrip(".")
    kind = KIND_BY_EXT.get(ext)
    if kind is None:
        raise ValueError(f"Unsupported extension .{ext}. Use one of: {', '.join(KIND_BY_EXT)}")
    if os.path.exists(p) and not overwrite:
        raise FileExistsError(f"{p} already exists; pass overwrite=true to replace it.")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with _lock:
        desk, _ = _worker()
        doc = desk.loadComponentFromURL(f"private:factory/{FACTORY[kind]}", "_blank", 0, _props(Hidden=True))
        try:
            summary = ""
            if kind == "text" and content:
                _fill_writer(doc, content)
            elif kind == "presentation":
                slides = _parse_slides(content) if content else []
                pages = doc.getDrawPages()
                for i, s in enumerate(slides):
                    page = pages.getByIndex(0) if i == 0 else pages.insertNewByIndex(pages.getCount() - 1)
                    is_title = i == 0 and not re.search(r"^\s*[-*•]\s", s["body"], re.M)
                    page.Layout = LAYOUTS["title" if is_title else "title_content"]
                    _set_slide(page, s["title"], s["body"], s["notes"] or None)
                summary = f" with {max(len(slides), 1)} slide(s)"
            elif kind == "spreadsheet" and content:
                rows = []
                for row in csv.reader(io.StringIO(content)):
                    conv = []
                    for v in row:
                        try:
                            conv.append(float(v) if re.fullmatch(r"-?\d+(\.\d+)?", v.strip()) else v)
                        except ValueError:
                            conv.append(v)
                    rows.append(conv)
                _write_rows(doc.getSheets().getByIndex(0), "A1", rows)
            doc.storeAsURL(uno.systemPathToFileUrl(p), _filter_props(kind, ext))
        finally:
            doc.close(True)
    return f"Created {p}{summary}"


@tool(DESTRUCTIVE)
def find_replace(path: str, search: str, replace: str, regex: bool = False,
                 case_sensitive: bool = False) -> str:
    """Replace text everywhere in a document (all sheets / all slides and their notes).
    Saves the file unless it's open in your LibreOffice window."""
    with _open(path, save=True) as d:
        def run(obj) -> int:
            rd = obj.createReplaceDescriptor()
            rd.SearchString, rd.ReplaceString = search, replace
            rd.SearchCaseSensitive = case_sensitive
            if regex:
                try:
                    rd.SearchRegularExpression = True
                except AttributeError:
                    raise ValueError("Regex search isn't supported in slides/drawings; use plain text.")
            return obj.replaceAll(rd)

        if d.kind == "text":
            n = run(d.doc)
        elif d.kind == "spreadsheet":
            sheets = d.doc.getSheets()
            n = sum(run(sheets.getByIndex(i)) for i in range(sheets.getCount()))
        else:
            pages = d.doc.getDrawPages()
            n = 0
            for i in range(pages.getCount()):
                pg = pages.getByIndex(i)
                n += run(pg)
                if d.kind == "presentation":
                    n += run(pg.getNotesPage())
        return f"Replaced {n} occurrence(s){d.note()}"


# --------------------------------------------------------------------------
# Slide tools
# --------------------------------------------------------------------------


@tool(READ)
def list_slides(path: str | None = None) -> list[dict]:
    """List every slide with its number, title, body text and speaker notes.
    Omit path to use the presentation open in LibreOffice.
    Read-only: never changes the file (if it isn't open in LibreOffice, a hidden
    headless LibreOffice is started to read it)."""
    with _deck(path) as d:
        pages = d.doc.getDrawPages()
        return [_slide_info(pages.getByIndex(i), i + 1) for i in range(pages.getCount())]


@tool(OVERWRITE)
def edit_slide(path: str | None = None, *, slide: int, title: str | None = None,
               body: str | None = None, notes: str | None = None) -> str:
    """Change a slide's title, body and/or speaker notes (omit what should stay).
    Body lines become bullets; '- ' prefixes are stripped and 2-space indents make sub-bullets."""
    with _deck(path, save=True, undo="Edit slide") as d:
        _set_slide(_page(d.doc, slide), title, body, notes)
        return f"Updated slide {slide}{d.note()}"


@tool(ADD)
def add_slide(path: str | None = None, *, title: str = "", body: str = "", notes: str = "",
              position: int | None = None, layout: LayoutName = "title_content") -> str:
    """Insert a new slide. position is the slide number it should become (default: at the end).
    See set_layout for the layouts."""
    with _deck(path, save=True, view=position is not None, undo="Add slide") as d:
        pages = d.doc.getDrawPages()
        count = pages.getCount()
        pos = count + 1 if position is None else max(1, min(position, count + 1))
        page = pages.insertNewByIndex(count - 1)  # appended at the end
        page.Layout = LAYOUTS[layout]
        has_title = _find_shape(page, T_TITLE) is not None
        has_body = _find_shape(page, T_BODY) is not None
        _set_slide(page, title if has_title and title else None,
                   body if has_body and body else None, notes or None)
        if pos != count + 1:
            _move(d, count + 1, pos)
        return f"Added slide {pos}{d.note()}"


@tool(DESTRUCTIVE)
def delete_slide(path: str | None = None, *, slide: int) -> str:
    """Delete one slide."""
    with _deck(path, save=True, undo="Delete slide") as d:
        pages = d.doc.getDrawPages()
        if pages.getCount() == 1:
            raise ValueError("Can't delete the only slide.")
        pages.remove(_page(d.doc, slide))
        return f"Deleted slide {slide}; {pages.getCount()} left{d.note()}"


def _move(d: Doc, frm: int, to: int) -> None:
    """Move slide `frm` to position `to` using Impress's own Move Slide commands."""
    pages = d.doc.getDrawPages()
    n = pages.getCount()
    if not (1 <= frm <= n and 1 <= to <= n):
        raise ValueError(f"Slide numbers must be between 1 and {n}.")
    if frm == to:
        return
    ctrl = d.doc.getCurrentController()
    frame = ctrl.getFrame()
    helper = d.ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.DispatchHelper", d.ctx)
    page = pages.getByIndex(frm - 1)
    ctrl.setCurrentPage(page)
    cmd = ".uno:MovePageDown" if to > frm else ".uno:MovePageUp"
    for _ in range(abs(to - frm)):
        ctrl.setCurrentPage(page)
        helper.executeDispatch(frame, cmd, "", 0, ())
    if pages.getByIndex(to - 1) != page:
        raise RuntimeError("LibreOffice did not move the slide.")


@tool(ADD)
def move_slide(path: str | None = None, *, slide: int, to: int) -> str:
    """Move a slide so it becomes slide number `to`."""
    with _deck(path, save=True, view=True, undo="Move slide") as d:
        _move(d, slide, to)
        return f"Moved slide {slide} to position {to}{d.note()}"


@tool(ADD)
def duplicate_slide(path: str | None = None, *, slide: int) -> str:
    """Copy a slide (content, background, notes, transition); the copy follows the original."""
    with _deck(path, save=True, undo="Duplicate slide") as d:
        d.doc.duplicate(_page(d.doc, slide))
        return f"Duplicated slide {slide} as slide {slide + 1}{d.note()}"


@tool(OVERWRITE)
def export_slide_images(path: str | None = None, slides: list[int] | None = None, width: int = 1280,
                        out_dir: str | None = None, return_images: bool = False) -> list:
    """Render slides (or Draw pages) to PNG so you can see the design.
    slides: which slide numbers (default all). Returns the PNG paths; with
    return_images=true the images themselves are returned too."""
    with _deck(path, kinds=("presentation", "drawing")) as d:
        pages = d.doc.getDrawPages()
        nums = slides or list(range(1, pages.getCount() + 1))
        src = path or (uno.fileUrlToSystemPath(d.doc.getURL()) if d.doc.getURL() else "untitled")
        base = os.path.splitext(os.path.basename(_abs(src)))[0]
        out = _abs(out_dir) if out_dir else os.path.join(CACHE_DIR, "renders", base)
        os.makedirs(out, exist_ok=True)
        gf = d.ctx.ServiceManager.createInstanceWithContext(
            "com.sun.star.drawing.GraphicExportFilter", d.ctx)
        results: list = []
        for n in nums:
            page = _page(d.doc, n)
            height = max(1, round(width * page.Height / page.Width))
            fpath = os.path.join(out, f"slide-{n:02d}.png")
            gf.setSourceDocument(page)
            fdata = uno.Any("[]com.sun.star.beans.PropertyValue",
                            _props(PixelWidth=width, PixelHeight=height))
            args = (
                PropertyValue("URL", 0, uno.systemPathToFileUrl(fpath), 0),
                PropertyValue("MediaType", 0, "image/png", 0),
                PropertyValue("FilterData", 0, fdata, 0),
            )
            uno.invoke(gf, "filter", (args,))
            results.append(fpath)
        if return_images:
            return results + [Image(path=p) for p in results]
        return results


# --------------------------------------------------------------------------
# Presentation design: backgrounds, layouts, masters, shapes, text, transitions
# --------------------------------------------------------------------------
#
# Lengths are cm (a number) or a string with a unit: "25%" (of the slide's width
# for x/width, height for y/height), "30mm", "2in", "72pt". Colours are "#1f3a93",
# "1f3a93", "rgb(31, 58, 147)" or a name ("dark blue"). Omit path to work on the
# presentation that is active in the live LibreOffice window.

Length = float | str
Slides = list[int] | int | Literal["all"]


@contextmanager
def _active_doc() -> Iterator[Doc]:
    with _lock:
        doc, ctx = _active()
        yield Doc(doc, ctx, True)


@contextmanager
def _deck(path: str | None, save: bool = False, view: bool = False,
          kinds: tuple = ("presentation",), undo: str | None = None) -> Iterator[Doc]:
    """Like _open, but path=None means the document active in the live window.
    Changes to a document open in the window become one Undo step named `undo`."""
    with (_open(path, save=save, view=view) if path else _active_doc()) as d:
        _need(d, *kinds)
        um = d.doc.getUndoManager() if d.live and undo else None
        if um is not None:
            um.enterUndoContext(f"Claude: {undo}")
        try:
            yield d
        finally:
            if um is not None:
                um.leaveUndoContext()


_UNITS = {"cm": 1000, "mm": 100, "in": 2540, "inch": 2540, "pt": 2540 / 72, "px": 2540 / 96}


def _hmm(v: Length, total: int | None = None) -> int:
    """A user length (cm number, or '25%', '30mm', '2in', '72pt') -> 1/100 mm."""
    if isinstance(v, (int, float)):
        return round(v * 1000)
    m = re.fullmatch(r"\s*(-?\d+(?:[.,]\d+)?)\s*(%|cm|mm|in|inch|pt|px)?\s*", str(v).lower())
    if not m:
        raise ValueError(f"Can't read the length {v!r}: give cm (e.g. 3.5) or a string like "
                         "'25%', '30mm', '2in', '72pt'.")
    n, unit = float(m[1].replace(",", ".")), m[2] or "cm"
    if unit == "%":
        if total is None:
            raise ValueError(f"{v!r}: a percentage isn't allowed here.")
        return round(total * n / 100)
    return round(n * _UNITS[unit])


def _cm(hmm: float) -> float:
    return round(hmm / 1000, 2)


def _pt(hmm: float) -> float:
    return round(hmm * 72 / 2540, 1)


COLORS = {
    "black": 0x000000, "white": 0xFFFFFF, "red": 0xFF0000, "darkred": 0x8B0000,
    "green": 0x008000, "darkgreen": 0x006400, "lightgreen": 0x90EE90, "lime": 0x00FF00,
    "blue": 0x0000FF, "darkblue": 0x00008B, "navy": 0x000080, "navyblue": 0x000080,
    "lightblue": 0xADD8E6, "skyblue": 0x87CEEB, "steelblue": 0x4682B4, "royalblue": 0x4169E1,
    "midnightblue": 0x191970, "teal": 0x008080, "cyan": 0x00FFFF, "turquoise": 0x40E0D0,
    "yellow": 0xFFFF00, "gold": 0xFFD700, "orange": 0xFFA500, "darkorange": 0xFF8C00,
    "purple": 0x800080, "violet": 0xEE82EE, "magenta": 0xFF00FF, "indigo": 0x4B0082,
    "pink": 0xFFC0CB, "hotpink": 0xFF69B4, "crimson": 0xDC143C, "coral": 0xFF7F50,
    "salmon": 0xFA8072, "brown": 0xA52A2A, "maroon": 0x800000, "olive": 0x808000,
    "beige": 0xF5F5DC, "ivory": 0xFFFFF0, "cream": 0xFFFDD0, "lavender": 0xE6E6FA,
    "mint": 0x98FF98, "silver": 0xC0C0C0, "gray": 0x808080, "grey": 0x808080,
    "lightgray": 0xD3D3D3, "lightgrey": 0xD3D3D3, "darkgray": 0x404040, "darkgrey": 0x404040,
    "charcoal": 0x36454F, "slategray": 0x708090, "slategrey": 0x708090,
}


def _color(v: str) -> int:
    s = str(v).strip().lower()
    key = re.sub(r"[\s_-]", "", s)
    if key in COLORS:
        return COLORS[key]
    if m := re.fullmatch(r"#?([0-9a-f]{6}|[0-9a-f]{3})", s):
        h = m[1] if len(m[1]) == 6 else "".join(c * 2 for c in m[1])
        return int(h, 16)
    if m := re.fullmatch(r"rgb\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)", s):
        r, g, b = (min(255, int(x)) for x in m.groups())
        return (r << 16) | (g << 8) | b
    raise ValueError(f"Unknown colour {v!r}: use '#1f3a93', 'rgb(31, 58, 147)' or a name like 'dark blue'.")


def _hex(c) -> str:
    return "automatic" if c is None or c < 0 else f"#{c & 0xFFFFFF:06x}"


def _enum(typ: str, value: str):
    return uno.Enum(f"com.sun.star.{typ}", value)


def _has(obj, prop: str) -> bool:
    return obj is not None and obj.getPropertySetInfo().hasPropertyByName(prop)


def _plain_color(obj, prop: str) -> None:
    """Drop the theme-colour link LibreOffice keeps next to FillColor/LineColor/CharColor;
    otherwise .pptx export writes the theme colour instead of the colour we set."""
    complex_prop = prop.replace("Color", "ComplexColor")
    if _has(obj, complex_prop):
        uno.invoke(obj, "setPropertyValue",
                   (complex_prop, uno.Any("com.sun.star.util.XComplexColor", None)))


def _graphic(ctx, path: str):
    p = _abs(path)
    if not os.path.isfile(p):
        raise FileNotFoundError(f"No such image: {p}")
    gp = ctx.ServiceManager.createInstanceWithContext("com.sun.star.graphic.GraphicProvider", ctx)
    g = gp.queryGraphic(_props(URL=uno.systemPathToFileUrl(p)))
    if g is None:
        raise ValueError(f"LibreOffice can't read the image {p}")
    return g


GRADIENT_STYLES = {"linear": "LINEAR", "axial": "AXIAL", "radial": "RADIAL",
                   "ellipsoid": "ELLIPTICAL", "square": "SQUARE", "rectangular": "RECT"}
GradientStyle = Literal["linear", "axial", "radial", "ellipsoid", "square", "rectangular"]
IMAGE_MODES = {"stretch": "STRETCH", "tile": "REPEAT", "center": "NO_REPEAT"}


def _apply_fill(obj, d: Doc, color: str | None = None, gradient_to: str | None = None,
                gradient_angle: float = 0, gradient_style: str = "linear",
                image: str | None = None, image_mode: str = "stretch",
                transparency: int | None = None, none: bool = False) -> str:
    """Set a fill on a shape or a Background object; returns a short description."""
    if none:
        obj.FillStyle = _enum("drawing.FillStyle", "NONE")
        desc = "no fill"
    elif image:
        obj.FillStyle = _enum("drawing.FillStyle", "BITMAP")
        obj.FillBitmap = _graphic(d.ctx, image)
        obj.FillBitmapMode = _enum("drawing.BitmapMode", IMAGE_MODES[image_mode])
        desc = f"the image {os.path.basename(image)} ({image_mode})"
    elif gradient_to is not None:
        g = uno.createUnoStruct("com.sun.star.awt.Gradient")
        g.Style = _enum("awt.GradientStyle", GRADIENT_STYLES[gradient_style])
        g.StartColor, g.EndColor = _color(color or "white"), _color(gradient_to)
        g.Angle = round(gradient_angle * 10) % 3600
        g.XOffset = g.YOffset = 50
        g.StartIntensity = g.EndIntensity = 100
        obj.FillStyle = _enum("drawing.FillStyle", "GRADIENT")
        obj.FillGradient = g
        # a named gradient from the document's table; slide backgrounds lose unnamed
        # gradients when saved as .odp
        name = f"Gradient {g.StartColor:06x} {g.EndColor:06x} {g.Angle} {gradient_style}"
        table = d.doc.createInstance("com.sun.star.drawing.GradientTable")
        if not table.hasByName(name):
            table.insertByName(name, g)
        obj.FillGradientName = name
        desc = f"a {gradient_style} gradient {_hex(g.StartColor)} → {_hex(g.EndColor)}"
    elif color is not None:
        obj.FillStyle = _enum("drawing.FillStyle", "SOLID")
        obj.FillColor = _color(color)
        _plain_color(obj, "FillColor")
        desc = f"{color} ({_hex(obj.FillColor)})" if not str(color).startswith("#") else _hex(obj.FillColor)
    else:
        desc = ""
    if transparency is not None:
        obj.FillTransparence = max(0, min(100, int(transparency)))
        desc = (desc + ", " if desc else "") + f"{obj.FillTransparence}% transparent"
    return desc


def _fill_info(obj) -> dict | str:
    if obj is None or not _has(obj, "FillStyle"):
        return "none"
    fs = obj.FillStyle.value
    if fs == "SOLID":
        info: dict = {"color": _hex(obj.FillColor)}
    elif fs == "GRADIENT":
        g = obj.FillGradient
        info = {"gradient": [_hex(g.StartColor), _hex(g.EndColor)], "angle": g.Angle / 10,
                "style": next((k for k, v in GRADIENT_STYLES.items() if v == g.Style.value), g.Style.value)}
    elif fs == "BITMAP":
        mode = obj.FillBitmapMode.value if _has(obj, "FillBitmapMode") else "STRETCH"
        info = {"image": next((k for k, v in IMAGE_MODES.items() if v == mode), mode)}
    elif fs == "HATCH":
        info = {"hatch": _hex(obj.FillHatch.Color)}
    else:
        return "none"
    if _has(obj, "FillTransparence") and obj.FillTransparence:
        info["transparency"] = obj.FillTransparence
    elif _has(obj, "FillTransparenceGradientName") and obj.FillTransparenceGradientName:
        tg = obj.FillTransparenceGradient  # grey levels: black = opaque, white = clear
        a, b = (round(((c >> 16) & 255) / 2.55) for c in (tg.StartColor, tg.EndColor))
        info["transparency"] = a if a == b else f"{a}% → {b}%"
    return info


def _master(doc, ref):
    ms = doc.getMasterPages()
    masters = [ms.getByIndex(i) for i in range(ms.getCount())]
    if isinstance(ref, int) or str(ref).strip().isdigit():
        n = int(ref)
        if 1 <= n <= len(masters):
            return masters[n - 1]
    else:
        for m in masters:
            if m.Name == ref:
                return m
        for m in masters:
            if m.Name.casefold() == str(ref).strip().casefold():
                return m
    raise ValueError(f"No master page {ref!r}. Master pages: {[m.Name for m in masters]}")


def _target(d: Doc, slide: int | None, master: str | int | None):
    """The page a shape tool works on, and how to name it."""
    if master is not None:
        if slide is not None:
            raise ValueError("Give either slide or master, not both.")
        m = _master(d.doc, master)
        return m, f"master page '{m.Name}'"
    if slide is None:
        if d.live and hasattr(d.doc.getCurrentController(), "getCurrentPage"):
            page = d.doc.getCurrentController().getCurrentPage()
            if page.supportsService("com.sun.star.drawing.MasterPage"):
                return page, f"master page '{page.Name}'"
            return page, f"slide {page.Number}"
        raise ValueError("Say which slide (1-based) or which master page.")
    return _page(d.doc, slide), f"slide {slide}"


def _slide_list(doc, slides: Slides | None) -> list[int]:
    n = doc.getDrawPages().getCount()
    if slides is None or slides == "all":
        return list(range(1, n + 1))
    nums = [slides] if isinstance(slides, int) else list(slides)
    for x in nums:
        if not 1 <= x <= n:
            raise ValueError(f"Slide {x} doesn't exist; the deck has {n} slides.")
    return list(dict.fromkeys(nums))


def _span(nums: list[int], total: int) -> str:
    if len(nums) == total and total > 1:
        return "all slides"
    if len(nums) == 1:
        return f"slide {nums[0]}"
    runs, start = [], nums[0]
    for a, b in zip(nums, nums[1:] + [None]):
        if b != a + 1:
            runs.append(str(start) if start == a else f"{start}-{a}")
            start = b
    return "slides " + ", ".join(runs)


# ---- shapes

PRESET_SHAPES = {"rectangle": "rectangle", "rounded_rectangle": "round-rectangle",
                 "ellipse": "ellipse", "triangle": "isosceles-triangle", "diamond": "diamond",
                 "pentagon": "pentagon", "hexagon": "hexagon", "arrow": "right-arrow",
                 "star": "star5"}
ShapeKind = Literal["text", "rectangle", "rounded_rectangle", "ellipse", "triangle", "diamond",
                    "pentagon", "hexagon", "arrow", "star", "line", "image"]
SHAPE_TYPES = {
    "presentation.TitleTextShape": "title", "presentation.OutlinerShape": "body",
    "presentation.SubtitleShape": "subtitle", "presentation.NotesShape": "notes",
    "presentation.GraphicObjectShape": "image placeholder", "presentation.SlideNumberShape": "slide number",
    "presentation.FooterShape": "footer", "presentation.DateTimeShape": "date/time",
    "presentation.HeaderShape": "header", "presentation.PageShape": "slide preview",
    "presentation.ChartShape": "chart", "presentation.TableShape": "table",
    "presentation.OLE2Shape": "object", "presentation.MediaShape": "media",
    "drawing.TextShape": "text", "drawing.RectangleShape": "rectangle", "drawing.EllipseShape": "ellipse",
    "drawing.LineShape": "line", "drawing.PolyLineShape": "polyline", "drawing.PolyPolygonShape": "polygon",
    "drawing.ConnectorShape": "connector", "drawing.GraphicObjectShape": "image",
    "drawing.TableShape": "table", "drawing.GroupShape": "group", "drawing.OLE2Shape": "object",
    "drawing.MediaShape": "media", "drawing.OpenBezierShape": "curve", "drawing.ClosedBezierShape": "curve",
}
_PRESET_BY_TYPE = {v: k for k, v in PRESET_SHAPES.items()}
ROLES = {"title": (T_TITLE,), "body": ("com.sun.star.presentation.OutlinerShape",),
         "subtitle": ("com.sun.star.presentation.SubtitleShape",)}


def _shape_kind(sh) -> str:
    t = sh.getShapeType().replace("com.sun.star.", "")
    if t == "drawing.CustomShape":
        geo = {p.Name: p.Value for p in sh.CustomShapeGeometry}
        typ = str(geo.get("Type", ""))
        if typ in _PRESET_BY_TYPE:
            return _PRESET_BY_TYPE[typ]
        if typ.startswith("ooxml-"):
            return typ[6:]
        return typ if typ not in ("", "non-primitive") else "custom shape"
    return SHAPE_TYPES.get(t, t.split(".")[-1])


def _shapes(page) -> list:
    return [page.getByIndex(i) for i in range(page.getCount())]


def _find(page, ref, where: str):
    shapes = _shapes(page)
    if isinstance(ref, int) or str(ref).strip().isdigit():
        n = int(ref)
        if 1 <= n <= len(shapes):
            return shapes[n - 1], n
    else:
        r = str(ref).strip()
        for test in (lambda s: s.Name == r, lambda s: s.Name.casefold() == r.casefold(),
                     lambda s: _shape_kind(s) == r.casefold()):
            for i, s in enumerate(shapes):
                if test(s):
                    return s, i + 1
    listing = "; ".join(f"{i + 1}: {s.Name or _shape_kind(s)}" for i, s in enumerate(shapes)) or "none"
    raise ValueError(f"No shape {ref!r} on {where}. Shapes: {listing}. Use list_shapes to see them.")


def _rotation(sh) -> float:
    """Clockwise degrees (LibreOffice stores counter-clockwise 1/100 degrees)."""
    a = sh.RotateAngle if _has(sh, "RotateAngle") else 0
    return round((-a / 100) % 360, 2) if a else 0.0


def _rect(sh) -> tuple[int, int, int, int]:
    """Unrotated x, y, width, height (LibreOffice rotates around the centre)."""
    size = sh.Size
    if _has(sh, "RotateAngle") and sh.RotateAngle and _has(sh, "BoundRect"):
        b = sh.BoundRect
        cx, cy = b.X + b.Width / 2, b.Y + b.Height / 2
        return round(cx - size.Width / 2), round(cy - size.Height / 2), size.Width, size.Height
    p = sh.Position
    return p.X, p.Y, size.Width, size.Height


def _first_char(sh) -> dict:
    try:
        c = sh.getText().createTextCursor()
        c.gotoStart(False)
        c.goRight(1, True)
        info = {"font": c.CharFontName, "size": round(c.CharHeight, 1), "color": _hex(c.CharColor)}
        if c.CharWeight > 100:
            info["bold"] = True
        if c.CharPosture.value != "NONE":
            info["italic"] = True
        return info
    except Exception:
        return {}


def _shape_info(sh, n: int) -> dict:
    x, y, w, h = _rect(sh)
    info: dict = {"shape": n, "name": sh.Name, "type": _shape_kind(sh),
                  "x": _cm(x), "y": _cm(y), "width": _cm(w), "height": _cm(h)}
    if sh.getShapeType() == "com.sun.star.drawing.LineShape":
        pts = sh.PolyPolygon[0]
        info["from"], info["to"] = [_cm(pts[0].X), _cm(pts[0].Y)], [_cm(pts[-1].X), _cm(pts[-1].Y)]
    if rot := _rotation(sh):
        info["rotation"] = rot
    if _has(sh, "IsEmptyPresentationObject") and sh.IsEmptyPresentationObject:
        info["empty_placeholder"] = True
    text = _shape_text(sh)
    if text:
        info["text"] = text if len(text) <= 300 else text[:300] + "…"
        if fmt := _first_char(sh):
            info["text_format"] = fmt
    if _has(sh, "FillStyle") and sh.getShapeType() != "com.sun.star.drawing.LineShape":
        info["fill"] = _fill_info(sh)
    if _has(sh, "LineStyle"):
        info["line"] = ("none" if sh.LineStyle.value == "NONE"
                        else f"{_hex(sh.LineColor)}, {_pt(sh.LineWidth)} pt")
    return info


def _set_geometry(sh, page, x, y, width, height, rotation=None) -> None:
    if any(v is not None for v in (x, y, width, height)):
        angle = sh.RotateAngle if _has(sh, "RotateAngle") else 0
        if angle:
            sh.RotateAngle = 0  # rotation is around the centre, so this restores the plain rect
        if height is not None and _has(sh, "TextAutoGrowHeight"):
            sh.TextAutoGrowHeight = False
        pos, size = sh.Position, sh.Size
        nw = _hmm(width, page.Width) if width is not None else size.Width
        nh = _hmm(height, page.Height) if height is not None else size.Height
        sh.Size = uno.createUnoStruct("com.sun.star.awt.Size", max(nw, 1), max(nh, 1))
        nx = _hmm(x, page.Width) if x is not None else pos.X
        ny = _hmm(y, page.Height) if y is not None else pos.Y
        sh.Position = uno.createUnoStruct("com.sun.star.awt.Point", nx, ny)
        if angle:
            sh.RotateAngle = angle
    if rotation is not None:
        sh.RotateAngle = round((-float(rotation) % 360) * 100) % 36000


def _set_line(sh, line_color: str | None, line_width: float | None) -> None:
    if line_color is not None:
        if str(line_color).lower() == "none":
            sh.LineStyle = _enum("drawing.LineStyle", "NONE")
        else:
            if sh.LineStyle.value == "NONE":
                sh.LineStyle = _enum("drawing.LineStyle", "SOLID")
            sh.LineColor = _color(line_color)
            _plain_color(sh, "LineColor")
    if line_width is not None:
        sh.LineWidth = round(line_width * 2540 / 72)
        if line_width > 0 and sh.LineStyle.value == "NONE":
            sh.LineStyle = _enum("drawing.LineStyle", "SOLID")


def _set_arrows(sh, arrow: str | None) -> None:
    if arrow is None:
        return
    sh.LineStartName = "Arrow" if arrow in ("start", "both") else ""
    sh.LineEndName = "Arrow" if arrow in ("end", "both") else ""
    for side in ("LineStartWidth", "LineEndWidth"):
        setattr(sh, side, max(300, sh.LineWidth * 3))


# ---- text formatting

ALIGN = {"left": 0, "right": 1, "justify": 2, "center": 3}
Align = Literal["left", "center", "right", "justify"]
VALIGN = {"top": "TOP", "middle": "CENTER", "bottom": "BOTTOM"}


def _char_props(font=None, size=None, bold=None, italic=None, underline=None, color=None) -> dict:
    p: dict = {}
    if font:
        p["CharFontName"] = font
    if size:
        p["CharHeight"] = float(size)
    if bold is not None:
        p["CharWeight"] = 150.0 if bold else 100.0
    if italic is not None:
        p["CharPosture"] = _enum("awt.FontSlant", "ITALIC" if italic else "NONE")
    if underline is not None:
        p["CharUnderline"] = 1 if underline else 0
    if color is not None:
        p["CharColor"] = _color(color)
    return p


def _para_props(align=None, line_spacing=None, space_before=None, space_after=None) -> dict:
    p: dict = {}
    if align:
        p["ParaAdjust"] = ALIGN[align]
    if line_spacing is not None:
        ls = uno.createUnoStruct("com.sun.star.style.LineSpacing")
        ls.Mode, ls.Height = 0, round(line_spacing * 100)
        p["ParaLineSpacing"] = ls
    if space_before is not None:
        p["ParaTopMargin"] = round(space_before * 2540 / 72)
    if space_after is not None:
        p["ParaBottomMargin"] = round(space_after * 2540 / 72)
    return p


def _same(a, b) -> bool:
    if isinstance(b, float):
        return isinstance(a, (int, float)) and abs(a - b) < 0.05
    if isinstance(b, uno.Enum):
        return getattr(a, "value", a) == b.value
    if hasattr(b, "Mode") and hasattr(b, "Height"):
        return getattr(a, "Mode", None) == b.Mode and getattr(a, "Height", None) == b.Height
    return a == b


def _set_all(obj, props: dict, only_diff: bool = False) -> bool:
    changed = False
    for k, v in props.items():
        if only_diff and _same(obj.getPropertyValue(k), v):
            continue
        obj.setPropertyValue(k, v)
        if k == "CharColor":
            _plain_color(obj, k)
        changed = True
    return changed


def _paragraphs(sh) -> list:
    en = sh.getText().createEnumeration()
    out = []
    while en.hasMoreElements():
        out.append(en.nextElement())
    return out


def _set_bullets(para, kind: str, char: str | None, level: int | None) -> None:
    if level is not None:
        para.NumberingLevel = max(0, min(level - 1, 8))
    if kind == "none":
        para.NumberingIsNumber = False
        return
    lvl = para.NumberingLevel
    if lvl is None or lvl < 0:
        para.NumberingLevel = lvl = 0
    para.NumberingIsNumber = True
    rules = para.NumberingRules
    props = {p.Name: p.Value for p in rules.getByIndex(lvl)}
    if kind == "number":
        props.update(NumberingType=4, Suffix=".", Prefix="", BulletRelSize=100)
    else:
        props.update(NumberingType=6, BulletRelSize=props.get("BulletRelSize") or 100)
        props["BulletChar"] = char or (props.get("BulletChar") if props.get("NumberingType") == 6 else None) or "•"
    if (props.get("LeftMargin") or 0) <= 0:
        props.update(LeftMargin=900 * (lvl + 1), FirstLineOffset=-900)
    rules.replaceByIndex(lvl, uno.Any("[]com.sun.star.beans.PropertyValue",
                                      tuple(_props(**props))))
    para.NumberingRules = rules


def _text_ranges(sh, paragraphs: list[int] | None, match: str | None) -> list:
    text = sh.getText()
    if match:
        s, needle, out, i = sh.getString(), match.casefold(), [], 0
        hay = s.casefold()
        while (i := hay.find(needle, i)) >= 0:
            c = text.createTextCursor()
            c.gotoStart(False)
            c.goRight(i, False)
            c.goRight(len(match), True)
            out.append(c)
            i += len(match)
        if not out:
            raise ValueError(f"{match!r} isn't in this shape's text.")
        return out
    if paragraphs:
        paras = _paragraphs(sh)
        bad = [p for p in paragraphs if not 1 <= p <= len(paras)]
        if bad:
            raise ValueError(f"Paragraph {bad[0]} doesn't exist; the shape has {len(paras)}.")
        return [paras[p - 1] for p in paragraphs]
    c = text.createTextCursor()
    c.gotoStart(False)
    c.gotoEnd(True)
    return [c]


# ---- transitions

# effect -> (TransitionType, TransitionSubtype); a "*" subtype is filled in from direction
TRANSITIONS = {
    "fade": ("FADE", "CROSSFADE"), "fade_through_black": ("FADE", "FADEOVERCOLOR"),
    "dissolve": ("DISSOLVE", "DEFAULT"), "push": ("PUSHWIPE", "*"), "cover": ("SLIDEWIPE", "*"),
    "uncover": ("SLIDEWIPE", "*"), "wipe": ("BARWIPE", "*"), "split": ("BARNDOORWIPE", "VERTICAL"),
    "circle": ("ELLIPSEWIPE", "CIRCLE"), "box": ("IRISWIPE", "RECTANGLE"),
    "clock": ("CLOCKWIPE", "CLOCKWISETWELVE"), "blinds": ("BLINDSWIPE", "VERTICAL"),
    "checkerboard": ("CHECKERBOARDWIPE", "DOWN"), "random_bars": ("RANDOMBARWIPE", "VERTICAL"),
}
TransitionName = Literal["none", "fade", "fade_through_black", "dissolve", "push", "cover", "uncover",
                         "wipe", "split", "circle", "box", "clock", "blinds", "checkerboard", "random_bars"]
FROM = {"left": "FROMLEFT", "right": "FROMRIGHT", "top": "FROMTOP", "bottom": "FROMBOTTOM"}


def _tconst(group: str, name: str) -> int:
    return uno.getConstantByName(f"com.sun.star.animations.{group}.{name}")


def _transition_info(page) -> dict | str:
    t = page.TransitionType
    info: dict
    if not t:
        info = {"effect": "none"}
    else:
        name = "other"
        for eff, (typ, sub) in TRANSITIONS.items():
            if _tconst("TransitionType", typ) != t:
                continue
            if sub != "*" and _tconst("TransitionSubType", sub) != page.TransitionSubtype:
                continue
            if typ == "SLIDEWIPE" and (eff == "uncover") == bool(page.TransitionDirection):
                continue
            name = eff
            break
        info = {"effect": name, "duration": round(page.TransitionDuration, 2)}
    if page.Change == 1:
        info["advance_after"] = round(page.HighResDuration or page.Duration, 2)
    return info if len(info) > 1 or info["effect"] != "none" else "none"


# ---- read tools


def _style_summary(style) -> dict:
    info = {"font": style.CharFontName, "size": round(style.CharHeight, 1), "color": _hex(style.CharColor)}
    if style.CharWeight > 100:
        info["bold"] = True
    if style.CharPosture.value != "NONE":
        info["italic"] = True
    return info


def _master_styles(doc, master) -> Any:
    fam = doc.getStyleFamilies()
    return fam.getByName(master.Name) if fam.hasByName(master.Name) else None


@tool(READ)
def get_presentation_info(path: str | None = None) -> dict:
    """The design of a presentation: slide size, master pages (with backgrounds,
    title/body fonts and which slides use them), the available layouts, and each
    slide's layout, master, background, transition and hidden state.
    Read-only: never changes the file (if it isn't open in LibreOffice, a hidden
    headless LibreOffice is started to read it)."""
    with _deck(path, kinds=("presentation", "drawing")) as d:
        doc = d.doc
        pages = doc.getDrawPages()
        first = pages.getByIndex(0)
        w, h = first.Width, first.Height
        ratio = next((r for r in ("16:9", "16:10", "4:3")
                      if abs(w / h - SIZES[r][0] / SIZES[r][1]) < 0.01), f"{w / h:.3f}:1")
        ms = doc.getMasterPages()
        used: dict[str, list[int]] = {}
        slides = []
        pres = d.kind == "presentation"
        for i in range(pages.getCount()):
            p = pages.getByIndex(i)
            used.setdefault(p.MasterPage.Name, []).append(i + 1)
            info: dict = {"slide": i + 1}
            if pres:
                info["title"] = _shape_text(_find_shape(p, T_TITLE)) if _find_shape(p, T_TITLE) else ""
                info["layout"] = LAYOUT_NAMES.get(p.Layout, f"other ({p.Layout})")
            info["master"] = p.MasterPage.Name
            bg = p.Background if _has(p, "Background") else None
            own = _fill_info(bg) if bg is not None else "none"
            info["background"] = "from master" if own == "none" else own
            if pres:
                info["transition"] = _transition_info(p)
                if not p.Visible:
                    info["hidden"] = True
                if not p.IsBackgroundObjectsVisible:
                    info["master_objects_hidden"] = True
            slides.append(info)
        masters = []
        for i in range(ms.getCount()):
            m = ms.getByIndex(i)
            info = {"master": i + 1, "name": m.Name, "background": _fill_info(m.Background) if m.Background else "none",
                    "used_by_slides": used.get(m.Name, []), "shapes": m.getCount()}
            st = _master_styles(doc, m) if pres else None
            if st is not None:
                info["title_style"] = _style_summary(st.getByName("title"))
                info["body_style"] = _style_summary(st.getByName("outline1"))
            masters.append(info)
        res = {"slide_width_cm": _cm(w), "slide_height_cm": _cm(h), "aspect_ratio": ratio,
               "slide_count": pages.getCount(), "masters": masters, "slides": slides}
        if pres:
            res["layouts"] = list(LAYOUTS)
            if d.doc.getURL().lower().endswith((".pptx", ".ppt")):
                res["note"] = ("In PowerPoint files each PowerPoint layout is a master page here: "
                               "change a slide's layout with set_layout(master=...).")
        return res


@tool(READ)
def list_shapes(path: str | None = None, *, slide: int | None = None, master: str | None = None) -> dict:
    """List the shapes on a slide (or on a master page) in stacking order, back to
    front: number, name, type, position and size in cm, rotation, text, text font,
    fill and line. Shape numbers/names are what the other shape tools take.
    With the deck open in LibreOffice, slide can be omitted for the current slide.
    Read-only: never changes the file (if it isn't open in LibreOffice, a hidden
    headless LibreOffice is started to read it)."""
    with _deck(path, kinds=("presentation", "drawing")) as d:
        page, where = _target(d, slide, master)
        return {"page": where, "slide_width_cm": _cm(page.Width), "slide_height_cm": _cm(page.Height),
                "shapes": [_shape_info(sh, i + 1) for i, sh in enumerate(_shapes(page))]}


# ---- slide design tools


@tool(OVERWRITE)
def set_background(path: str | None = None, *, slides: Slides | None = None, master: str | None = None,
                   color: str | None = None, gradient_to: str | None = None, gradient_angle: float = 0,
                   gradient_style: GradientStyle = "linear", image: str | None = None,
                   image_mode: Literal["stretch", "tile", "center"] = "stretch",
                   transparency: int | None = None, use_master: bool = False,
                   show_master_objects: bool | None = None) -> str:
    """Set the background of slides (slides=[1, 3] or "all") or of a master page
    (master=name or number, or "all"; every slide using it changes unless it has its own).
    - solid: color
    - gradient: color (start) and gradient_to (end); gradient_angle in degrees
      (0 = start colour at the top, 90 = start colour on the left)
    - picture: image (a file path), image_mode stretch/tile/center
    use_master=true removes the slides' own background so the master's shows.
    show_master_objects hides/shows the master's logos and decorations on those slides."""
    with _deck(path, save=True, kinds=("presentation", "drawing"), undo="Change background") as d:
        doc = d.doc
        if (slides is None) == (master is None):
            raise ValueError("Give either slides (numbers or \"all\") or master.")
        if not (use_master or color or gradient_to or image or transparency is not None
                or show_master_objects is not None):
            raise ValueError("Say what background to use: color, gradient_to, image or use_master.")
        if master is not None:
            ms = doc.getMasterPages()
            targets = ([ms.getByIndex(i) for i in range(ms.getCount())] if master == "all"
                       else [_master(doc, master)])
            where = "all master pages" if master == "all" else f"master page '{targets[0].Name}'"
        else:
            nums = _slide_list(doc, slides)
            targets = [_page(doc, n) for n in nums]
            where = _span(nums, doc.getDrawPages().getCount())
        desc = "the master's background"
        for page in targets:
            if show_master_objects is not None and _has(page, "IsBackgroundObjectsVisible"):
                page.IsBackgroundObjectsVisible = show_master_objects
            if use_master:
                if master is not None:
                    raise ValueError("use_master only applies to slides.")
                # a typed empty value means "no own background" (void is refused)
                uno.invoke(page, "setPropertyValue",
                           ("Background", uno.Any("com.sun.star.beans.XPropertySet", None)))
                continue
            if not (color or gradient_to or image or transparency is not None):
                continue
            bg = doc.createInstance("com.sun.star.drawing.Background")
            old = page.Background if _has(page, "Background") else None
            if old is not None and not (color or gradient_to or image):  # only transparency
                for prop in ("FillStyle", "FillColor", "FillGradient", "FillBitmap", "FillBitmapMode"):
                    try:
                        bg.setPropertyValue(prop, old.getPropertyValue(prop))
                    except Exception:
                        pass
            desc = _apply_fill(bg, d, color, gradient_to, gradient_angle, gradient_style,
                               image, image_mode, transparency)
            page.Background = bg
        if show_master_objects is not None and not (use_master or color or gradient_to or image
                                                    or transparency is not None):
            return (f"{'Showing' if show_master_objects else 'Hiding'} the master's objects on {where}"
                    f"{d.note()}")
        return f"Background of {where} set to {desc}{d.note()}"


@tool(OVERWRITE)
def set_layout(path: str | None = None, *, slides: Slides, layout: LayoutName | None = None,
               master: str | None = None) -> str:
    """Change slides' layout (placeholder arrangement: title, title_content,
    two_content, title_only, blank, centered_text, ...) and/or the master page
    (design) they use. get_presentation_info lists the masters. In files from
    PowerPoint each PowerPoint layout is a master page, so pass master= there.
    Existing text is kept and moved into the new placeholders where possible."""
    with _deck(path, save=True, undo="Change layout") as d:
        if layout is None and master is None:
            raise ValueError("Give a layout and/or a master.")
        nums = _slide_list(d.doc, slides)
        m = _master(d.doc, master) if master is not None else None
        for n in nums:
            p = _page(d.doc, n)
            if m is not None:
                p.MasterPage = m
            if layout is not None:
                p.Layout = LAYOUTS[layout]
        what = " and ".join(x for x in (f"layout '{layout}'" if layout else "",
                                         f"master '{m.Name}'" if m is not None else "") if x)
        return f"{_span(nums, d.doc.getDrawPages().getCount()).capitalize()} now use {what}{d.note()}"


@tool(OVERWRITE)
def set_transition(path: str | None = None, *, slides: Slides, effect: TransitionName | None = None,
                   direction: Literal["left", "right", "top", "bottom"] | None = None,
                   duration: float | None = None, advance_after: float | None = None,
                   hidden: bool | None = None) -> str:
    """Set how slides appear in the slide show. effect: none, fade, fade_through_black,
    dissolve, push, cover, uncover, wipe, split, circle, box, clock, blinds,
    checkerboard, random_bars. direction (push/cover/uncover/wipe): where the new
    slide comes from. duration: seconds the effect takes. advance_after: seconds
    before moving on by itself (0 = wait for a click). hidden: skip the slide in the show."""
    with _deck(path, save=True, undo="Change transition") as d:
        nums = _slide_list(d.doc, slides)
        for n in nums:
            p = _page(d.doc, n)
            if effect == "none":
                p.TransitionType, p.TransitionSubtype = 0, 0
            elif effect is not None:
                typ, sub = TRANSITIONS[effect]
                frm = direction or "right"
                reverse = effect == "uncover"
                if sub == "*" and effect == "wipe":
                    sub = "LEFTTORIGHT" if frm in ("left", "right") else "TOPTOBOTTOM"
                    reverse = frm in ("right", "bottom")
                elif sub == "*":
                    sub = FROM[frm]
                p.TransitionType = _tconst("TransitionType", typ)
                p.TransitionSubtype = _tconst("TransitionSubType", sub)
                p.TransitionDirection = not reverse
                if effect == "fade_through_black":
                    p.TransitionFadeColor = 0
                if duration is None and not p.TransitionDuration:
                    p.TransitionDuration = 1.0
            if duration is not None:
                p.TransitionDuration = float(duration)
            if advance_after is not None:
                if advance_after > 0:
                    p.Change = 1
                    p.HighResDuration = float(advance_after)
                    p.Duration = max(1, round(advance_after))
                else:
                    p.Change = 0
            if hidden is not None:
                p.Visible = not hidden
        parts = []
        if effect is not None:
            parts.append(f"transition {effect}" + (f" from the {direction}" if direction else ""))
        if duration is not None:
            parts.append(f"{duration:g} s long")
        if advance_after is not None:
            parts.append(f"advance after {advance_after:g} s" if advance_after > 0 else "advance on click")
        if hidden is not None:
            parts.append("hidden" if hidden else "shown")
        return f"{_span(nums, d.doc.getDrawPages().getCount()).capitalize()}: {', '.join(parts) or 'unchanged'}{d.note()}"


SIZES = {"16:9": (28.0, 15.75), "16:10": (28.0, 17.5), "4:3": (28.0, 21.0),
         "widescreen": (33.867, 19.05), "a4": (29.7, 21.0), "letter": (27.94, 21.59)}


@tool(OVERWRITE)
def set_slide_size(path: str | None = None, *, size: Literal["16:9", "16:10", "4:3", "widescreen", "a4", "letter"] | None = None,
                   width: Length | None = None, height: Length | None = None,
                   portrait: bool = False, scale_content: bool = True) -> str:
    """Change the size / aspect ratio of every slide. size: 16:9 (28 x 15.75 cm),
    16:10, 4:3, widescreen (PowerPoint's 33.867 x 19.05 cm), a4, letter; or give
    width and height (cm). portrait swaps them. scale_content moves and resizes the
    shapes to fit the new size (font sizes stay)."""
    with _deck(path, save=True, kinds=("presentation", "drawing"), undo="Change slide size") as d:
        if size:
            w, h = (_hmm(v) for v in SIZES[size])
        elif width is not None and height is not None:
            w, h = _hmm(width), _hmm(height)
        else:
            raise ValueError("Give size, or both width and height.")
        if portrait and w > h:
            w, h = h, w
        pages = d.doc.getDrawPages()
        ms = d.doc.getMasterPages()
        all_pages = [pages.getByIndex(i) for i in range(pages.getCount())] + \
                    [ms.getByIndex(i) for i in range(ms.getCount())]
        ow, oh = all_pages[0].Width, all_pages[0].Height
        before = {id(p): [(sh, _rect(sh)) for sh in _shapes(p)] for p in all_pages}
        for p in all_pages:
            p.Width, p.Height = w, h
        moved = 0
        if scale_content and (ow, oh) != (w, h):
            fx, fy = w / ow, h / oh
            for p in all_pages:
                for sh, (x, y, sw, shh) in before[id(p)]:
                    if _rect(sh) != (x, y, sw, shh):
                        continue  # LibreOffice already re-laid it out (layout placeholders)
                    angle = sh.RotateAngle if _has(sh, "RotateAngle") else 0
                    if angle:
                        sh.RotateAngle = 0
                    if _has(sh, "TextAutoGrowHeight"):
                        grow, sh.TextAutoGrowHeight = sh.TextAutoGrowHeight, False
                    sh.Size = uno.createUnoStruct("com.sun.star.awt.Size", max(1, round(sw * fx)), max(1, round(shh * fy)))
                    sh.Position = uno.createUnoStruct("com.sun.star.awt.Point", round(x * fx), round(y * fy))
                    if _has(sh, "TextAutoGrowHeight"):
                        sh.TextAutoGrowHeight = grow
                    if angle:
                        sh.RotateAngle = angle
                    moved += 1
        return (f"Slides are now {_cm(w)} x {_cm(h)} cm (were {_cm(ow)} x {_cm(oh)})"
                + (f"; scaled {moved} shapes" if moved else "") + d.note())


# ---- shape tools


@tool(ADD)
def add_shape(path: str | None = None, *, slide: int | None = None, master: str | None = None,
              kind: ShapeKind = "text", text: str = "", x: Length = "10%", y: Length = "10%",
              width: Length | None = None, height: Length | None = None,
              image: str | None = None, name: str | None = None,
              fill: str | None = None, line_color: str | None = None, line_width: float | None = None,
              arrow: Literal["none", "start", "end", "both"] | None = None,
              rotation: float | None = None, font: str | None = None, size: float | None = None,
              bold: bool | None = None, italic: bool | None = None, color: str | None = None,
              align: Align | None = None) -> str:
    """Add a shape to a slide (or to a master page, so it shows on every slide using it).
    kind: text (a text box), rectangle, rounded_rectangle, ellipse, triangle, diamond,
    pentagon, hexagon, arrow, star, line, image (give image=path).
    x, y: top-left corner; width, height: size. Lengths are cm or strings like "25%"
    (of the slide), "30mm", "2in". A line goes from (x, y) to (x+width, y+height).
    fill / line_color: colours or "none"; line_width in pt; rotation: degrees clockwise.
    font, size (pt), bold, italic, color, align format the shape's text."""
    with _deck(path, save=True, kinds=("presentation", "drawing"), undo="Add shape") as d:
        page, where = _target(d, slide, master)
        W, H = page.Width, page.Height
        X, Y = _hmm(x, W), _hmm(y, H)
        Point = lambda a, b: uno.createUnoStruct("com.sun.star.awt.Point", round(a), round(b))
        Size = lambda a, b: uno.createUnoStruct("com.sun.star.awt.Size", max(1, round(a)), max(1, round(b)))
        if kind == "line":
            w = _hmm(width, W) if width is not None else round(W * 0.3)
            h = _hmm(height, H) if height is not None else 0
            sh = d.doc.createInstance("com.sun.star.drawing.LineShape")
            page.add(sh)
            sh.PolyPolygon = ((Point(X, Y), Point(X + w, Y + h)),)
            _set_arrows(sh, arrow)
        elif kind == "image":
            if not image:
                raise ValueError("Give image=path for an image.")
            g = _graphic(d.ctx, image)
            px, mm = g.SizePixel, g.Size100thMM
            iw, ih = (mm.Width, mm.Height) if mm.Width and mm.Height else (px.Width * 2540 / 96, px.Height * 2540 / 96)
            if width is not None and height is not None:
                w, h = _hmm(width, W), _hmm(height, H)
            elif width is not None:
                w = _hmm(width, W); h = w * ih / iw
            elif height is not None:
                h = _hmm(height, H); w = h * iw / ih
            else:
                scale = min(1.0, W * 0.6 / iw, H * 0.6 / ih)
                w, h = iw * scale, ih * scale
            sh = d.doc.createInstance("com.sun.star.drawing.GraphicObjectShape")
            page.add(sh)
            sh.Graphic = g
            sh.Size, sh.Position = Size(w, h), Point(X, Y)
        else:
            if kind == "text":
                sh = d.doc.createInstance("com.sun.star.drawing.TextShape")
                page.add(sh)
                sh.TextAutoGrowHeight = height is None
            else:
                sh = d.doc.createInstance("com.sun.star.drawing.CustomShape")
                page.add(sh)
                sh.CustomShapeGeometry = _props(Type=PRESET_SHAPES[kind])
                sh.TextAutoGrowHeight = False
                # centred text, as in shapes drawn in LibreOffice or PowerPoint
                sh.TextVerticalAdjust = _enum("drawing.TextVerticalAdjust", "CENTER")
                align = align or "center"
            w = _hmm(width, W) if width is not None else round(W * (0.5 if kind == "text" else 0.2))
            h = _hmm(height, H) if height is not None else (round(H * 0.1) if kind == "text" else w * (1 if kind in ("ellipse", "star", "pentagon", "hexagon", "diamond") else 0.6))
            sh.Size, sh.Position = Size(w, h), Point(X, Y)
            if kind == "text":
                sh.TextWordWrap = True
        if name:
            sh.Name = name
        if text and hasattr(sh, "setString"):
            sh.setString(text)
        if fill is not None and kind not in ("line", "image"):
            _apply_fill(sh, d, color=None if fill == "none" else fill, none=fill == "none")
        if line_color is not None or line_width is not None:
            _set_line(sh, line_color, line_width)
        if rotation:
            _set_geometry(sh, page, None, None, None, None, rotation)
        char = _char_props(font, size, bold, italic, None, color)
        para = _para_props(align)
        if text and (char or para):
            for r in _text_ranges(sh, None, None):
                _set_all(r, {**char, **para})
        n = page.getCount()
        return f"Added a {kind} as shape {n}{f' ({name})' if name else ''} on {where}{d.note()}"


@tool(OVERWRITE)
def edit_shape(path: str | None = None, *, slide: int | None = None, master: str | None = None,
               shape: str | int, x: Length | None = None, y: Length | None = None,
               width: Length | None = None, height: Length | None = None, rotation: float | None = None,
               fill: str | None = None, gradient_to: str | None = None, gradient_angle: float = 0,
               image: str | None = None, transparency: int | None = None,
               line_color: str | None = None, line_width: float | None = None,
               arrow: Literal["none", "start", "end", "both"] | None = None,
               shadow: bool | None = None, text: str | None = None, name: str | None = None,
               z_order: Literal["front", "back", "forward", "backward"] | int | None = None) -> str:
    """Move, resize, rotate, restyle or re-stack one shape. shape: its number or name
    from list_shapes (or "title" / "body" / "subtitle"). Only what you give changes.
    x, y, width, height: cm or "25%" / "30mm"; rotation: degrees clockwise.
    fill: colour or "none" (with gradient_to: a gradient; gradient_angle in degrees);
    image: new picture for an image shape, otherwise a picture fill; transparency 0-100.
    line_color: colour or "none"; line_width in pt; arrow for lines.
    text replaces the text (keeps the formatting of its start; for bullets in body
    placeholders use edit_slide). z_order: front, back, forward, backward, or a
    position (1 = at the back)."""
    with _deck(path, save=True, kinds=("presentation", "drawing"), undo="Edit shape") as d:
        page, where = _target(d, slide, master)
        sh, n = _find(page, shape, where)
        done = []
        if name is not None:
            sh.Name = name
            done.append(f"renamed to {name}")
        if any(v is not None for v in (x, y, width, height, rotation)):
            _set_geometry(sh, page, x, y, width, height, rotation)
            done.append("moved/resized" if rotation is None else "geometry changed")
        if image and sh.getShapeType().endswith("GraphicObjectShape"):
            sh.Graphic = _graphic(d.ctx, image)
            done.append("picture replaced")
            image = None
        if fill is not None or gradient_to is not None or image or transparency is not None:
            if not _has(sh, "FillStyle"):
                raise ValueError("This shape has no fill.")
            done.append("fill " + _apply_fill(sh, d, None if fill == "none" else fill, gradient_to,
                                              gradient_angle, "linear", image, "stretch", transparency,
                                              none=fill == "none"))
        if line_color is not None or line_width is not None:
            _set_line(sh, line_color, line_width)
            done.append("line changed")
        if arrow is not None:
            _set_arrows(sh, arrow)
            done.append(f"arrows: {arrow}")
        if shadow is not None:
            sh.Shadow = shadow
            done.append("shadow on" if shadow else "shadow off")
        if text is not None:
            sh.setString(text)
            done.append("text replaced")
        if z_order is not None:
            last = page.getCount() - 1
            cur = sh.ZOrder
            new = {"front": last, "back": 0, "forward": min(last, cur + 1), "backward": max(0, cur - 1)}.get(
                z_order, None) if isinstance(z_order, str) else max(0, min(last, int(z_order) - 1))
            sh.ZOrder = new
            n = sh.ZOrder + 1
            done.append(f"now shape {n} in the stacking order")
        if not done:
            raise ValueError("Nothing to change: give a property such as x, fill or z_order.")
        return f"Shape {sh.Name or n} on {where}: {'; '.join(done)}{d.note()}"


@tool(DESTRUCTIVE)
def delete_shape(path: str | None = None, *, slide: int | None = None, master: str | None = None,
                 shape: str | int) -> str:
    """Delete a shape (number or name from list_shapes) from a slide or master page."""
    with _deck(path, save=True, kinds=("presentation", "drawing"), undo="Delete shape") as d:
        page, where = _target(d, slide, master)
        sh, n = _find(page, shape, where)
        label = sh.Name or _shape_kind(sh)
        page.remove(sh)
        return f"Deleted shape {n} ({label}) from {where}{d.note()}"


@tool(OVERWRITE)
def format_text(path: str | None = None, *, slide: int | None = None, master: str | None = None,
                shape: str | int, paragraphs: list[int] | None = None, match: str | None = None,
                font: str | None = None, size: float | None = None, bold: bool | None = None,
                italic: bool | None = None, underline: bool | None = None, color: str | None = None,
                align: Align | None = None, bullets: Literal["none", "bullet", "number"] | None = None,
                bullet_char: str | None = None, indent_level: int | None = None,
                line_spacing: float | None = None, space_before: float | None = None,
                space_after: float | None = None,
                vertical_align: Literal["top", "middle", "bottom"] | None = None,
                autofit: bool | None = None) -> str:
    """Format the text in one shape (number or name from list_shapes, or "title"/"body").
    By default the whole text; paragraphs=[1, 3] limits it to those paragraphs, and
    match="word" to every occurrence of that text. font, size (pt), bold, italic,
    underline, color; align (left/center/right/justify); bullets none/bullet/number
    (bullet_char e.g. "–"), indent_level (1 = top level); line_spacing (1 = single,
    1.5 ...); space_before/space_after in pt; vertical_align of the text in the shape;
    autofit shrinks text to fit the shape."""
    with _deck(path, save=True, kinds=("presentation", "drawing"), undo="Format text") as d:
        page, where = _target(d, slide, master)
        sh, n = _find(page, shape, where)
        if not hasattr(sh, "getText"):
            raise ValueError(f"Shape {n} has no text.")
        char = _char_props(font, size, bold, italic, underline, color)
        para = _para_props(align, line_spacing, space_before, space_after)
        ranges = _text_ranges(sh, paragraphs, match)
        for r in ranges:
            _set_all(r, {**char, **para})
        if bullets is not None or indent_level is not None:
            if match:
                raise ValueError("Bullets apply to whole paragraphs; use paragraphs= instead of match=.")
            count = len(_paragraphs(sh))
            for i in (paragraphs or range(1, count + 1)):
                p = _paragraphs(sh)[i - 1]  # fresh: earlier changes re-flow the text
                kind = bullets or ("bullet" if p.NumberingIsNumber else "none")
                _set_bullets(p, kind, bullet_char, indent_level)
        if vertical_align is not None:
            sh.TextVerticalAdjust = _enum("drawing.TextVerticalAdjust", VALIGN[vertical_align])
        if autofit is not None:
            sh.TextFitToSize = _enum("drawing.TextFitToSizeType", "AUTOFIT" if autofit else "NONE")
        scope = (f"{len(ranges)} match(es) of {match!r}" if match else
                 f"paragraph(s) {', '.join(map(str, paragraphs))}" if paragraphs else "all text")
        return f"Formatted {scope} in shape {sh.Name or n} on {where}{d.note()}"


def _restyle_shape(sh, char: dict, para: dict) -> bool:
    """Apply char/para props where they differ. In body placeholders the size is the
    top level's; deeper levels keep their proportion to it.
    Reads everything first, then writes per paragraph through fresh paragraph objects:
    a size change re-flows the text, and walking a portion enumeration across that
    crashes LibreOffice (editeng)."""
    body = sh.getShapeType() == "com.sun.star.presentation.OutlinerShape"
    keys = list(char) + (["CharHeight"] if "CharHeight" not in char else [])
    info = []
    for p in _paragraphs(sh):
        portions = []
        en = p.createEnumeration()
        while en.hasMoreElements():
            r = en.nextElement()
            portions.append({k: r.getPropertyValue(k) for k in keys})
        size = portions[0]["CharHeight"] if portions else p.CharHeight
        info.append((max(p.NumberingLevel or 0, 0), size, portions,
                     {k: p.getPropertyValue(k) for k in para}))
    base = None
    if body and "CharHeight" in char and info:
        top = min(info, key=lambda x: x[0])
        base = top[1] or char["CharHeight"]
    changed = False
    for i, (_lvl, size, portions, pvals) in enumerate(info):
        want = dict(char)
        if base:
            want["CharHeight"] = round(char["CharHeight"] * size / base, 1)
        chars = {k: v for k, v in want.items() if any(not _same(po[k], v) for po in portions)}
        paras = {k: v for k, v in para.items() if not _same(pvals[k], v)}
        if chars or paras:
            p = _paragraphs(sh)[i]
            if chars:
                # a cursor over the paragraph, so the props override per-run formatting
                _set_all(sh.getText().createTextCursorByRange(p), chars)
            if paras:
                _set_all(p, paras)
            changed = True
    return changed


TEXT_ROLES = Literal["title", "body", "subtitle", "notes", "text_boxes", "all"]
_STYLE_NAMES = {"title": ["title"], "subtitle": ["subtitle"], "notes": ["notes"],
                "body": [f"outline{i}" for i in range(1, 10)]}


def _role_shapes(page, role: str) -> list:
    out = []
    for sh in _shapes(page):
        t = sh.getShapeType()
        is_placeholder = t.startswith("com.sun.star.presentation.")
        if role == "all" and hasattr(sh, "getText") and t != "com.sun.star.drawing.TableShape" \
                and not t.endswith(("SlideNumberShape", "FooterShape", "DateTimeShape", "HeaderShape")):
            out.append(sh)
        elif role in ROLES and t in ROLES[role]:
            out.append(sh)
        elif role == "text_boxes" and not is_placeholder and hasattr(sh, "getText") and sh.getString() \
                and t != "com.sun.star.drawing.TableShape":
            out.append(sh)
    return out


@tool(OVERWRITE)
def format_all_text(path: str | None = None, *, role: TEXT_ROLES, slides: Slides | None = None,
                    master: str | None = None, masters_only: bool = False,
                    font: str | None = None, size: float | None = None, bold: bool | None = None,
                    italic: bool | None = None, underline: bool | None = None, color: str | None = None,
                    align: Align | None = None) -> str:
    """Theme-wide text formatting, e.g. "make every title dark blue" or "use Inter
    everywhere". role: title, body, subtitle, notes, text_boxes (non-placeholder text)
    or all. Changes the master pages' text styles (so new slides match too) and the
    matching text on every slide (or just slides=[...] / slides using master=...).
    For body text, size is the top bullet level; deeper levels keep their proportion.
    masters_only=true changes only the master styles (slides with their own
    formatting keep it)."""
    with _deck(path, save=True, undo="Format all text") as d:
        doc = d.doc
        char = _char_props(font, size, bold, italic, underline, color)
        para = _para_props(align)
        if not char and not para:
            raise ValueError("Give at least one of font, size, bold, italic, underline, color, align.")
        pages = doc.getDrawPages()
        nums = _slide_list(doc, slides)
        if master is not None:
            m = _master(doc, master)
            nums = [n for n in nums if pages.getByIndex(n - 1).MasterPage.Name == m.Name]
            masters = [m]
        else:
            seen: dict[str, Any] = {}
            for n in nums:
                mp = pages.getByIndex(n - 1).MasterPage
                seen.setdefault(mp.Name, mp)
            masters = list(seen.values()) if slides is not None else \
                [doc.getMasterPages().getByIndex(i) for i in range(doc.getMasterPages().getCount())]
        style_names = (_STYLE_NAMES["title"] + _STYLE_NAMES["subtitle"] + _STYLE_NAMES["body"]
                       if role == "all" else _STYLE_NAMES.get(role, []))
        ratios: dict[str, list[float]] = {}
        styled = 0
        for m in masters:
            fam = _master_styles(doc, m)
            if fam is None:
                continue
            outl = [fam.getByName(f"outline{i}").CharHeight for i in range(1, 10)]
            ratios[m.Name] = [h / outl[0] if outl[0] else 1.0 for h in outl]
            for sname in style_names:
                if not fam.hasByName(sname):
                    continue
                st = fam.getByName(sname)
                props = {**char, **para}
                if "CharHeight" in props and sname.startswith("outline"):
                    props["CharHeight"] = round(char["CharHeight"] * ratios[m.Name][int(sname[7:]) - 1], 1)
                _set_all(st, props)
                styled += 1
        changed_shapes = 0
        changed_slides = set()
        targets: list[tuple[Any, int | None]] = []
        if role in ROLES or role == "all":
            # PowerPoint files carry direct formatting on the masters' placeholders,
            # which would override the styles above
            for m in masters:
                targets += [(sh, None) for sh in _role_shapes(m, role) if sh.getShapeType() in
                            (T_TITLE,) + T_BODY]
        if not masters_only:
            for n in nums:
                p = pages.getByIndex(n - 1)
                shapes = _role_shapes(p.getNotesPage(), "all") if role == "notes" else _role_shapes(p, role)
                if role == "notes":
                    shapes = [s for s in shapes if s.getShapeType() == T_NOTES]
                targets += [(sh, n) for sh in shapes]
        for sh, n in targets:
            if _restyle_shape(sh, char, para) and n is not None:
                changed_shapes += 1
                changed_slides.add(n)
        parts = []
        if styled:
            parts.append(f"{role} style of {len(masters)} master page(s)")
        if changed_shapes:
            parts.append(f"{changed_shapes} shape(s) on {len(changed_slides)} slide(s)")
        return ("Changed " + " and ".join(parts) if parts else "Nothing needed changing") + d.note()


# --------------------------------------------------------------------------
# Spreadsheet tools
# --------------------------------------------------------------------------


@tool(READ)
def read_sheet(path: str, sheet: str | None = None, range: str | None = None,
               formulas: bool = False) -> dict:
    """Read a spreadsheet range (e.g. 'A1:D20'; default: the whole used area) from a
    sheet (default: the first). formulas=true returns formulas instead of values.
    Read-only: never changes the file (if it isn't open in LibreOffice, a hidden
    headless LibreOffice is started to read it)."""
    with _open(path) as d:
        _need(d, "spreadsheet")
        sh = _sheet(d.doc, sheet)
        res = _sheet_dump(sh, sh.getCellRangeByName(range) if range else None, formulas)
        res["all_sheets"] = list(d.doc.getSheets().getElementNames())
        return res


@tool(OVERWRITE)
def write_cells(path: str, start_cell: str, rows: list[list[str | float | int | bool | None]],
                sheet: str | None = None) -> str:
    """Write a block of values starting at start_cell (e.g. 'B2'). rows is a list of rows.
    Strings starting with '=' are formulas; send numbers as numbers. A sheet name that
    doesn't exist yet is created."""
    with _open(path, save=True) as d:
        _need(d, "spreadsheet")
        sh = _sheet(d.doc, sheet, create=True)
        rng = _write_rows(sh, start_cell, rows)
        return f"Wrote {sh.getName()}!{rng}{d.note()}"


# --------------------------------------------------------------------------
# Live tools (need LibreOffice started with lo-live)
# --------------------------------------------------------------------------


def _active():
    desk, ctx = _live()
    doc = desk.getCurrentComponent()
    if doc is None or not hasattr(doc, "getCurrentController"):
        raise RuntimeError("No document is active in LibreOffice.")
    return doc, ctx


def _doc_info(doc) -> dict:
    info = {"title": doc.getTitle() if hasattr(doc, "getTitle") else "",
            "path": uno.fileUrlToSystemPath(doc.getURL()) if doc.getURL() else None,
            "type": _kind(doc), "unsaved_changes": bool(doc.isModified())}
    ctrl = doc.getCurrentController()
    k = info["type"]
    if k in ("presentation", "drawing") and ctrl is not None:
        info["current_slide"] = ctrl.getCurrentPage().Number
        info["slide_count"] = doc.getDrawPages().getCount()
    elif k == "spreadsheet" and ctrl is not None:
        info["active_sheet"] = ctrl.getActiveSheet().getName()
    return info


@tool(READ)
def get_active_document() -> dict:
    """Which document you're looking at in LibreOffice (path, type, current slide or
    sheet, unsaved changes), plus every other open document."""
    with _lock:
        doc, _ = _active()
        desk, _ = _live()
        others = []
        en = desk.getComponents().createEnumeration()
        while en.hasMoreElements():
            c = en.nextElement()
            if hasattr(c, "getURL") and c is not doc:
                others.append({"title": c.getTitle() if hasattr(c, "getTitle") else "",
                               "path": uno.fileUrlToSystemPath(c.getURL()) if c.getURL() else None})
        res = _doc_info(doc)
        res["other_open_documents"] = [o for o in others if o["path"] != res["path"]]
        return res


@tool(READ)
def read_active_document() -> str:
    """Read all text of the document you're looking at in LibreOffice, including
    unsaved ones (same format as read_document)."""
    with _lock:
        doc, ctx = _active()
        return _read_text(Doc(doc, ctx, True))


@tool(READ)
def get_selection() -> dict:
    """What's currently selected in the active LibreOffice window: text in Writer,
    cells in Calc, shapes/text in Impress (or the current slide if nothing is selected)."""
    with _lock:
        doc, _ = _active()
        kind = _kind(doc)
        sel = doc.getCurrentController().getSelection()
        if kind == "text":
            parts = []
            if sel is not None and hasattr(sel, "getCount"):
                parts = [sel.getByIndex(i).getString() for i in range(sel.getCount())]
            elif sel is not None and hasattr(sel, "getString"):
                parts = [sel.getString()]
            return {"type": kind, "text": "\n".join(parts)}
        if kind == "spreadsheet":
            ranges = []
            if sel.supportsService("com.sun.star.sheet.SheetCellRanges"):
                ranges = [sel.getByIndex(i) for i in range(sel.getCount())]
            elif hasattr(sel, "getDataArray"):
                ranges = [sel]
            return {"type": kind, "ranges": [
                {"range": r.AbsoluteName.replace("$", ""),
                 "rows": [[_cell_value(v) for v in row] for row in r.getDataArray()]} for r in ranges]}
        if kind in ("presentation", "drawing"):
            ctrl = doc.getCurrentController()
            page = ctrl.getCurrentPage()
            res = {"type": kind, "slide": page.Number}
            if sel is not None and hasattr(sel, "getCount") and sel.getCount():
                res["selected_shapes"] = [_shape_text(sel.getByIndex(i)) for i in range(sel.getCount())]
            else:
                res["slide_content"] = _slide_info(page, page.Number)
            return res
        return {"type": kind}


@tool(DESTRUCTIVE)
def insert_text(text: str, replace_selection: bool = False,
                at: Literal["cursor", "start", "end"] = "cursor") -> str:
    """Type text into the active LibreOffice window. Writer: at the cursor (or over the
    selection with replace_selection), or as new paragraphs at the start/end of the
    document with at='start'/'end'; newlines make paragraphs. Calc: into the selected
    cell ('=' for formulas). Impress: into the selected text box (appended, or replacing)."""
    with _lock:
        doc, _ = _active()
        kind = _kind(doc)
        ctrl = doc.getCurrentController()
        if kind == "text":
            body = doc.getText()
            if at in ("start", "end"):
                cur = body.createTextCursor()
                if at == "end":
                    cur.gotoEnd(False)
                    if body.getString():
                        body.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
                    _insert_paragraphs(body, cur, text)
                else:
                    cur.gotoStart(False)
                    _insert_paragraphs(body, cur, text)
                    if body.getString() != text:
                        body.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
                return f"Inserted text at the {at} of the document"
            vc = ctrl.getViewCursor()
            if replace_selection:
                vc.setString("")
            else:
                vc.collapseToEnd()
            _insert_paragraphs(vc.getText(), vc, text)
            return "Inserted text in Writer"
        if kind == "spreadsheet":
            sel = ctrl.getSelection()
            a = sel.getRangeAddress() if hasattr(sel, "getRangeAddress") else sel.getByIndex(0).getRangeAddress()
            sh = doc.getSheets().getByIndex(a.Sheet)
            cell = sh.getCellByPosition(a.StartColumn, a.StartRow)
            v: Any = text
            if re.fullmatch(r"-?\d+(\.\d+)?", text.strip()):
                v = float(text)
            _set_cell(cell, v)
            return f"Set {cell.AbsoluteName.replace('$', '')}"
        if kind in ("presentation", "drawing"):
            sel = ctrl.getSelection()
            if sel is None or not hasattr(sel, "getCount") or sel.getCount() != 1:
                raise RuntimeError("Select exactly one text box on the slide first.")
            sh = sel.getByIndex(0)
            sh.setString(text if replace_selection else sh.getString() + text)
            return "Updated the selected text box"
        raise RuntimeError(f"Can't insert text into a {kind} document.")


@tool(OVERWRITE)
def save_active(path: str | None = None) -> str:
    """Save the active LibreOffice document. With path, 'Save As' to that file
    (format from the extension, e.g. .pptx or .docx)."""
    with _lock:
        doc, _ = _active()
        if path is None:
            if not doc.getURL():
                raise RuntimeError("This document has never been saved; give a path.")
            doc.store()
            return f"Saved {uno.fileUrlToSystemPath(doc.getURL())}"
        p = _abs(path)
        ext = os.path.splitext(p)[1].lower().lstrip(".")
        doc.storeAsURL(uno.systemPathToFileUrl(p), _filter_props(_kind(doc), ext))
        return f"Saved as {p}"


@tool(OPEN)
def open_file(path: str) -> dict:
    """Open a file in your LibreOffice window (or bring it to the front if already open)."""
    p = _abs(path)
    if not os.path.exists(p):
        raise FileNotFoundError(f"No such file: {p}")
    with _lock:
        desk, _ = _live()
        doc = desk.loadComponentFromURL(uno.systemPathToFileUrl(p), "_default", 0, ())
        return _doc_info(doc)


if __name__ == "__main__":
    mcp.run()
