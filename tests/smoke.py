"""Smoke test: python tests/smoke.py <empty-dir>. Exercises every file-based tool,
the presentation design tools on .pptx and .odp, and the design tools on a deck open
in a "live" window. Uses its own hidden LibreOffice instances, profiles and ports
(worker 2013, live 2014), so it never touches your own LibreOffice."""
import faulthandler, json, os, subprocess, sys, traceback
faulthandler.dump_traceback_later(float(os.environ.get("HANG_SECS", "0")) or 1e9, exit=True)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
T = os.path.abspath(sys.argv[1]); os.makedirs(T, exist_ok=True)
os.environ.setdefault("LO_MCP_WORKER_PORT", "2013")
os.environ.setdefault("LO_MCP_LIVE_PORT", "2014")
os.environ.setdefault("LO_MCP_CACHE", os.path.join(T, "cache"))
import uno
import server as s

fails = 0
def run(label, f, *a, **k):
    global fails
    print(f"## {label} ...", flush=True)
    try:
        r = f(*a, **k); print("   ", json.dumps(r, default=str)[:600], flush=True); return r
    except Exception:
        fails += 1; traceback.print_exc(); print(flush=True)

def check(name, cond, detail=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)
    fails += 0 if cond else 1

def peek(path, fn):
    """Read something straight from the saved file through UNO. fn must return
    plain values, not UNO objects (see server._close_pending)."""
    try:
        with s._open(path) as d:
            return fn(d.doc)
    finally:
        s._close_pending()

deck, doc, xl = T + "/deck.pptx", T + "/notes.docx", T + "/data.xlsx"
run("create deck", s.create_document, deck, "# Quarterly Review\nTeam, Dec 2026\n\n# Highlights\n- Shipped v2\n  - New timer engine\n- 30% more users\nNotes: thank beta testers\n\n# Next steps\n- Hiring\n- Mobile app")
run("list", s.list_slides, deck)
run("edit", s.edit_slide, deck, slide=2, title="Highlights 2026", notes="new notes")
run("add at 2", s.add_slide, deck, title="Inserted", body="- a\n- b", position=2)
run("move 4->1", s.move_slide, deck, slide=4, to=1)
run("titles", lambda: [x["title"] for x in s.list_slides(deck)])
run("replace", s.find_replace, deck, "Hiring", "Hire 2 devs")
run("delete 1", s.delete_slide, deck, slide=1)
run("read deck", s.read_document, deck)
run("images", s.export_slide_images, deck, slides=[1, 2], width=800, out_dir=T + "/img")
run("pdf", s.convert, deck, "pdf")
run("create doc", s.create_document, doc, "# Title\nSome **bold** text.\n## Section\n- one\n- two\n1. first\n2. second")
run("read doc", s.read_document, doc)
run("odt", s.convert, doc, "odt")
run("regex replace", s.find_replace, T + "/notes.odt", "f[a-z]+st", "FIRST", regex=True)
run("create xlsx", s.create_document, xl, "item,qty,price\napple,3,1.5\npear,2,2\ntotal,=SUM(B2:B3),")
run("write", s.write_cells, xl, "D1", [["value"], ["=B2*C2"], ["=B3*C3"]])
run("write new sheet", s.write_cells, xl, "A1", [["x", 1]], sheet="Extra")
run("read sheet", s.read_sheet, xl)
run("formulas", s.read_sheet, xl, range="A1:D4", formulas=True)
run("csv", s.convert, xl, "csv")

# ---------------------------------------------------------------- design tools
from PIL import Image as PILImage, ImageDraw  # noqa: E402
pic = T + "/pic.png"
im = PILImage.new("RGB", (400, 300), (30, 120, 200))
ImageDraw.Draw(im).ellipse((100, 50, 300, 250), fill=(250, 200, 40))
im.save(pic)

CONTENT = ("# Design Test\nSubtitle here\n\n# Agenda\n- First point\n- Second point\n  - Detail\n"
           "- Third point\n\n# Pictures\n- Something")


