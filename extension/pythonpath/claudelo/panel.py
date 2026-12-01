"""The Claude chat panel in LibreOffice's sidebar (Ctrl+Shift+Alt+J).

One panel per document window, each with its own Claude conversation
(continued with `claude -p --resume`)."""

from __future__ import annotations

import uno
import unohelper
from com.sun.star.awt import XActionListener, XKeyListener, XWindowListener
from com.sun.star.awt.Key import RETURN
from com.sun.star.awt.KeyModifier import MOD1
from com.sun.star.lang import XComponent
from com.sun.star.ui import LayoutSize, XSidebarPanel, XToolPanel, XUIElement
from com.sun.star.ui.UIElementType import TOOLPANEL

from . import core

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

PAD = 6
ROW = 26


class _Action(unohelper.Base, XActionListener):
    def __init__(self, fn):
        self.fn = fn

    def actionPerformed(self, ev):
        try:
            self.fn()
        except Exception as e:
            core.log(f"panel action: {e!r}")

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


class Panel(unohelper.Base, XToolPanel, XSidebarPanel):
    def __init__(self, uno_ctx, frame, parent):
        self.ctx, self.frame, self.parent = uno_ctx, frame, parent
        self.session_id: str | None = None
        self.last_answer = ""
        self.transcript = ""
        self.procs: list = []
        self.busy = False
        smgr = uno_ctx.ServiceManager
        tk = smgr.createInstanceWithContext("com.sun.star.awt.Toolkit", uno_ctx)
        self.cont = smgr.createInstanceWithContext("com.sun.star.awt.UnoControlContainer", uno_ctx)
        self.cont.setModel(smgr.createInstanceWithContext("com.sun.star.awt.UnoControlContainerModel", uno_ctx))
        self.cont.createPeer(tk, parent)
        self._keep = []  # listeners must stay referenced

        self.status = self._add("FixedText", "status", Label="Ask about your document")
        self.btn_new = self._button("new", "New chat", self.new_chat)
        self.chat = self._add("Edit", "chat", MultiLine=True, ReadOnly=True, VScroll=True,
                              Text="")
        self.chk_sel = self._add("CheckBox", "sel", Label="Send my selection", State=1)
        self.chk_doc = self._add("CheckBox", "doc", Label="Send the whole document", State=0)
        self.chk_edit = self._add("CheckBox", "edit", Label="Let Claude edit the document", State=0)
        self.input = self._add("Edit", "input", MultiLine=True, VScroll=True, Text="")
        self.btn_insert = self._button("insert", "Insert", lambda: self.put("cursor"))
        self.btn_replace = self._button("replace", "Replace", lambda: self.put("replace"))
        self.btn_send = self._button("send", "Send", self.send_or_stop)
        k = _Keys(lambda: None if self.busy else self.send_or_stop())  # Ctrl+Enter never stops
        self._keep.append(k)
        self.input.addKeyListener(k)
        for c in (self.btn_insert, self.btn_replace):
            c.setEnable(False)
        self.input.getModel().HelpText = "Ctrl+Enter sends"
        self.chk_edit.getModel().HelpText = ("Claude gets tools to change this document directly. "
                                             "LibreOffice opens a local control port for it.")

        rs = _Resize(self.layout)
        self._keep.append(rs)
        parent.addWindowListener(rs)
        r = parent.getPosSize()
        self.layout(r.Width, r.Height)
        self.cont.setVisible(True)

    # ---- building

    def _add(self, kind, name, **props):
        smgr = self.ctx.ServiceManager
        model = smgr.createInstanceWithContext(f"com.sun.star.awt.UnoControl{kind}Model", self.ctx)
        for k, v in props.items():
            setattr(model, k, v)
        ctrl = smgr.createInstanceWithContext(f"com.sun.star.awt.UnoControl{kind}", self.ctx)
        ctrl.setModel(model)
        self.cont.addControl(name, ctrl)
        return ctrl

    def _button(self, name, label, fn):
        b = self._add("Button", name, Label=label)
        a = _Action(fn)
        self._keep.append(a)
        b.addActionListener(a)
        return b

    def layout(self, w: int, h: int) -> None:
        w, h = max(w, 200), max(h, 300)
        self.cont.setPosSize(0, 0, w, h, 15)
        inner = w - 2 * PAD
        y = PAD
        self.btn_new.setPosSize(w - PAD - 80, y, 80, ROW, 15)
        self.status.setPosSize(PAD, y + 5, inner - 86, ROW - 5, 15)
        y += ROW + PAD
        bottom = PAD + ROW + PAD + 80 + PAD + 3 * 20 + PAD
        self.chat.setPosSize(PAD, y, inner, max(60, h - y - bottom), 15)
        y = h - bottom + PAD
        for c in (self.chk_sel, self.chk_doc, self.chk_edit):
            c.setPosSize(PAD, y, inner, 20, 15)
            y += 20
        y += PAD
        self.input.setPosSize(PAD, y, inner, 80, 15)
        y += 80 + PAD
        bw = (inner - 2 * PAD) // 3
        self.btn_insert.setPosSize(PAD, y, bw, ROW, 15)
        self.btn_replace.setPosSize(PAD + bw + PAD, y, bw, ROW, 15)
        self.btn_send.setPosSize(w - PAD - bw, y, bw, ROW, 15)

    # ---- XToolPanel / XSidebarPanel

    def getWindow(self):
        return self.cont

    def createAccessible(self, parent):
        return self.cont

    def getHeightForWidth(self, width):
        return LayoutSize(360, -1, 520)

    def getMinimalWidth(self):
        return 220

    # ---- behaviour

    def _doc(self):
        return self.frame.getController().getModel()

    def _append(self, who: str, text: str) -> None:
        self.transcript += ("\n\n" if self.transcript else "") + f"{who}:\n{text.strip()}"
        self.chat.setText(self.transcript)
        n = len(self.transcript)
        self.chat.setSelection(uno.createUnoStruct("com.sun.star.awt.Selection", n, n))

    def _set_busy(self, busy: bool, status: str = "") -> None:
        self.busy = busy
        self.btn_send.getModel().Label = "Stop" if busy else "Send"
        self.btn_new.setEnable(not busy)
        has = bool(self.last_answer) and not busy
        self.btn_insert.setEnable(has)
        self.btn_replace.setEnable(has)
        self.status.getModel().Label = status

    def new_chat(self) -> None:
        self.session_id, self.last_answer, self.transcript = None, "", ""
        self.chat.setText("")
        self._set_busy(False, "New conversation")

    def send_or_stop(self) -> None:
        if self.busy:
            for p in list(self.procs):
                try:
                    p.kill()
                except Exception:
                    pass
            return
        msg = self.input.getText().strip()
        if not msg:
            return
        cfg = core.config()
        cfg["user_installation"] = core.user_installation(self.ctx)
        ctx = core.get_context(self._doc())
        sel, whole, edit = (bool(self.chk_sel.getState()), bool(self.chk_doc.getState()),
                            bool(self.chk_edit.getState()))
        prompt = core.describe(ctx, sel, whole, int(cfg["max_doc_chars"])) + "\n\n" + msg
        system = SYSTEM + (EDIT_SYSTEM if edit else "")
        self.input.setText("")
        self._append("You", msg)
        self._set_busy(True, "Claude is working…" if edit else "Claude is thinking…")

        def work():
            return core.run_claude(prompt, system, self.session_id, allow_edit=edit, cfg=cfg, procs=self.procs)

        def done(ans: core.Answer):
            if ans.session_id:
                self.session_id = ans.session_id
            if ans.error:
                self._append("Error", ans.error)
                self._set_busy(False, "")
            else:
                self.last_answer = ans.text
                self._append("Claude", ans.text)
                self._set_busy(False, "")

        core.run_async(self.ctx, work, done)

    def put(self, mode: str) -> None:
        if not self.last_answer:
            return
        try:
            ctx = core.get_context(self._doc())
            if mode == "replace" and not ctx.has_selection:
                self.status.getModel().Label = "Select something to replace first"
                return
            self.status.getModel().Label = core.apply(ctx, self.last_answer, mode)
        except Exception as e:
            self.status.getModel().Label = str(e)

    def dispose(self) -> None:
        for p in list(self.procs):
            try:
                p.kill()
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
