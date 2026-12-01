"""Test the extension against a throwaway LibreOffice:
   python tests/ext_test.py <profile-dir> [--no-claude]
Installs dist/claude-libreoffice.oxt into that profile, starts a headless
office on port 2005, and drives the extension's own code over the bridge."""
import os, subprocess, sys, time, traceback
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "extension", "pythonpath"))
sys.path.insert(0, os.path.join(HERE, ".."))
import uno
import server  # reuse _connect/_props
from claudelo import core

profile = os.path.abspath(sys.argv[1]); use_claude = "--no-claude" not in sys.argv
purl = uno.systemPathToFileUrl(profile)
oxt = os.path.join(HERE, "..", "dist", "claude-libreoffice.oxt")
r = subprocess.run(["unopkg", "add", "--force", "-s", f"-env:UserInstallation={purl}", oxt], capture_output=True, text=True)
print("unopkg:", r.returncode, r.stderr.strip()[-300:])
office = subprocess.Popen(["soffice", f"-env:UserInstallation={purl}", "--headless", "--norestore",
    "--accept=socket,host=127.0.0.1,port=2005;urp;StarOffice.ComponentContext"],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
fails = 0
def check(name, cond, detail=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)
    fails += 0 if cond else 1
try:
    desk, ctx = server._connect(2005, timeout=60)
    smgr = ctx.ServiceManager
    check("handler service loads", smgr.createInstanceWithContext("local.claudelo.Handler", ctx) is not None)

    # --- Writer
    doc = desk.loadComponentFromURL("private:factory/swriter", "_blank", 0, ())
    text = doc.getText()
    core._insert_text(text, text.createTextCursor(), "Intro paragraph.\nme and him goes to the shop yesterday.\nLast paragraph.")
    para2 = text.createEnumeration(); para2.nextElement(); p2 = para2.nextElement()
    doc.getCurrentController().select(p2)
    c = core.get_context(doc)
    check("writer selection read", c.selection == "me and him goes to the shop yesterday.", repr(c.selection))
    frame = doc.getCurrentController().getFrame()
    tr = smgr.createInstanceWithContext("com.sun.star.util.URLTransformer", ctx)
    u = uno.createUnoStruct("com.sun.star.util.URL"); u.Complete = "claudelo:ask"
    _, u = tr.parseStrict(u)
    u2 = uno.createUnoStruct("com.sun.star.util.URL"); u2.Complete = "claudelonope:ask"; _, u2 = tr.parseStrict(u2)
    h = smgr.createInstanceWithContext("local.claudelo.Handler", ctx); h.initialize((frame,))
    check("handler accepts claudelo: only", h.queryDispatch(u, "", 0) is not None and h.queryDispatch(u2, "", 0) is None)
    cp = smgr.createInstanceWithContext("com.sun.star.configuration.ConfigurationProvider", ctx)
    def cfg(path):
        return cp.createInstanceWithArguments("com.sun.star.configuration.ConfigurationAccess", server._props(nodepath=path))
    check("protocol registered", tuple(cfg("/org.openoffice.Office.ProtocolHandler/HandlerSet/local.claudelo.Handler").Protocols) == ("claudelo:*",))
    check("menu registered", cfg("/org.openoffice.Office.Addons/AddonUI/OfficeMenuBar").hasByName("local.claudelo.menu"))
    check("shortcut registered", cfg("/org.openoffice.Office.Accelerators/PrimaryKeys/Global").hasByName("J_MOD1_MOD2"))

    core.apply(c, "Line one\nLine two", "replace")
    en = text.createEnumeration(); paras = []
    while en.hasMoreElements(): paras.append(en.nextElement().getString())
    check("replace keeps paragraphs", paras == ["Intro paragraph.", "Line one", "Line two", "Last paragraph."], repr(paras))
    doc.getUndoManager().undo()
    check("one undo restores", text.getString().split("\n")[1] == "me and him goes to the shop yesterday.", repr(text.getString()))
    c = core.get_context(doc)
    core.apply(c, "Added.", "after")
    check("insert after", "yesterday.\nAdded.\nLast" in text.getString(), repr(text.getString()))
    doc.getUndoManager().undo()

    if use_claude:
        en = text.createEnumeration(); en.nextElement(); p2 = en.nextElement()
        doc.getCurrentController().select(p2)
        c = core.get_context(doc)
        from claudelo import ask
        prompt = "Fix spelling and grammar\n\n" + core.describe(c, True, False, 5000)
        t0 = time.time(); ans = core.run_claude(prompt, ask.SYSTEM); dt = time.time() - t0
        check("claude answered", not ans.error and ans.text, f"{dt:.1f}s: {ans.error or ans.text!r}")
        if ans.text:
            core.apply(c, ans.text, "replace")
            check("answer applied", "yesterday" in text.getString() and "me and him goes" not in text.getString(), repr(text.getString()))
        # follow-up in the same session (used by the sidebar)
        a2 = core.run_claude("What did I just ask you to do? One short sentence.", "Be brief.", session_id=ans.session_id)
        check("resume session remembers", not a2.error and ("grammar" in a2.text.lower() or "spell" in a2.text.lower()), a2.error or a2.text)

    server.LIVE_PORT = 2005
    check("MCP read_active_document (unsaved doc)", "Intro paragraph." in server.read_active_document())
    server.insert_text("TAIL ONE\nTAIL TWO", at="end")
    en = text.createEnumeration(); paras = []
    while en.hasMoreElements(): paras.append(en.nextElement().getString())
    check("MCP insert_text at end", paras[-2:] == ["TAIL ONE", "TAIL TWO"], repr(paras))
    doc.getUndoManager().undo(); doc.getUndoManager().undo(); doc.getUndoManager().undo()
    check("profile detected", core.user_installation(ctx) == purl, f"{core.user_installation(ctx)} vs {purl}")
    if use_claude:
        # edit mode: Claude changes the open document itself through the MCP server
        from claudelo import panel
        cfg = core.config(); cfg["live_port"] = 2005; cfg["user_installation"] = purl
        cfg["mcp_server"] = os.path.join(HERE, "..", "run.sh")
        t0 = time.time()
        a3 = core.run_claude("Use the libreoffice tools to add a new final paragraph to my open document that says exactly: EDITED BY CLAUDE",
                             panel.SYSTEM + panel.EDIT_SYSTEM, allow_edit=True, cfg=cfg)
        check("edit mode changed the document", "EDITED BY CLAUDE" in text.getString(),
              f"{time.time()-t0:.1f}s: {a3.error or a3.text!r}")

    # async helper delivers on LibreOffice's main thread
    got = []
    core.run_async(ctx, lambda: 42, got.append)
    for _ in range(50):
        if got: break
        time.sleep(0.1)
    check("run_async callback", got == [42], repr(got))
    doc.close(True)

    # --- Calc
    doc = desk.loadComponentFromURL("private:factory/scalc", "_blank", 0, ())
    sh = doc.getSheets().getByIndex(0)
    for i, (a, b) in enumerate([("apple", 3), ("pear", 5)]):
        sh.getCellByPosition(0, i).setString(a); sh.getCellByPosition(1, i).setValue(b)
    doc.getCurrentController().select(sh.getCellRangeByName("A1:B2"))
    c = core.get_context(doc)
    check("calc selection as TSV", c.selection == "apple\t3\npear\t5", repr(c.selection))
    core.apply(c, "Apple\t30\nPear\t=B1+20", "replace")
    check("calc write back", (sh.getCellByPosition(0, 0).getString(), sh.getCellByPosition(1, 0).getValue(),
                              sh.getCellByPosition(1, 1).getValue()) == ("Apple", 30.0, 50.0))
    core.apply(c, "total\t=SUM(B1:B2)", "after")
    check("calc insert below", sh.getCellByPosition(1, 2).getValue() == 80.0)
    check("calc doc text", "Apple\t30" in core.document_text(doc, 1000))
    doc.close(True)

    # --- Impress
    doc = desk.loadComponentFromURL("private:factory/simpress", "_blank", 0, ())
    page = doc.getDrawPages().getByIndex(0)
    title = next(page.getByIndex(i) for i in range(page.getCount()) if page.getByIndex(i).getShapeType().endswith("TitleTextShape"))
    title.setString("Old title")
    doc.getCurrentController().select(title)
    c = core.get_context(doc)
    check("impress shape selection", c.selection == "Old title" and c.location == "slide 1", f"{c.selection!r} {c.location}")
    core.apply(c, "New title", "replace")
    check("impress replace", title.getString() == "New title")
    check("describe", "Impress presentation" in core.describe(c, True, True, 1000))
    doc.close(True)
except Exception:
    fails += 1; traceback.print_exc()
finally:
    try: desk.terminate()
    except Exception: pass
    try: office.wait(10)
    except Exception: office.kill()
print("FAILURES:", fails)
