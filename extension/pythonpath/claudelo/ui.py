"""Small UNO dialog helpers shared by the Ask Claude command and the sidebar."""

from __future__ import annotations

from typing import Any, Callable

import uno
import unohelper
from com.sun.star.awt import XActionListener
from com.sun.star.datatransfer import DataFlavor, XTransferable

from . import core


def toolkit(uno_ctx):
    return uno_ctx.ServiceManager.createInstanceWithContext("com.sun.star.awt.Toolkit", uno_ctx)


def message(uno_ctx, frame, title: str, text: str, error: bool = False) -> None:
    kind = uno.Enum("com.sun.star.awt.MessageBoxType", "ERRORBOX" if error else "INFOBOX")
    parent = frame.getContainerWindow() if frame is not None else None
    box = toolkit(uno_ctx).createMessageBox(parent, kind, 1, title, text)
    box.execute()
    box.dispose()


class _Listener(unohelper.Base, XActionListener):
    def __init__(self, fn: Callable[[], None]):
        self.fn = fn

    def actionPerformed(self, ev) -> None:
        try:
            self.fn()
        except Exception as e:
            core.log(f"action: {e!r}")

    def disposing(self, ev) -> None:
        pass


class Dialog:
    """A dialog laid out in LibreOffice 'app font' units."""

    def __init__(self, uno_ctx, title: str, width: int, height: int):
        self.ctx = uno_ctx
        smgr = uno_ctx.ServiceManager
        self.model = smgr.createInstanceWithContext("com.sun.star.awt.UnoControlDialogModel", uno_ctx)
        self.model.Width, self.model.Height, self.model.Title = width, height, title
        self.dlg = smgr.createInstanceWithContext("com.sun.star.awt.UnoControlDialog", uno_ctx)
        self.dlg.setModel(self.model)
        self.result: Any = None
        self._listeners: list = []  # (control name, listener), attached once peers exist

    def add(self, kind: str, name: str, x: int, y: int, w: int, h: int, **props):
        m = self.model.createInstance(f"com.sun.star.awt.UnoControl{kind}Model")
        m.PositionX, m.PositionY, m.Width, m.Height = x, y, w, h
        for k, v in props.items():
            setattr(m, k, v)
        self.model.insertByName(name, m)
        return m

    def button(self, name: str, label: str, x: int, y: int, w: int, fn: Callable[[], None] | None = None,
               default: bool = False, kind: int = 0):
        """kind: 0 = runs fn, 1 = OK, 2 = Cancel."""
        self.add("Button", name, x, y, w, 14, Label=label, DefaultButton=default, PushButtonType=kind)
        if fn is not None:
            self._listeners.append((name, _Listener(fn)))

    def __getitem__(self, name: str):
        return self.dlg.getControl(name)

    def close(self, result: Any = None) -> None:
        self.result = result
        self.dlg.endExecute()

    def run(self, frame=None, on_close: Callable[[int], None] | None = None) -> int:
        """Show modally. on_close(result) runs before the controls are disposed,
        so it can read their values."""
        parent = frame.getContainerWindow() if frame is not None else None
        self.dlg.createPeer(toolkit(self.ctx), parent)
        for name, lst in self._listeners:
            self.dlg.getControl(name).addActionListener(lst)
        try:
            r = self.dlg.execute()
            if on_close is not None:
                on_close(r)
            return r
        finally:
            self.dlg.dispose()


class _Text(unohelper.Base, XTransferable):
    def __init__(self, text: str):
        self.text = text
        self.flavor = DataFlavor()
        self.flavor.MimeType = "text/plain;charset=utf-16"
        self.flavor.HumanPresentableName = "Unicode text"
        self.flavor.DataType = uno.getTypeByName("string")

    def getTransferData(self, flavor):
        return self.text

    def getTransferDataFlavors(self):
        return (self.flavor,)

    def isDataFlavorSupported(self, flavor) -> bool:
        return flavor.MimeType.startswith("text/plain")


def copy_to_clipboard(uno_ctx, text: str) -> None:
    cb = uno_ctx.ServiceManager.createInstanceWithContext(
        "com.sun.star.datatransfer.clipboard.SystemClipboard", uno_ctx)
    cb.setContents(_Text(text), None)


def result_dialog(uno_ctx, frame, ctx: core.Context, text: str, question: str = "") -> None:
    """Show Claude's answer with buttons to put it in the document."""
    d = Dialog(uno_ctx, "Claude", 320, 220)
    if question:
        d.add("FixedText", "q", 6, 4, 308, 10, Label=question[:200])
    d.add("Edit", "answer", 6, 16, 308, 178, Text=text, MultiLine=True, ReadOnly=True,
          VScroll=True, HardLineBreaks=False)

    def do(mode: str):
        try:
            core.apply(ctx, text, mode)
            d.close(mode)
        except Exception as e:
            message(uno_ctx, frame, "Claude", str(e), error=True)

    x = 6
    can_insert = ctx.kind == "text" or bool(ctx.targets)
    if ctx.has_selection:
        d.button("replace", "Replace selection", x, 200, 80, lambda: do("replace")); x += 84
    if can_insert:
        label = "Insert after selection" if ctx.has_selection else "Insert at cursor"
        mode = "after" if ctx.has_selection else "cursor"
        d.button("insert", label, x, 200, 86, lambda: do(mode)); x += 90
    d.button("copy", "Copy", x, 200, 50, lambda: copy_to_clipboard(uno_ctx, text))
    d.button("closeb", "Close", 264, 200, 50, kind=2, default=True)
    d.run(frame)