def design_suite(path):
    ext = os.path.splitext(path)[1]
    P = f"[{ext}] "
    run(P + "create", s.create_document, path, CONTENT, overwrite=True)
    info = run(P + "info", s.get_presentation_info, path) or {}
    check(P + "info has size, masters, slides", info.get("slide_count") == 3 and info.get("masters")
          and info.get("aspect_ratio") == "16:9", info.get("aspect_ratio"))
    master1 = info["masters"][0]["name"] if info.get("masters") else "1"

    # backgrounds
    run(P + "bg solid", s.set_background, path, slides=[1], color="dark blue")
    run(P + "bg gradient", s.set_background, path, slides=2, color="#ffffff", gradient_to="steel blue", gradient_angle=90)
    run(P + "bg image", s.set_background, path, slides=[3], image=pic, image_mode="stretch")
    run(P + "master bg", s.set_background, path, master=master1, color="ivory")
    info = run(P + "info after bg", s.get_presentation_info, path) or {"slides": [{}] * 3, "masters": [{}]}
    sl = info["slides"]
    check(P + "slide 1 solid bg", sl[0].get("background") == {"color": "#00008b"}, sl[0].get("background"))
    check(P + "slide 2 gradient bg", isinstance(sl[1].get("background"), dict)
          and sl[1]["background"].get("gradient") == ["#ffffff", "#4682b4"], sl[1].get("background"))
    check(P + "slide 3 image bg", isinstance(sl[2].get("background"), dict) and "image" in sl[2]["background"],
          sl[2].get("background"))
    check(P + "master bg", info["masters"][0].get("background") == {"color": "#fffff0"},
          info["masters"][0].get("background"))
    run(P + "bg back to master", s.set_background, path, slides=[3], use_master=True)
    bg3 = s.get_presentation_info(path)["slides"][2]["background"]
    check(P + "slide 3 uses master bg", bg3 == "from master", bg3)
    run(P + "bg image again", s.set_background, path, slides=[3], image=pic)

    # layouts & masters
    run(P + "layout", s.set_layout, path, slides=[3], layout="two_content")
    lay = peek(path, lambda d: d.getDrawPages().getByIndex(2).Layout)
    check(P + "layout two_content", lay == s.LAYOUTS["two_content"], lay)
    run(P + "apply master", s.set_layout, path, slides="all", master=1)

    # shapes
    run(P + "add rect", s.add_shape, path, slide=2, kind="rectangle", x=2, y="60%", width=6, height=2.5,
        fill="orange", line_color="none", text="Box", name="Box1")
    run(P + "add ellipse", s.add_shape, path, slide=2, kind="ellipse", x="70%", y="55%", width=4,
        fill="#2e8b57", line_color="black", line_width=2)
    run(P + "add text", s.add_shape, path, slide=2, kind="text", x=10, y=12, width=12,
        text="Hello world\nsecond line", size=20, color="red", bold=True, name="Note")
    run(P + "add line", s.add_shape, path, slide=2, kind="line", x=1, y=14.5, width=26, height=0,
        line_color="gray", line_width=3, arrow="end")
    run(P + "add image", s.add_shape, path, slide=3, kind="image", image=pic, x="5%", y="5%", width=8)
    shapes = (run(P + "list shapes", s.list_shapes, path, slide=2) or {}).get("shapes", [])
    by = {x["name"]: x for x in shapes}
    box = by.get("Box1", {})
    check(P + "rect placed", box.get("x") == 2.0 and box.get("width") == 6.0
          and abs(box.get("y", 0) - 9.45) < 0.02 and box.get("fill") == {"color": "#ffa500"}, box)
    check(P + "rect text", box.get("text") == "Box", box.get("text"))
    ell = next((x for x in shapes if x["type"] == "ellipse"), {})
    check(P + "ellipse fill/line", ell.get("fill") == {"color": "#2e8b57"} and ell.get("line", "").startswith("#000000")
          and ell.get("width") == ell.get("height") == 4.0, ell)
    note = by.get("Note", {})
    tf = note.get("text_format", {})
    check(P + "text box formatted", tf.get("size") == 20 and tf.get("color") == "#ff0000" and tf.get("bold"), tf)
    line = next((x for x in shapes if x["type"] == "line"), {})
    check(P + "line endpoints", line.get("from") == [1.0, 14.5] and line.get("to") == [27.0, 14.5], line)
    img = (run(P + "list shapes 3", s.list_shapes, path, slide=3) or {}).get("shapes", [])
    pic_shape = next((x for x in img if x["type"] == "image"), {})
    check(P + "image keeps aspect", pic_shape.get("width") == 8.0 and pic_shape.get("height") == 6.0, pic_shape)

    run(P + "edit shape", s.edit_shape, path, slide=2, shape="Box1", x=3, y=3, width=8, rotation=30,
        fill="purple", line_color="yellow", line_width=4, z_order="back")
    shapes = (run(P + "list after edit", s.list_shapes, path, slide=2) or {}).get("shapes", [])
    box = next((x for x in shapes if x["name"] == "Box1"), {})
    check(P + "moved/resized/rotated", box.get("x") == 3.0 and box.get("y") == 3.0 and box.get("width") == 8.0
          and abs(box.get("rotation", 0) - 30) < 0.1, box)
    check(P + "restyled", box.get("fill") == {"color": "#800080"} and box.get("line", "").startswith("#ffff00"), box)
    check(P + "sent to back", box.get("shape") == 1, box.get("shape"))
    run(P + "gradient fill", s.edit_shape, path, slide=2, shape="Box1", fill="white", gradient_to="red", transparency=20)
    box = next((x for x in (s.list_shapes(path, slide=2)["shapes"]) if x["name"] == "Box1"), {})
    check(P + "shape gradient", isinstance(box.get("fill"), dict) and box["fill"].get("gradient") == ["#ffffff", "#ff0000"]
          and box["fill"].get("transparency") == 20, box.get("fill"))

    # text formatting
    run(P + "format title", s.format_text, path, slide=2, shape="title", font="DejaVu Serif", size=40,
        italic=True, color="teal", align="center")
    run(P + "format body numbers", s.format_text, path, slide=2, shape="body", paragraphs=[1, 2],
        bullets="number", line_spacing=1.5)
    run(P + "format match", s.format_text, path, slide=2, shape="Note", match="world", underline=True, color="blue")
    run(P + "valign", s.format_text, path, slide=2, shape="Box1", vertical_align="bottom", bullets="bullet")

    def read_text(d):
        page = d.getDrawPages().getByIndex(1)
        title = s._find_shape(page, s.T_TITLE)
        c = title.getText().createTextCursor(); c.gotoEnd(False); c.goLeft(1, True)
        body = s._find_shape(page, s.T_BODY)
        paras = s._paragraphs(body)
        p1 = paras[0]
        rules = {x.Name: x.Value for x in p1.NumberingRules.getByIndex(max(0, p1.NumberingLevel))}
        note = next(sh for sh in s._shapes(page) if sh.Name == "Note")
        rng = s._text_ranges(note, None, "world")[0]
        box = next(sh for sh in s._shapes(page) if sh.Name == "Box1")
        return {"font": c.CharFontName, "size": c.CharHeight, "italic": c.CharPosture.value,
                "color": c.CharColor, "align": s._paragraphs(title)[0].ParaAdjust,
                "num_type": rules.get("NumberingType"), "num_on": p1.NumberingIsNumber,
                "spacing": p1.ParaLineSpacing.Height, "match_ul": rng.CharUnderline,
                "match_color": rng.CharColor, "valign": box.TextVerticalAdjust.value}
    t = run(P + "read text back", peek, path, read_text) or {}
    check(P + "title font/size/italic/colour/align",
          t.get("font") == "DejaVu Serif" and t.get("size") == 40 and t.get("italic") == "ITALIC"
          and t.get("color") == 0x008080 and t.get("align") == 3, t)
    check(P + "body numbered + spacing", t.get("num_on") and t.get("num_type") == 4 and t.get("spacing") == 150, t)
    check(P + "match formatted", t.get("match_ul") == 1 and t.get("match_color") == 0x0000FF, t)
    check(P + "vertical align", t.get("valign") == "BOTTOM", t.get("valign"))

    # transitions, notes, duplicate, hidden
    run(P + "transition", s.set_transition, path, slides="all", effect="push", direction="left",
        duration=1.5, advance_after=5)
    run(P + "transition 3", s.set_transition, path, slides=[3], effect="fade", advance_after=0, hidden=True)
    tr = (s.get_presentation_info(path) or {}).get("slides", [])
    check(P + "transition push", tr and tr[0]["transition"] == {"effect": "push", "duration": 1.5, "advance_after": 5},
          tr and tr[0]["transition"])
    check(P + "transition fade, hidden", tr and tr[2]["transition"].get("effect") == "fade"
          and "advance_after" not in tr[2]["transition"] and tr[2].get("hidden"), tr and tr[2])
    run(P + "notes", s.edit_slide, path, slide=2, notes="Speaker notes here")
    check(P + "notes read back", s.list_slides(path)[1]["notes"] == "Speaker notes here")

    # theme-wide
    run(P + "titles dark blue", s.format_all_text, path, role="title", color="dark blue", font="DejaVu Sans")
    def titles(d):
        out = []
        pages = d.getDrawPages()
        for i in range(pages.getCount()):
            sh = s._find_shape(pages.getByIndex(i), s.T_TITLE)
            if sh is not None and sh.getString():
                c = sh.getText().createTextCursor(); c.gotoStart(False); c.goRight(1, True)
                out.append((c.CharColor, c.CharFontName))
        m = d.getMasterPages().getByIndex(0)
        st = d.getStyleFamilies().getByName(m.Name).getByName("title")
        return out, (st.CharColor, st.CharFontName)
    shp, sty = run(P + "read titles", peek, path, titles) or ([], None)
    check(P + "every title dark blue", shp and all(c == (0x00008B, "DejaVu Sans") for c in shp), shp)
    check(P + "master title style dark blue", sty == (0x00008B, "DejaVu Sans"), sty)
    run(P + "body size", s.format_all_text, path, role="body", size=24)
    sizes = peek(path, lambda d: [round(p.createEnumeration().nextElement().CharHeight, 1) for p in
                                  s._paragraphs(s._find_shape(d.getDrawPages().getByIndex(1), s.T_BODY))])
    check(P + "body size keeps levels", sizes[0] == 24 and sizes[2] < 24, sizes)

    run(P + "duplicate", s.duplicate_slide, path, slide=2)
    sl = s.list_slides(path)
    check(P + "duplicated", len(sl) == 4 and sl[2]["title"] == sl[1]["title"], [x["title"] for x in sl])
    run(P + "delete shape", s.delete_shape, path, slide=3, shape="Note")
    check(P + "shape deleted", "Note" not in [x["name"] for x in s.list_shapes(path, slide=3)["shapes"]])

    # master page shape + size
    run(P + "logo on master", s.add_shape, path, master=1, kind="rectangle", x="90%", y="2%",
        width=1.5, height=1.5, fill="crimson", name="Logo")
    check(P + "master shape", "Logo" in [x["name"] for x in s.list_shapes(path, master=1)["shapes"]])
    before = next(x for x in s.list_shapes(path, slide=2)["shapes"] if x["name"] == "Box1")
    run(P + "size 4:3", s.set_slide_size, path, size="4:3")
    info = s.get_presentation_info(path)
    check(P + "slide size 4:3", info["aspect_ratio"] == "4:3" and info["slide_height_cm"] == 21.0,
          (info["slide_width_cm"], info["slide_height_cm"]))
    after = next(x for x in s.list_shapes(path, slide=2)["shapes"] if x["name"] == "Box1")
    check(P + "content scaled", abs(after["y"] - before["y"] * 21 / 15.75) < 0.05, (before["y"], after["y"]))
    run(P + "size 16:9", s.set_slide_size, path, size="16:9")
    run(P + "render", s.export_slide_images, path, width=960, out_dir=T + f"/render-{ext[1:]}")
    run(P + "errors are clear", lambda: s.edit_shape(path, slide=2, shape="Nope", x=1))


