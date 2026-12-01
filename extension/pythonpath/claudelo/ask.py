"""The "Ask Claude" command (Ctrl+Alt+J): run an instruction on the selection."""

from __future__ import annotations

from . import core, ui

PRESETS = [
    "Improve the writing",
    "Fix spelling and grammar",
    "Make it shorter",
    "Make it more formal",
    "Make it more casual",
    "Turn it into bullet points",
    "Continue writing",
    "Summarize",
    "Explain this",
    "Translate to English",
]
_history: list[str] = []  # instructions used this LibreOffice session

SYSTEM = """You are Claude, called from inside LibreOffice through the "Ask Claude" command.
The user gives an instruction about their document, usually about the selected content.

If the instruction asks you to change or produce document content (rewrite, fix, shorten,
translate, continue, turn into a list, fill cells, ...), reply with ONLY the resulting
content that should go into the document: no introduction, no explanation, no quotes,
no code fences, and no Markdown syntax (no **, #, or backticks). Keep paragraph breaks
as single newlines. For bullet points use "• " at the start of each line. For spreadsheet
cells, reply with tab-separated rows in the same shape as the selection.

If the instruction is a question about the content (explain, what does this mean, ...),
answer it concisely in plain text."""


def _modes(ctx: core.Context) -> list[tuple[str, str]]:
    out = []
    if ctx.has_selection:
        out.append(("Replace the selection", "replace"))
        out.append(("Insert after the selection" if ctx.kind != "spreadsheet" else "Insert below the selection", "after"))
    elif ctx.kind == "text":
        out.append(("Insert at the cursor", "cursor"))
    elif ctx.kind == "spreadsheet" and ctx.targets:
        out.append(("Write into the selected cells", "cursor"))
    elif ctx.kind in ("presentation", "drawing") and ctx.targets:
        out.append(("Add to the selected text box", "cursor"))
    out.append(("Just show me the answer", "show"))
    return out


def _ask_dialog(uno_ctx, frame, ctx: core.Context):
    modes = _modes(ctx)
    h = 104 + 12 * len(modes)
    d = ui.Dialog(uno_ctx, "Ask Claude", 260, h)
    what = (f"{len(ctx.selection)} characters selected" if ctx.has_selection
            else "Nothing selected")
    d.add("FixedText", "lbl", 6, 6, 248, 10, Label=f"What should Claude do?  ({what})")
    items = tuple(dict.fromkeys(_history[::-1] + PRESETS))
    d.add("ComboBox", "instr", 6, 18, 248, 14, Dropdown=True, StringItemList=items,
          LineCount=12, Text=_history[-1] if _history else "")
    d.add("FixedText", "lbl2", 6, 40, 248, 10, Label="Then:")
    y = 52
    for i, (label, _) in enumerate(modes):
        d.add("RadioButton", f"mode{i}", 12, y, 240, 10, Label=label, State=1 if i == 0 else 0)
        y += 12
    d.add("CheckBox", "wholedoc", 6, y + 6, 248, 10,
          Label="Also send the whole document as context", State=0)
    d.add("FixedText", "hint", 6, y + 20, 248, 10,
          Label="Type your own instruction or pick one. Ctrl+Alt+J opens this.", TextColor=0x808080)
    d.button("ok", "Ask Claude", 144, h - 20, 56, kind=1, default=True)
    d.button("cancel", "Cancel", 204, h - 20, 50, kind=2)

    values = {}

    def capture(result: int):
        if result != 1:
            return
        values["instr"] = d["instr"].getText().strip()
        values["mode"] = next((m for i, (_, m) in enumerate(modes) if d[f"mode{i}"].getState()), modes[-1][1])
        values["wholedoc"] = bool(d["wholedoc"].getState())

    d.run(frame, on_close=capture)
    return values if values.get("instr") else None


def ask(uno_ctx, frame) -> None:
    doc = frame.getController().getModel()
    ctx = core.get_context(doc)
    if ctx.kind not in ("text", "spreadsheet", "presentation", "drawing"):
        ui.message(uno_ctx, frame, "Claude", "Ask Claude works in Writer, Calc, Impress and Draw.")
        return
    v = _ask_dialog(uno_ctx, frame, ctx)
    if not v:
        return
    instr, mode = v["instr"], v["mode"]
    if instr in _history:
        _history.remove(instr)
    _history.append(instr)

    cfg = core.config()
    prompt = instr + "\n\n" + core.describe(ctx, True, v["wholedoc"], int(cfg["max_doc_chars"]))
    indicator = frame.createStatusIndicator()
    indicator.start("Claude is thinking…", 0)

    def done(ans: core.Answer):
        indicator.end()
        if ans.error:
            ui.message(uno_ctx, frame, "Claude", ans.error, error=True)
        elif mode == "show":
            ui.result_dialog(uno_ctx, frame, ctx, ans.text, question=instr)
        else:
            try:
                core.apply(ctx, ans.text, mode)
            except Exception as e:
                ui.message(uno_ctx, frame, "Claude", f"{e}\n\nClaude's answer:\n{ans.text}", error=True)

    core.run_async(uno_ctx, lambda: core.run_claude(prompt, SYSTEM, cfg=cfg), done)
