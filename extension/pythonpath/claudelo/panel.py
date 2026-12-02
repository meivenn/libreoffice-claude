"""The Claude chat panel in LibreOffice's sidebar (Ctrl+Shift+Alt+J).

One panel per document window, each with its own Claude conversation
(continued with `claude -p --resume`). Drawn with plain UNO AWT controls,
styled to follow LibreOffice's light or dark theme.

Like the chat window, Claude changes the document itself. A mode menu picks
what it may do: ask before each change (a permission card appears above the
message box), edit automatically, or only chat."""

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

from . import approvals, chatserver, core, ui

EXTENSION_ID = "io.github.meivenn.libreoffice-claude"

SYSTEM = """You are Claude, in a chat panel inside LibreOffice. A message may start with a
[LibreOffice ...] block describing the user's current document and selection; use it as
context. The panel shows plain text, so don't use Markdown symbols (no **, #, backticks or
tables); use plain lines and "• " for bullets. Be concise."""

# Suggestions on the start screen: (label, prompt, send whole document?)
SUGGESTIONS = {
    "text": [
        ("Improve the selected text", "Improve the writing of my selection.", False),
        ("Fix spelling and grammar", "Fix the spelling and grammar of my selection.", False),
        ("Summarize this document", "Summarize this document in a few bullet points.", True),
        ("Suggest a better title", "Suggest three better titles for this document.", True),
    ],
    "presentation": [
        ("Tighten this slide's wording", "Rewrite the selected text to be shorter and punchier.", False),
        ("Give the deck a fresh look", "Give this presentation a cleaner, more modern design: background, "
         "title and text styles. Keep the content as it is.", True),
        ("Write speaker notes for this slide", "Write short speaker notes for the current slide.", True),
        ("Summarize the deck", "Summarize this presentation in a few bullet points.", True),
    ],
    "spreadsheet": [
        ("Explain the selected cells", "Explain what the selected cells show.", False),
        ("Help me write a formula", "Help me write a formula for the selected cells. Ask me what I need if it's unclear.", False),
        ("Summarize this sheet", "Summarize what this sheet contains and any notable patterns.", True),
        ("Spot problems in the data", "Look for problems or inconsistencies in this sheet's data.", True),
    ],
}
SUGGESTIONS["drawing"] = SUGGESTIONS["presentation"]

MODES = {"ask": ("Ask before edits", "Claude asks you before it changes your document"),
         "auto": ("Edit automatically", "Claude changes your document without asking"),
         "chat": ("Chat only", "Claude answers here but can't change your document")}
MODE_ORDER = ("ask", "auto", "chat")
_last_mode: str | None = None    # new panels start in the mode last picked

# Warm palettes in the spirit of the chat window (not Anthropic's official branding).
DARK = dict(bg=0x262624, surface=0x30302E, surface_hover=0x3A3A37, border=0x45443F,
            text=0xECEAE2, muted=0x9C998F, accent=0xD97757, accent_hover=0xE58B6C,
            on_accent=0xFFFFFF, chip_on=0x4A3A33, code=0x1F1E1D)
LIGHT = dict(bg=0xFAF9F5, surface=0xF0EEE6, surface_hover=0xE6E3D9, border=0xDAD7CC,
             text=0x3D3929, muted=0x7A776C, accent=0xC96442, accent_hover=0xB5573A,
             on_accent=0xFFFFFF, chip_on=0xF3DED4, code=0xEAE7DD)

M = 12          # outer margin
GAP = 8
PLACEHOLDER = "Ask Claude…   (Ctrl+Enter sends)"
MIDDLE = uno.Enum("com.sun.star.style.VerticalAlignment", "MIDDLE")


def _font(height: float = 10, bold: bool = False, name: str = ""):
    f = uno.createUnoStruct("com.sun.star.awt.FontDescriptor")
    f.Height = height
    f.Weight = 150.0 if bold else 100.0
    if name:
        f.Name = name
    return f


def _luma(c: int) -> float:
    return (0.299 * ((c >> 16) & 255) + 0.587 * ((c >> 8) & 255) + 0.114 * (c & 255)) / 255