for ext in (".pptx", ".odp"):
    design_suite(T + "/design" + ext)
fails -= 2  # the two deliberate "errors are clear" calls

# ---------------------------------------------------------------- live window (path omitted)
prof = uno.systemPathToFileUrl(T + "/live-profile")
live = subprocess.Popen(["soffice", f"-env:UserInstallation={prof}", "--headless", "--norestore", "--nologo",
                         f"--accept=socket,host=127.0.0.1,port={s.LIVE_PORT};urp;StarOffice.ComponentContext"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    desk, ctx = s._connect(s.LIVE_PORT, timeout=60)
    ldoc = desk.loadComponentFromURL("private:factory/simpress", "_blank", 0, ())
    run("live: add slide", s.add_slide, title="Live slide", body="- one\n- two")
    run("live: background", s.set_background, slides="all", color="lavender")
    check("live: background set", ldoc.getDrawPages().getByIndex(1).Background.FillColor == 0xE6E6FA)
    ldoc.getCurrentController().setCurrentPage(ldoc.getDrawPages().getByIndex(1))
    cur = run("live: list current slide", s.list_shapes) or {}
    check("live: current slide used", cur.get("page") == "slide 2", cur.get("page"))
    run("live: add shape", s.add_shape, kind="star", fill="gold", x="80%", y="70%", width=3)
    n2 = ldoc.getDrawPages().getByIndex(1).getCount()
    check("live: shape on current slide", n2 == 3, n2)
    run("live: titles", s.format_all_text, role="title", color="red")
    run("live: info", s.get_presentation_info)
    check("live: still unsaved", ldoc.isModified() and not ldoc.getURL())
    act = run("live: active document", s.get_active_document) or {}
    check("live: active is the deck", act.get("type") == "presentation" and act.get("path") is None, act)
    ldoc.getCurrentController().select(ldoc.getDrawPages().getByIndex(1).getByIndex(2))
    sel = run("live: selection", s.get_selection) or {}
    check("live: selection seen", bool(sel), sel)
    saved = T + "/live-saved.odp"
    run("live: save as", s.save_active, saved)
    check("live: saved to disk", os.path.exists(saved) and ldoc.getURL().endswith("live-saved.odp"))
    run("live: save again", s.save_active)
    opened = run("live: open file", s.open_file, doc) or {}
    check("live: file opened in window", (opened.get("path") or "").endswith("notes.docx"), opened)
finally:
    try:
        desk.terminate()
    except Exception:
        pass
    try:
        live.wait(timeout=10)
    except Exception:
        live.kill()

print("FAILURES:", fails, flush=True)
