"""The Claude chat panel in LibreOffice's sidebar (Ctrl+Shift+Alt+J).

One panel per document window, each with its own Claude conversation
(continued with `claude -p --resume`). Drawn with plain UNO AWT controls,
styled to follow LibreOffice's light or dark theme."""

from __future__ import annotations

import threading
import time

import uno
import unohelper
from com.sun.star.awt import (XFocusListener, XKeyListener, XMouseListener,
                              XWindowListener)
from com.sun.star.awt.Key import RETURN
from com.sun.star.awt.KeyModifier import MOD1
from com.sun.star.lang import XComponent
from com.sun.star.ui import LayoutSize, XSidebarPanel, XToolPanel, XUIElement
from com.sun.star.ui.UIElementType import TOOLPANEL
from com.sun.star.view import XSelectionChangeListener

from . import core, ui

EXTENSION_ID = "io.github.meivenn.libreoffice-claude"

SYSTEM = """You are Claude, in a chat panel inside LibreOffice. A message may start with a
[LibreOffice ...] block describing the user's current document and selection; use it as
context. The panel shows plain text, so don't use Markdown symbols (no **, #, backticks or
tables); use plain lines and "• " for bullets. Be concise.

When the user wants text for their document (a rewrite, a paragraph, a list...), give just
that text with no preamble, so they can click "Insert" or "Replace" to put it in."""

EDIT_SYSTEM = """

You also have `libreoffice` tools that change the document directly, and the user has
allowed you to use them. The document is open in the user's LibreOffice window: use the
live tools (get_active_document, read_active_document, get_selection, insert_text) or, if it has a path, the
path-based tools with that path. Changes appear in their window immediately. Don't save
unless asked. After making changes, say in one or two lines what you changed."""

# Suggestions on the start screen: (label, prompt, send whole document?)
SUGGESTIONS = {
    "text": [
        ("Improve the selected text", "Improve the writing of my selection. Reply with only the new text.", False),
        ("Fix spelling and grammar", "Fix the spelling and grammar of my selection. Reply with only the corrected text.", False),
        ("Summarize this document", "Summarize this document in a few bullet points.", True),
        ("Suggest a better title", "Suggest three better titles for this document.", True),
    ],
    "presentation": [
        ("Tighten this slide's wording", "Rewrite the selected text to be shorter and punchier. Reply with only the new text.", False),
        ("Write speaker notes for this slide", "Write short speaker notes for the current slide.", True),
        ("Summarize the deck", "Summarize this presentation in a few bullet points.", True),
        ("What slide should come next?", "Suggest a title and bullet points for a slide that should come next.", True),
    ],
    "spreadsheet": [
        ("Explain the selected cells", "Explain what the selected cells show.", False),
        ("Help me write a formula", "Help me write a formula for the selected cells. Ask me what I need if it's unclear.", False),
        ("Summarize this sheet", "Summarize what this sheet contains and any notable patterns.", True),
        ("Spot problems in the data", "Look for problems or inconsistencies in this sheet's data.", True),
    ],
}
SUGGESTIONS["drawing"] = SUGGESTIONS["presentation"]

# Warm, Claude-inspired palettes (not Anthropic's official branding).
DARK = dict(bg=0x262624, surface=0x30302E, surface_hover=0x3A3A37, border=0x45443F,
            text=0xECEAE2, muted=0x9C998F, accent=0xD97757, accent_hover=0xE58B6C,
            on_accent=0xFFFFFF, chip_on=0x4A3A33)
LIGHT = dict(bg=0xFAF9F5, surface=0xF0EEE6, surface_hover=0xE6E3D9, border=0xDAD7CC,
             text=0x3D3929, muted=0x7A776C, accent=0xC96442, accent_hover=0xB5573A,
             on_accent=0xFFFFFF, chip_on=0xF3DED4)

M = 12          # outer margin
GAP = 8
PLACEHOLDER = "Ask Claude…"


