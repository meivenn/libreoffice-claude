"""Test the chat window's server against a hidden LibreOffice:
   python tests/chat_test.py <profile-dir> [--no-claude] [--serve]
--serve keeps it running and prints the chat URL (for looking at the page)."""
import json, os, subprocess, sys, time, traceback, urllib.request, urllib.error
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "extension", "pythonpath"))
sys.path.insert(0, os.path.join(HERE, ".."))
import uno
import server
from claudelo import chatserver, core

profile = os.path.abspath(sys.argv[1]); purl = uno.systemPathToFileUrl(profile)
use_claude = "--no-claude" not in sys.argv; serve = "--serve" in sys.argv
office = subprocess.Popen(["soffice", f"-env:UserInstallation={purl}", "--headless", "--norestore",
    "--accept=socket,host=127.0.0.1,port=2008;urp;StarOffice.ComponentContext"],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
fails = 0
def check(name, cond, detail=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)
    fails += 0 if cond else 1

def req(srv, path, body=None, token=True, host=None, raw=False):
    h = {"Content-Type": "application/json"}
    if token: h["X-Token"] = srv.token
    if host: h["Host"] = host
    r = urllib.request.Request(f"http://127.0.0.1:{srv.port}{path}", data=None if body is None else json.dumps(body).encode(),
                               headers=h, method="GET" if body is None else "POST")
    try:
        with urllib.request.urlopen(r, timeout=300) as resp:
            data = resp.read(); return resp.status, (data if raw else (json.loads(data) if data[:1] in (b"{", b"[") else data))
    except urllib.error.HTTPError as e:
        return e.code, e.read()

try:
    desk, ctx = server._connect(2008, timeout=60)
    doc = desk.loadComponentFromURL("private:factory/swriter", "_blank", 0, ())
    t = doc.getText()
    core._insert_text(t, t.createTextCursor(), "Status report\nme and him goes to the shop yesterday.\nEnd.")
    en = t.createEnumeration(); en.nextElement(); p2 = en.nextElement()
    doc.getCurrentController().select(p2)

    srv = chatserver.ChatServer(ctx)
    # security
    check("page needs the token", req(srv, "/", token=False)[0] == 403)
    check("page loads with token", req(srv, f"/?t={srv.token}", token=False, raw=True)[0] == 200)
    check("api needs the token", req(srv, "/api/state", token=False)[0] == 403)
    check("foreign Host header rejected", req(srv, "/api/state", host="evil.example:80")[0] == 403)
    check("POST needs the token", req(srv, "/api/new", {}, token=False)[0] == 403)
    check("assets served", req(srv, "/assets/chat.js", token=False, raw=True)[0] == 200)
    check("no path escape", req(srv, "/assets/..%2F..%2Fpythonpath%2Fclaudelo%2Fcore.py", token=False, raw=True)[0] == 404)
    check("logo served", req(srv, "/logo", token=False, raw=True)[1][:4] == b"\x89PNG")
    code, st = req(srv, "/api/state")
    check("state shows document", code == 200 and st["doc"]["kind"] == "text" and "selected" in st["doc"]["line"], st)
    check("default look", st["look"]["name"] == "Claude")
    # with no personal settings: the bundled animated thinking icon, no extra CSS motion
    import tempfile
    empty = os.path.join(tempfile.mkdtemp(), "config.json")
    with open(empty, "w") as f:
        f.write("{}")
    real_cfg, core.CONFIG_PATH = core.CONFIG_PATH, empty
    with open(os.path.join(HERE, "..", "extension", "icons", "thinking.svg"), "rb") as f:
        check("default thinking icon", req(srv, "/logo?state=thinking", token=False, raw=True)[1] == f.read())
    check("default thinking animation none", req(srv, "/api/state")[1]["look"]["thinking_animation"] == "none")
    check("default logo unchanged", req(srv, "/logo", token=False, raw=True)[1][:4] == b"\x89PNG")
    core.CONFIG_PATH = real_cfg
    # apply
    code, r = req(srv, "/api/apply", {"text": "**He and I** went to the shop yesterday.", "mode": "replace"})
    check("apply replace (markdown stripped)", code == 200 and t.getString().split("\n")[1] == "He and I went to the shop yesterday.", t.getString())
    doc.getUndoManager().undo()
    if use_claude:
        en = t.createEnumeration(); en.nextElement(); p2 = en.nextElement(); doc.getCurrentController().select(p2)
        code, raw = req(srv, "/api/send", {"message": "Fix the grammar of my selection. Reply with only the text.",
                                           "options": {"selection": True}}, raw=True)
        events = [json.loads(l[6:]) for l in raw.decode().split("\n\n") if l.startswith("data: ")]
        kinds = [e["type"] for e in events]
        check("streams deltas then done", code == 200 and "delta" in kinds and kinds[-1] == "done", kinds[:8])
        final = events[-1].get("text", "")
        check("answer text", "yesterday" in final.lower(), final)
        check("deltas add up", "".join(e["text"] for e in events if e["type"] == "delta").strip() == final.strip())
        code, raw = req(srv, "/api/send", {"message": "What did I ask you a moment ago? One sentence.", "options": {"selection": False}}, raw=True)
        last = [json.loads(l[6:]) for l in raw.decode().split("\n\n") if l.startswith("data: ")][-1]
        check("conversation continues", "grammar" in last.get("text", "").lower(), last)
        req(srv, "/api/new", {})
        check("new chat clears session", srv.state.session_id is None)
    # personal look comes from the user's config file (here a temporary one)
    import tempfile
    tmp = tempfile.mkdtemp()
    logo = os.path.join(tmp, "mylogo.png")
    with open(os.path.join(HERE, "..", "extension", "icons", "claude.png"), "rb") as f, open(logo, "wb") as g:
        g.write(f.read())
    cfgfile = os.path.join(tmp, "config.json")
    with open(cfgfile, "w") as f:
        json.dump({"window": {"name": "My Assistant", "logo": logo, "theme": "light",
                              "colors": {"accent": "#123456"}, "font": "Inter"}}, f)
    real_cfg, core.CONFIG_PATH = core.CONFIG_PATH, cfgfile
    code, st = req(srv, "/api/state")
    check("custom look from config", st["look"]["name"] == "My Assistant" and st["look"]["colors"] == {"accent": "#123456"}
          and st["look"]["theme"] == "light" and st["look"]["font"] == "Inter", st["look"])
    with open(logo, "rb") as f:
        mine = f.read()
    check("custom logo served", req(srv, "/logo", token=False, raw=True)[1] == mine)
    check("thinking logo falls back to logo", req(srv, "/logo?state=thinking", token=False, raw=True)[1] == mine)
    check("own logo pulses while thinking", st["look"]["thinking_animation"] == "pulse")
    # an animated "thinking" logo (a plain test GIF) and an animation style
    from PIL import Image, ImageDraw
    gif = os.path.join(tmp, "thinking.gif")
    frames = []
    for i in range(8):
        im = Image.new("RGB", (64, 64), "white")
        ImageDraw.Draw(im).pieslice((8, 8, 56, 56), i * 45, i * 45 + 90, fill="#888")
        frames.append(im)
    frames[0].save(gif, save_all=True, append_images=frames[1:], duration=90, loop=0)
    with open(cfgfile, "w") as f:
        json.dump({"window": {"logo": logo, "logo_thinking": gif, "thinking_animation": "spin"}}, f)
    with open(gif, "rb") as f:
        anim = f.read()
    code, raw = req(srv, "/logo?state=thinking", token=False, raw=True)
    check("thinking logo served", raw == anim)
    check("normal logo unchanged", req(srv, "/logo", token=False, raw=True)[1] == mine)
    check("thinking animation in look", req(srv, "/api/state")[1]["look"]["thinking_animation"] == "spin")
    core.CONFIG_PATH = real_cfg
    if serve:
        print("CHAT_URL", srv.url, flush=True)
        while True: time.sleep(3600)
except KeyboardInterrupt:
    pass
except Exception:
    fails += 1; traceback.print_exc()
finally:
    try: desk.terminate()
    except Exception: pass
    try: office.wait(10)
    except Exception: office.kill()
print("FAILURES:", fails)
