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

LIVE_PORT = int(os.environ.get("LO_MCP_LIVE_PORT", "2002"))
WORKER_PORT = int(os.environ.get("LO_MCP_WORKER_PORT", "2003"))
CACHE_DIR = os.path.expanduser(os.environ.get("LO_MCP_CACHE", "~/.cache/libreoffice-mcp"))
SOFFICE = shutil.which("soffice") or "/usr/bin/soffice"

mcp = MCPServer(
    "libreoffice",
    instructions=(
        "Tools for LibreOffice documents. Paths may be absolute or start with ~. "
        "Slide numbers are 1-based. Use export_slide_images to look at a deck after editing it. "
        "Live tools (get_active_document, read_active_document, get_selection, insert_text, "
        "save_active, open_file) "
        "need LibreOffice started with the lo-live launcher."
    ),
)

def tool(fn):
    """Register a tool, passing its error messages through to Claude (the SDK
    would otherwise replace them with a generic 'Error executing tool')."""
    @functools.wraps(fn)
    def wrapper(*a, **k):
        try:
            return fn(*a, **k)
        except ToolError:
            raise
        except Exception as e:
            raise ToolError(f"{type(e).__name__}: {e}") from e
    mcp.tool()(wrapper)
    return fn


_lock = threading.RLock()
_worker_proc: subprocess.Popen | None = None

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
            d.close(True)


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


LAYOUTS = {"title": 0, "title_content": 1, "title_only": 19, "blank": 20}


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


@tool
def read_document(path: str) -> str:
    """Read all text of a document: Writer/Word (headings as #, tables as |),
    Impress/PowerPoint (slide by slide with notes), Calc/Excel (each sheet as rows)."""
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


@tool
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


@tool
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


@tool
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


@tool
def list_slides(path: str) -> list[dict]:
    """List every slide with its number, title, body text and speaker notes."""
    with _open(path) as d:
        _need(d, "presentation")
        pages = d.doc.getDrawPages()
        return [_slide_info(pages.getByIndex(i), i + 1) for i in range(pages.getCount())]


@tool
def edit_slide(path: str, slide: int, title: str | None = None, body: str | None = None,
               notes: str | None = None) -> str:
    """Change a slide's title, body and/or speaker notes (omit what should stay).
    Body lines become bullets; '- ' prefixes are stripped and 2-space indents make sub-bullets."""
    with _open(path, save=True) as d:
        _need(d, "presentation")
        _set_slide(_page(d.doc, slide), title, body, notes)
        return f"Updated slide {slide}{d.note()}"


@tool
def add_slide(path: str, title: str = "", body: str = "", notes: str = "",
              position: int | None = None,
              layout: Literal["title_content", "title", "title_only", "blank"] = "title_content") -> str:
    """Insert a new slide. position is the slide number it should become (default: at the end)."""
    with _open(path, save=True, view=position is not None) as d:
        _need(d, "presentation")
        pages = d.doc.getDrawPages()
        count = pages.getCount()
        pos = count + 1 if position is None else max(1, min(position, count + 1))
        page = pages.insertNewByIndex(count - 1)  # appended at the end
        page.Layout = LAYOUTS[layout]
        if layout != "blank":
            _set_slide(page, title, body if layout in ("title_content", "title") else None, notes or None)
        elif notes:
            _set_slide(page, None, None, notes)
        if pos != count + 1:
            _move(d, count + 1, pos)
        return f"Added slide {pos}{d.note()}"


@tool
def delete_slide(path: str, slide: int) -> str:
    """Delete one slide."""
    with _open(path, save=True) as d:
        _need(d, "presentation")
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


@tool
def move_slide(path: str, slide: int, to: int) -> str:
    """Move a slide so it becomes slide number `to`."""
    with _open(path, save=True, view=True) as d:
        _need(d, "presentation")
        _move(d, slide, to)
        return f"Moved slide {slide} to position {to}{d.note()}"


@tool
def export_slide_images(path: str, slides: list[int] | None = None, width: int = 1280,
                        out_dir: str | None = None, return_images: bool = False) -> list:
    """Render slides (or Draw pages) to PNG so you can see the design.
    slides: which slide numbers (default all). Returns the PNG paths; with
    return_images=true the images themselves are returned too."""
    with _open(path) as d:
        _need(d, "presentation", "drawing")
        pages = d.doc.getDrawPages()
        nums = slides or list(range(1, pages.getCount() + 1))
        base = os.path.splitext(os.path.basename(_abs(path)))[0]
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
# Spreadsheet tools
# --------------------------------------------------------------------------


@tool
def read_sheet(path: str, sheet: str | None = None, range: str | None = None,
               formulas: bool = False) -> dict:
    """Read a spreadsheet range (e.g. 'A1:D20'; default: the whole used area) from a
    sheet (default: the first). formulas=true returns formulas instead of values."""
    with _open(path) as d:
        _need(d, "spreadsheet")
        sh = _sheet(d.doc, sheet)
        res = _sheet_dump(sh, sh.getCellRangeByName(range) if range else None, formulas)
        res["all_sheets"] = list(d.doc.getSheets().getElementNames())
        return res


@tool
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


@tool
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


@tool
def read_active_document() -> str:
    """Read all text of the document you're looking at in LibreOffice, including
    unsaved ones (same format as read_document)."""
    with _lock:
        doc, ctx = _active()
        return _read_text(Doc(doc, ctx, True))


@tool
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


@tool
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


@tool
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


@tool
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