def _font(height: float = 10, bold: bool = False):
    f = uno.createUnoStruct("com.sun.star.awt.FontDescriptor")
    f.Height = height
    f.Weight = 150.0 if bold else 100.0
    return f


def _luma(c: int) -> float:
    return (0.299 * ((c >> 16) & 255) + 0.587 * ((c >> 8) & 255) + 0.114 * (c & 255)) / 255


class _Mouse(unohelper.Base, XMouseListener):
    def __init__(self, press, enter=None, leave=None):
        self.press, self.enter, self.leave = press, enter, leave

    def mousePressed(self, ev):
        if ev.Buttons == 1:
            self.press()

    def mouseReleased(self, ev):
        pass

    def mouseEntered(self, ev):
        if self.enter:
            self.enter()

    def mouseExited(self, ev):
        if self.leave:
            self.leave()

    def disposing(self, ev):
        pass


class _Keys(unohelper.Base, XKeyListener):
    def __init__(self, fn):
        self.fn = fn

    def keyPressed(self, ev):
        if ev.KeyCode == RETURN and ev.Modifiers & MOD1:
            self.fn()

    def keyReleased(self, ev):
        pass

    def disposing(self, ev):
        pass


class _Focus(unohelper.Base, XFocusListener):
    def __init__(self, gained, lost):
        self.gained, self.lost = gained, lost

    def focusGained(self, ev):
        self.gained()

    def focusLost(self, ev):
        self.lost()

    def disposing(self, ev):
        pass


class _Resize(unohelper.Base, XWindowListener):
    def __init__(self, fn):
        self.fn = fn

    def windowResized(self, ev):
        r = ev.Source.getPosSize()
        self.fn(r.Width, r.Height)

    def windowMoved(self, ev):
        pass

    def windowShown(self, ev):
        pass

    def windowHidden(self, ev):
        pass

    def disposing(self, ev):
        pass


class _Selection(unohelper.Base, XSelectionChangeListener):
    def __init__(self, fn):
        self.fn = fn

    def selectionChanged(self, ev):
        try:
            self.fn()
        except Exception as e:
            core.log(f"selection listener: {e!r}")

    def disposing(self, ev):
        pass


class FlatButton:
    """A clickable label: flat, themed colours, hover state. Native buttons
    ignore custom colours under GTK, so this is drawn with a FixedText."""

    def __init__(self, panel: "Panel", name: str, label: str, fn, *, kind: str = "plain",
                 align: int = 1, font=None):
        self.panel, self.fn, self.kind, self.enabled, self.on = panel, fn, kind, True, False
        self.ctrl = panel._add("FixedText", name, Label=label, Align=align, NoLabel=True,
                               VerticalAlign=uno.Enum("com.sun.star.style.VerticalAlignment", "MIDDLE"),
                               FontDescriptor=font or _font(9.5), Border=0)
        m = _Mouse(self._click, lambda: self._paint(True), lambda: self._paint(False))
        panel._keep.append(m)
        self.ctrl.addMouseListener(m)
        self._paint(False)

    def _click(self):
        if self.enabled:
            self.fn()

    def _paint(self, hover: bool) -> None:
        c = self.panel.c
        bg, fg = {
            "accent": (c["accent_hover"] if hover else c["accent"], c["on_accent"]),
            "chip": (c["chip_on"] if self.on else (c["surface_hover"] if hover else c["surface"]),
                     c["accent"] if self.on else c["muted"]),
            "suggest": (c["surface_hover"] if hover else c["surface"], c["text"]),
            "plain": (c["surface_hover"] if hover else c["bg"], c["muted"]),
        }[self.kind]
        if not self.enabled:
            bg, fg = (c["surface"] if self.kind == "accent" else bg), c["border"]
        m = self.ctrl.getModel()
        m.BackgroundColor, m.TextColor = bg, fg

    def set_label(self, label: str) -> None:
        self.ctrl.getModel().Label = label

    def set_enabled(self, on: bool) -> None:
        self.enabled = on
        self._paint(False)

    def set_on(self, on: bool) -> None:
        self.on = on
        self._paint(False)

    def place(self, x, y, w, h) -> None:
        self.ctrl.setPosSize(x, y, w, h, 15)

    def show(self, on: bool) -> None:
        self.ctrl.setVisible(on)


