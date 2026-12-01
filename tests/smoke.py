"""Smoke test: python tests/smoke.py <empty-dir>. Exercises every file-based tool."""
import faulthandler, json, os, sys, traceback
faulthandler.dump_traceback_later(float(os.environ.get("HANG_SECS", "0")) or 1e9, exit=True)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import server as s

T = os.path.abspath(sys.argv[1]); os.makedirs(T, exist_ok=True)
fails = 0
def run(name, f, *a, **k):
    global fails
    print(f"## {name} ...", flush=True)
    try:
        r = f(*a, **k); print("   ", json.dumps(r, default=str)[:600], flush=True); return r
    except Exception:
        fails += 1; traceback.print_exc(); print(flush=True)

deck, doc, xl = T + "/deck.pptx", T + "/notes.docx", T + "/data.xlsx"
run("create deck", s.create_document, deck, "# Quarterly Review\nTeam, Dec 2026\n\n# Highlights\n- Shipped v2\n  - New timer engine\n- 30% more users\nNotes: thank beta testers\n\n# Next steps\n- Hiring\n- Mobile app")
run("list", s.list_slides, deck)
run("edit", s.edit_slide, deck, 2, title="Highlights 2026", notes="new notes")
run("add at 2", s.add_slide, deck, title="Inserted", body="- a\n- b", position=2)
run("move 4->1", s.move_slide, deck, 4, 1)
run("titles", lambda: [x["title"] for x in s.list_slides(deck)])
run("replace", s.find_replace, deck, "Hiring", "Hire 2 devs")
run("delete 1", s.delete_slide, deck, 1)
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
print("FAILURES:", fails, flush=True)