class _Mouse(unohelper.Base, XMouseListener):
    def __init__(self, press, enter=None, leave=None, on_release=False):
        self.press, self.enter, self.leave, self.on_release = press, enter, leave, on_release

    def mousePressed(self, ev):
        if ev.Buttons == 1 and not self.on_release:
            self.press()

    def mouseReleased(self, ev):
        if ev.Buttons == 1 and self.on_release:
            self.press()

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
                 align: int = 1, font=None, tip: str = "", on_release: bool = False):
        self.panel, self.fn, self.kind, self.enabled, self.on = panel, fn, kind, True, False
        self.ctrl = panel._add("FixedText", name, Label=label, Align=align, NoLabel=True,
                               VerticalAlign=MIDDLE, FontDescriptor=font or _font(9.5), Border=0,
                               HelpText=tip)
        m = _Mouse(self._click, lambda: self._paint(True), lambda: self._paint(False), on_release)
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
            "mode": (c["surface_hover"] if hover else c["bg"], c["accent"] if self.on else c["muted"]),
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
        self.notes: list[str] = []      # what happened to permission requests this turn
        self.procs: list = []
        self.busy = False
        self.placeholder = True
        self.opts = {"sel": True, "doc": False}
        default = (core.config().get("window") or {}).get("edit_mode", "ask")
        self.mode = _last_mode or (default if default in MODES else "ask")
        self.always: set[str] = set()
        self.pending: dict | None = None
        self._keep: list = []      # listeners must stay referenced
        self._controller = None
        self._size = (0, 0)
        self.c = self._palette()
        self.approval = approvals.register(self._on_permission)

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
        self.btn_new = FlatButton(self, "new", "＋ New chat", self.new_chat, font=_font(9),
                                  tip="Start a new conversation")

        # start screen
        self.welcome = self._add("FixedText", "welcome", Label="", MultiLine=True,
                                 FontDescriptor=_font(13), TextColor=c["text"], BackgroundColor=c["bg"], Border=0)
        self.suggest = [FlatButton(self, f"sug{i}", "", self._suggest_fn(i), kind="suggest", align=0)
                        for i in range(4)]

        # conversation
        self.chat = self._add("Edit", "chat", MultiLine=True, ReadOnly=True, VScroll=True, Border=0,
                              BackgroundColor=c["bg"], TextColor=c["text"], FontDescriptor=_font(10),
                              Text="")
        self.btn_copy = FlatButton(self, "copy", "Copy answer", self.copy, font=_font(9),
                                   tip="Copy Claude's last answer")

        # permission card (shown while Claude waits for an OK)
        self.perm_bar = self._add("FixedText", "perm_bar", Label="", BackgroundColor=c["accent"], Border=0)
        self.perm_title = self._add("FixedText", "perm_title", Label="", MultiLine=True,
                                    FontDescriptor=_font(9.5, True), TextColor=c["text"],
                                    BackgroundColor=c["surface"], Border=0, VerticalAlign=MIDDLE)
        self.perm_detail = self._add("Edit", "perm_detail", MultiLine=True, ReadOnly=True, VScroll=False,
                                     Border=0, BackgroundColor=c["code"], TextColor=c["text"],
                                     FontDescriptor=_font(9, name="Monospace"), Text="")
        self.btn_allow = FlatButton(self, "allow", "Allow", lambda: self.answer("allow"), kind="accent",
                                    font=_font(9.5, True))
        self.btn_always = FlatButton(self, "always", "Always allow", lambda: self.answer("always"),
                                     kind="suggest", font=_font(9))
        self.btn_deny = FlatButton(self, "deny", "Deny", lambda: self.answer("deny"), kind="suggest",
                                   font=_font(9))

        # composer
        self.chips = {
            "sel": FlatButton(self, "chip_sel", "Selection", lambda: self.toggle("sel"), kind="chip",
                              font=_font(8.5), tip="Send what you've selected"),
            "doc": FlatButton(self, "chip_doc", "Whole doc", lambda: self.toggle("doc"), kind="chip",
                              font=_font(8.5), tip="Send the whole document's text"),
        }
        self.input = self._add("Edit", "input", MultiLine=True, VScroll=False, Border=0,
                               BackgroundColor=c["surface"], TextColor=c["muted"],
                               FontDescriptor=_font(10), Text=PLACEHOLDER,
                               HelpText="Ctrl+Enter sends")
        # opens on release: a menu opened on press closes again when the button is let go
        self.btn_mode = FlatButton(self, "mode", "", self.open_mode_menu, kind="mode", align=0,
                                   font=_font(9), tip="What Claude may do with your document",
                                   on_release=True)
        self.btn_send = FlatButton(self, "send", "Send", self.send_or_stop, kind="accent", font=_font(9.5, True))

        for key, ch in self.chips.items():
            ch.set_on(self.opts[key])
        self._show_mode()
        k = _Keys(lambda: None if self.busy else self.send_or_stop())
        f = _Focus(self._input_focus, self._input_blur)
        self._keep += [k, f]
        self.input.addKeyListener(k)
        self.input.addFocusListener(f)

        rs = _Resize(self.layout)
        self._keep.append(rs)
        parent.addWindowListener(rs)
        self._watch_selection()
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

    def _relayout(self) -> None:
        if self._size[0]:
            self.layout(*self._size)

    def layout(self, w: int, h: int) -> None:
        self._size = (w, h)
        w, h = max(w, 220), max(h, 360)
        self.cont.setPosSize(0, 0, w, h, 15)
        inner = w - 2 * M

        # header
        self.icon.setPosSize(M, M + 2, 22, 22, 15)
        new_w = 84
        self.title.setPosSize(M + 30, M, max(40, inner - 30 - new_w - 4), 22, 15)
        self.btn_new.place(w - M - new_w, M, new_w, 22)
        self.context.setPosSize(M + 30, M + 22, inner - 30, 16, 15)
        top = M + 22 + 16 + GAP
        self.rule.setPosSize(0, top, w, 1, 15)
        top += 1 + GAP

        # composer (bottom up): mode menu + Send, the message box, then the pills
        row_h, input_h, chip_h = 30, 72, 22
        send_w = 64
        bottom_y = h - M - row_h
        self.btn_send.place(M + inner - send_w, bottom_y, send_w, row_h)
        self.btn_mode.place(M, bottom_y, inner - send_w - 8, row_h)
        input_y = bottom_y - 6 - input_h
        self.input.setPosSize(M, input_y, inner, input_h, 15)
        chip_y = input_y - 6 - chip_h
        chip_w = min(92, (inner - 6) // 2)
        self.chips["sel"].place(M, chip_y, chip_w, chip_h)
        self.chips["doc"].place(M + chip_w + 6, chip_y, chip_w, chip_h)
        y = chip_y - GAP

        # permission card, above the composer
        card = self.pending is not None
        for ctl in (self.perm_bar, self.perm_title, self.perm_detail):
            ctl.setVisible(card)
        for b in (self.btn_allow, self.btn_always, self.btn_deny):
            b.show(card)
        if card:
            btn_h = 28
            y -= btn_h
            allow_w, deny_w = 64, 56
            always_w = max(60, min(210, inner - allow_w - deny_w - 12))
            label = self.pending["always"]
            self.btn_always.set_label(label if len(label) * 7 + 12 <= always_w else "Always allow")
            self.btn_allow.place(M, y, allow_w, btn_h)
            self.btn_always.place(M + allow_w + 6, y, always_w, btn_h)
            self.btn_deny.place(M + allow_w + 6 + always_w + 6, y, deny_w, btn_h)
            y -= 6
            detail = self.pending.get("detail") or ""
            lines = sum(1 + len(line) // max(20, (inner - 12) // 8) for line in detail.split("\n")) if detail else 0
            det_h = 12 + 17 * min(lines, 6) if detail else 0
            self.perm_detail.setVisible(bool(detail))
            if detail:
                y -= det_h
                self.perm_detail.setPosSize(M + 3, y, inner - 3, det_h, 15)
            text = self.perm_title.getModel().Label
            title_lines = 1 + len(text) // max(16, (inner - 16) // 8)
            title_h = 12 + 18 * min(title_lines, 3)
            y -= title_h
            self.perm_title.setPosSize(M + 3, y, inner - 3, title_h, 15)
            self.perm_bar.setPosSize(M, y, 3, title_h + det_h, 15)
            y -= GAP

        # copy button just above that
        show_copy = bool(self.last_answer) and not self.busy and not card
        self.btn_copy.show(show_copy)
        if show_copy:
            y -= 22
            self.btn_copy.place(M + inner - 100, y, 100, 22)
            y -= 4

        # conversation / start screen
        chat_bottom = y
        self.chat.setPosSize(M, top, inner, max(40, chat_bottom - top), 15)
        self.welcome.setPosSize(M, top + 8, inner, 44, 15)
        sy = top + 8 + 44 + GAP
        self._sug_fits = []
        for b in self.suggest:      # only as many suggestions as fit above the composer
            b.place(M, sy, inner, 34)
            self._sug_fits.append(sy + 34 <= chat_bottom)
            sy += 34 + 6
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
                b.set_label("   " + label)
            self._suggest_kind = kind

    def _show_start(self, on: bool) -> None:
        self.welcome.setVisible(on)
        for b, fits in zip(self.suggest, getattr(self, "_sug_fits", [True] * len(self.suggest))):
            b.show(on and fits)
        self.chat.setVisible(not on)

    def _append(self, who: str, text: str) -> None:
        block = f"{who.upper()}\n{text.strip()}"
        self.transcript += ("\n\n\n" if self.transcript else "") + block
        self.chat.setText(self.transcript)
        n = len(self.transcript)
        self.chat.setSelection(uno.createUnoStruct("com.sun.star.awt.Selection", n, n))
        self._show_start(False)

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        self.btn_send.set_label("Stop" if busy else "Send")
        self.btn_new.set_enabled(not busy)
        self._relayout()
        if busy:
            self._tick()
        else:
            self.refresh_context()

    def _tick(self) -> None:
        """Animate the status line while busy."""
        def loop():
            i = 0
            while self.busy:
                label = ("Waiting for your OK" if self.pending else
                         "Claude is working" if self.mode != "chat" else "Claude is thinking")
                dots = "." * (i % 4)
                core.on_main_thread(self.ctx, lambda t=label + dots: self.busy and setattr(
                    self.context.getModel(), "Label", t))
                i += 1
                time.sleep(0.4)
        threading.Thread(target=loop, daemon=True).start()

    # ---- mode menu

    def _show_mode(self) -> None:
        label, desc = MODES[self.mode]
        glyph = {"ask": "◇", "auto": "⚡", "chat": "○"}[self.mode]
        self.btn_mode.set_label(f"  {glyph}  {label}  ▾")
        self.btn_mode.set_on(self.mode == "auto")
        self.btn_mode.ctrl.getModel().HelpText = desc + ". Click to change."

    def set_mode(self, mode: str) -> None:
        global _last_mode
        if mode in MODES:
            self.mode = _last_mode = mode
            self._show_mode()

    def open_mode_menu(self) -> None:
        # after the click has been handled, so the menu doesn't see this click's events
        core.on_main_thread(self.ctx, self.choose_mode)

    def choose_mode(self) -> None:
        """Native popup menu with the three modes, opening upwards."""
        try:
            smgr = self.ctx.ServiceManager
            menu = smgr.createInstanceWithContext("com.sun.star.awt.PopupMenu", self.ctx)
            radio = uno.getConstantByName("com.sun.star.awt.MenuItemStyle.RADIOCHECK")
            for i, key in enumerate(MODE_ORDER, 1):
                menu.insertItem(i, MODES[key][0], radio, i - 1)
                menu.setTipHelpText(i, MODES[key][1])
                menu.checkItem(i, key == self.mode)
            r = self.btn_mode.ctrl.getPosSize()
            rect = uno.createUnoStruct("com.sun.star.awt.Rectangle", r.X, r.Y, r.Width, r.Height)
            up = uno.getConstantByName("com.sun.star.awt.PopupMenuDirection.EXECUTE_UP")
            picked = menu.execute(self.cont.getPeer(), rect, up)
            if picked:
                self.set_mode(MODE_ORDER[picked - 1])
        except Exception as e:
            core.log(f"mode menu: {e!r}")
            self.set_mode(MODE_ORDER[(MODE_ORDER.index(self.mode) + 1) % len(MODE_ORDER)])

    # ---- permission requests (from approver.py via approvals.py)

    def _on_permission(self, body: dict) -> dict:
        """Runs on a server thread: ask the user and wait for the answer."""
        name = str(body.get("tool_name") or "")
        short = name.rsplit("__", 1)[-1]
        args = body.get("input") if isinstance(body.get("input"), dict) else {}
        deny = {"behavior": "deny", "message": "The user did not allow this change."}
        if self.mode == "auto" or short in self.always:
            return {"behavior": "allow"}
        if self.mode != "ask" or not self.busy:
            return deny
        title, detail = chatserver.describe_tool(short, args)
        p = {"event": threading.Event(), "decision": "deny", "tool": short, "title": title, "detail": detail,
             "always": chatserver.ALWAYS_LABELS.get(short, "Always allow this")}
        core.on_main_thread(self.ctx, lambda: self._show_card(p))
        p["event"].wait(float(core.config().get("timeout", 600)))
        core.on_main_thread(self.ctx, lambda: self._hide_card(p))
        return {"behavior": "allow"} if p["decision"] == "allow" else deny

    def _show_card(self, p: dict) -> None:
        if p["event"].is_set():
            return
        self.pending = p
        self.perm_title.getModel().Label = "  Claude wants to: " + p["title"]
        lines = (p["detail"] or "").split("\n")
        shown = lines[:6] + (["…"] if len(lines) > 6 else [])
        self.perm_detail.setText("\n".join(" " + line for line in shown))
        self._relayout()

    def _hide_card(self, p: dict) -> None:
        mark = "✓ Allowed" if p["decision"] == "allow" else "✕ Not allowed"
        self.notes.append(f"{mark}: {p['title']}")
        if self.pending is p:
            self.pending = None
        self._relayout()

    def answer(self, decision: str) -> None:
        p = self.pending
        if not p:
            return
        if decision == "always":
            self.always.add(p["tool"])
        p["decision"] = "allow" if decision in ("allow", "always") else "deny"
        p["event"].set()
        self.pending = None
        self._relayout()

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
        if self.busy:
            return
        self.session_id, self.last_answer, self.transcript = None, "", ""
        self.always.clear()
        self.chat.setText("")
        self._relayout()
        self.refresh_context()

    def send_or_stop(self) -> None:
        if self.busy:
            if self.pending:
                self.answer("deny")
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

    def system_prompt(self) -> str:
        if self.mode == "chat":
            return SYSTEM + chatserver.CHAT_ONLY_SYSTEM
        return SYSTEM + chatserver.EDIT_SYSTEM + (chatserver.ASK_SYSTEM if self.mode == "ask" else "")

    def send(self, msg: str, whole_doc: bool | None = None, shown: str | None = None) -> None:
        cfg = core.config()
        cfg["user_installation"] = core.user_installation(self.ctx)
        ctx = core.get_context(self._doc())
        mode = self.mode
        edit = mode != "chat"
        whole = self.opts["doc"] if whole_doc is None else whole_doc
        prompt = core.describe(ctx, self.opts["sel"], whole, int(cfg["max_doc_chars"])) + "\n\n" + msg
        system = self.system_prompt()
        approval = self.approval if mode == "ask" else None
        self.notes = []
        self._append("You", shown or msg)
        self._set_busy(True)

        def work():
            return core.run_claude(prompt, system, self.session_id, allow_edit=edit, cfg=cfg,
                                   procs=self.procs, approval=approval)

        def done(ans: core.Answer):
            if ans.session_id:
                self.session_id = ans.session_id
            notes = "\n".join(self.notes)
            if ans.error:
                self._append("Error", "\n".join(x for x in (notes, ans.error) if x))
            else:
                self.last_answer = core.md_to_plain(ans.text)
                self._append("Claude", "\n".join(x for x in (notes, "" if not notes else "", self.last_answer)
                                                 if x is not None).replace("\n\n\n", "\n\n"))
            self.notes = []
            self._set_busy(False)

        core.run_async(self.ctx, work, done)

    def copy(self) -> None:
        if self.last_answer:
            ui.copy_to_clipboard(self.ctx, self.last_answer)
            self.context.getModel().Label = "Copied"

    def dispose(self) -> None:
        self.busy = False
        if self.pending:
            self.pending["event"].set()
        approvals.unregister(self.approval[1])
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