class Panel(unohelper.Base, XToolPanel, XSidebarPanel):
    def __init__(self, uno_ctx, frame, parent):
        self.ctx, self.frame, self.parent = uno_ctx, frame, parent
        self.session_id: str | None = None
        self.last_answer = ""
        self.transcript = ""
        self.procs: list = []
        self.busy = False
        self.placeholder = True
        self.opts = {"sel": True, "doc": False, "edit": False}
        self._keep: list = []      # listeners must stay referenced
        self._controller = None
        self.c = self._palette()

        smgr = uno_ctx.ServiceManager
        tk = smgr.createInstanceWithContext("com.sun.star.awt.Toolkit", uno_ctx)
        self.cont = smgr.createInstanceWithContext("com.sun.star.awt.UnoControlContainer", uno_ctx)
        cm = smgr.createInstanceWithContext("com.sun.star.awt.UnoControlContainerModel", uno_ctx)
        cm.BackgroundColor = self.c["bg"]
        self.cont.setModel(cm)
        self.cont.createPeer(tk, parent)

        c = self.c
        # NB: AWT can't control stacking order, and under GTK an earlier control can
        # paint over later ones, so no control may overlap another.
        self.rule = self._add("FixedText", "rule", Label="", BackgroundColor=c["border"], Border=0)

        # header
        self.icon = self._add("ImageControl", "icon", ImageURL=self._icon_url(), ScaleImage=True,
                              Border=0, BackgroundColor=c["bg"])
        self.title = self._add("FixedText", "title", Label="Claude", FontDescriptor=_font(12, True),
                               TextColor=c["text"], BackgroundColor=c["bg"], Border=0)
        self.context = self._add("FixedText", "context", Label="", FontDescriptor=_font(8.5),
                                 TextColor=c["muted"], BackgroundColor=c["bg"], Border=0)
        self.btn_new = FlatButton(self, "new", "New chat", self.new_chat, font=_font(9))

        # start screen
        self.welcome = self._add("FixedText", "welcome", Label="", MultiLine=True,
                                 FontDescriptor=_font(13), TextColor=c["text"], BackgroundColor=c["bg"], Border=0)
        self.suggest = [FlatButton(self, f"sug{i}", "", self._suggest_fn(i), kind="suggest", align=0)
                        for i in range(4)]

        # conversation
        self.chat = self._add("Edit", "chat", MultiLine=True, ReadOnly=True, VScroll=True, Border=0,
                              BackgroundColor=c["bg"], TextColor=c["text"], FontDescriptor=_font(10),
                              Text="")
        self.btn_insert = FlatButton(self, "insert", "Insert", lambda: self.put("cursor"))
        self.btn_replace = FlatButton(self, "replace", "Replace", lambda: self.put("replace"))
        self.btn_copy = FlatButton(self, "copy", "Copy", self.copy)

        # composer
        self.input = self._add("Edit", "input", MultiLine=True, VScroll=False, Border=0,
                               BackgroundColor=c["surface"], TextColor=c["muted"],
                               FontDescriptor=_font(10), Text=PLACEHOLDER,
                               HelpText="Ctrl+Enter sends")
        self.chips = {
            "sel": FlatButton(self, "chip_sel", "Selection", lambda: self.toggle("sel"), kind="chip", font=_font(8.5)),
            "doc": FlatButton(self, "chip_doc", "Whole doc", lambda: self.toggle("doc"), kind="chip", font=_font(8.5)),
            "edit": FlatButton(self, "chip_edit", "Can edit", lambda: self.toggle("edit"), kind="chip", font=_font(8.5)),
        }
        self.chips["sel"].ctrl.getModel().HelpText = "Send what you've selected"
        self.chips["doc"].ctrl.getModel().HelpText = "Send the whole document's text"
        self.chips["edit"].ctrl.getModel().HelpText = ("Let Claude change this document directly "
                                                       "(opens LibreOffice's local control port)")
        self.btn_send = FlatButton(self, "send", "Send", self.send_or_stop, kind="accent", font=_font(9.5, True))
        self.hint = self._add("FixedText", "hint", Label="Ctrl+Enter to send", FontDescriptor=_font(8.5),
                              TextColor=c["muted"], BackgroundColor=c["bg"], Border=0,
                              VerticalAlign=uno.Enum("com.sun.star.style.VerticalAlignment", "MIDDLE"))

        for key, ch in self.chips.items():
            ch.set_on(self.opts[key])
        k = _Keys(lambda: None if self.busy else self.send_or_stop())
        f = _Focus(self._input_focus, self._input_blur)
        self._keep += [k, f]
        self.input.addKeyListener(k)
        self.input.addFocusListener(f)

        rs = _Resize(self.layout)
        self._keep.append(rs)
        parent.addWindowListener(rs)
        self._watch_selection()
        self._set_answer_actions()
        self.refresh_context()
        r = parent.getPosSize()
        self.layout(r.Width, r.Height)
        self.cont.setVisible(True)

    # ---- building

    def _palette(self) -> dict:
        try:
            face = self.parent.StyleSettings.FaceColor
            return dict(DARK if _luma(face) < 0.5 else LIGHT)
        except Exception:
            return dict(LIGHT)

    def _icon_url(self) -> str:
        try:
            pip = self.ctx.getValueByName("/singletons/com.sun.star.deployment.PackageInformationProvider")
            return pip.getPackageLocation(EXTENSION_ID) + "/icons/claude-64.png"
        except Exception:
            return ""

    def _add(self, kind, name, **props):
        smgr = self.ctx.ServiceManager
        model = smgr.createInstanceWithContext(f"com.sun.star.awt.UnoControl{kind}Model", self.ctx)
        for k, v in props.items():
            setattr(model, k, v)
        ctrl = smgr.createInstanceWithContext(f"com.sun.star.awt.UnoControl{kind}", self.ctx)
        ctrl.setModel(model)
        self.cont.addControl(name, ctrl)
        return ctrl

    def _watch_selection(self) -> None:
        try:
            ctrl = self.frame.getController()
            lst = _Selection(self.refresh_context)
            self._keep.append(lst)
            ctrl.addSelectionChangeListener(lst)
            self._controller = (ctrl, lst)
        except Exception as e:
            core.log(f"watch selection: {e!r}")

    # ---- layout

    def layout(self, w: int, h: int) -> None:
        w, h = max(w, 220), max(h, 360)
        self.cont.setPosSize(0, 0, w, h, 15)
        inner = w - 2 * M

        # header
        self.icon.setPosSize(M, M, 22, 22, 15)
        self.title.setPosSize(M + 30, M, inner - 30 - 80, 22, 15)
        self.btn_new.place(w - M - 72, M, 72, 22)
        self.context.setPosSize(M + 30, M + 22, inner - 30, 16, 15)
        top = M + 22 + 16 + GAP
        self.rule.setPosSize(0, top, w, 1, 15)
        top += 1 + GAP

        # composer (bottom up): chips, input box, then hint + Send
        send_h, input_h, chip_h = 30, 76, 22
        comp_h = chip_h + 6 + input_h + 6 + send_h
        comp_y = h - M - comp_h
        chip_w = (inner - 2 * 6) // 3
        for i, key in enumerate(("sel", "doc", "edit")):
            self.chips[key].place(M + i * (chip_w + 6), comp_y, chip_w, chip_h)
        self.input.setPosSize(M, comp_y + chip_h + 6, inner, input_h, 15)
        send_w, send_y = 72, comp_y + chip_h + 6 + input_h + 6
        self.btn_send.place(M + inner - send_w, send_y, send_w, send_h)
        self.hint.setPosSize(M, send_y, inner - send_w - 8, send_h, 15)

        # answer actions just above the composer
        act_y = comp_y - GAP - 24
        bw = 72
        self.btn_insert.place(M, act_y, bw, 24)
        self.btn_replace.place(M + bw + 4, act_y, bw, 24)
        self.btn_copy.place(M + 2 * (bw + 4), act_y, 56, 24)

        # conversation / start screen
        chat_bottom = act_y - GAP
        self.chat.setPosSize(M, top, inner, max(40, chat_bottom - top), 15)
        self.welcome.setPosSize(M, top + 8, inner, 44, 15)
        y = top + 8 + 44 + GAP
        self._sug_fits = []
        for b in self.suggest:      # only as many suggestions as fit above the composer
            b.place(M, y, inner, 34)
            self._sug_fits.append(y + 34 <= chat_bottom)
            y += 34 + 6
        self._show_start(not self.transcript)

    # ---- XToolPanel / XSidebarPanel

    def getWindow(self):
        return self.cont

    def createAccessible(self, parent):
        return self.cont

    def getHeightForWidth(self, width):
        return LayoutSize(420, -1, 640)

    def getMinimalWidth(self):
        return 240

    # ---- state & display

    def _doc(self):
        return self.frame.getController().getModel()

    def refresh_context(self) -> None:
        if self.busy:
            return
        try:
            ctx = core.get_context(self._doc())
        except Exception:
            return
        names = {"text": "Writer", "spreadsheet": "Calc", "presentation": "Impress", "drawing": "Draw"}
        parts = [names.get(ctx.kind, "Document")]
        if ctx.location:
            parts.append(ctx.location.replace("slide", "Slide"))
        if ctx.has_selection:
            n = len(ctx.selection)
            parts.append(f"{n} character{'s' if n != 1 else ''} selected" if ctx.kind == "text"
                         else "selection")
        elif self.opts["sel"]:
            parts.append("nothing selected")
        self.context.getModel().Label = " · ".join(parts)
        if not self.transcript:
            kind = ctx.kind if ctx.kind in SUGGESTIONS else "text"
            what = {"text": "this document", "presentation": "this presentation",
                    "spreadsheet": "this spreadsheet", "drawing": "this drawing"}[kind]
            self.welcome.getModel().Label = f"How can I help with {what}?"
            for b, (label, _, _) in zip(self.suggest, SUGGESTIONS[kind]):
                b.set_label("  " + label)
            self._suggest_kind = kind

    def _show_start(self, on: bool) -> None:
        self.welcome.setVisible(on)
        for b, fits in zip(self.suggest, getattr(self, "_sug_fits", [True] * len(self.suggest))):
            b.show(on and fits)
        self.chat.setVisible(not on)

    def _set_answer_actions(self) -> None:
        on = bool(self.last_answer) and not self.busy
        for b in (self.btn_insert, self.btn_replace, self.btn_copy):
            b.show(on)

    def _append(self, who: str, text: str) -> None:
        block = f"{who}\n{text.strip()}"
        self.transcript += ("\n\n\n" if self.transcript else "") + block
        self.chat.setText(self.transcript)
        n = len(self.transcript)
        self.chat.setSelection(uno.createUnoStruct("com.sun.star.awt.Selection", n, n))
        self._show_start(False)

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        self.btn_send.set_label("Stop" if busy else "Send")
        self.btn_new.set_enabled(not busy)
        self._set_answer_actions()
        if busy:
            self._tick()
        else:
            self.refresh_context()

    def _tick(self) -> None:
        """Animate the 'thinking' line while busy."""
        label = "Claude is working" if self.opts["edit"] else "Claude is thinking"

        def loop():
            i = 0
            while self.busy:
                dots = "." * (i % 4)
                core.on_main_thread(self.ctx, lambda d=dots: self.busy and setattr(
                    self.context.getModel(), "Label", label + d))
                i += 1
                time.sleep(0.4)
        threading.Thread(target=loop, daemon=True).start()

    # ---- input box placeholder

    def _input_focus(self) -> None:
        if self.placeholder:
            self.placeholder = False
            self.input.setText("")
            self.input.getModel().TextColor = self.c["text"]

    def _input_blur(self) -> None:
        if not self.input.getText().strip():
            self.placeholder = True
            self.input.getModel().TextColor = self.c["muted"]
            self.input.setText(PLACEHOLDER)

    def _input_text(self) -> str:
        return "" if self.placeholder else self.input.getText().strip()

    # ---- actions

    def toggle(self, key: str) -> None:
        self.opts[key] = not self.opts[key]
        self.chips[key].set_on(self.opts[key])
        self.refresh_context()

    def _suggest_fn(self, i: int):
        def run():
            if self.busy:
                return
            label, prompt, whole = SUGGESTIONS[getattr(self, "_suggest_kind", "text")][i]
            self.send(prompt, whole_doc=whole or self.opts["doc"], shown=label)
        return run

    def new_chat(self) -> None:
        self.session_id, self.last_answer, self.transcript = None, "", ""
        self.chat.setText("")
        self._set_answer_actions()
        self._show_start(True)
        self.refresh_context()

    def send_or_stop(self) -> None:
        if self.busy:
            for p in list(self.procs):
                try:
                    p.kill()
                except Exception:
                    pass
            return
        msg = self._input_text()
        if msg:
            self.input.setText("")
            self.send(msg)

    def send(self, msg: str, whole_doc: bool | None = None, shown: str | None = None) -> None:
        cfg = core.config()
        cfg["user_installation"] = core.user_installation(self.ctx)
        ctx = core.get_context(self._doc())
        edit = self.opts["edit"]
        whole = self.opts["doc"] if whole_doc is None else whole_doc
        prompt = core.describe(ctx, self.opts["sel"], whole, int(cfg["max_doc_chars"])) + "\n\n" + msg
        system = SYSTEM + (EDIT_SYSTEM if edit else "")
        self._append("You", shown or msg)
        self._set_busy(True)

        def work():
            return core.run_claude(prompt, system, self.session_id, allow_edit=edit, cfg=cfg, procs=self.procs)

        def done(ans: core.Answer):
            if ans.session_id:
                self.session_id = ans.session_id
            if ans.error:
                self._append("⚠ Error", ans.error)
            else:
                self.last_answer = ans.text
                self._append("✻ Claude", ans.text)
            self._set_busy(False)

        core.run_async(self.ctx, work, done)

    def put(self, mode: str) -> None:
        if not self.last_answer:
            return
        try:
            ctx = core.get_context(self._doc())
            if mode == "replace" and not ctx.has_selection:
                self.context.getModel().Label = "Select something to replace first"
                return
            self.context.getModel().Label = core.apply(ctx, self.last_answer, mode)
        except Exception as e:
            self.context.getModel().Label = str(e)

    def copy(self) -> None:
        if self.last_answer:
            ui.copy_to_clipboard(self.ctx, self.last_answer)
            self.context.getModel().Label = "Copied"

    def dispose(self) -> None:
        self.busy = False
        for p in list(self.procs):
            try:
                p.kill()
            except Exception:
                pass
        if self._controller:
            try:
                self._controller[0].removeSelectionChangeListener(self._controller[1])
            except Exception:
                pass
        try:
            self.cont.dispose()
        except Exception:
            pass


class UIElement(unohelper.Base, XUIElement, XComponent):
    def __init__(self, url, frame, panel: Panel):
        self.ResourceURL = url
        self.Frame = frame
        self.Type = TOOLPANEL
        self.panel = panel

    def getRealInterface(self):
        return self.panel

    def dispose(self):
        self.panel.dispose()

    def addEventListener(self, listener):
        pass

    def removeEventListener(self, listener):
        pass


def create(uno_ctx, url: str, args) -> UIElement:
    a = {p.Name: p.Value for p in args}
    panel = Panel(uno_ctx, a["Frame"], a["ParentWindow"])
    return UIElement(url, a["Frame"], panel)
