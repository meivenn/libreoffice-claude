"""Tool metadata checks, no LibreOffice needed: python tests/annotations_test.py
Every tool declares all four behaviour hints, the read-only ones match the tools the
chat window runs without asking, and the approver only sends its token to 127.0.0.1."""
import asyncio, os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "extension", "pythonpath"))
sys.path.insert(0, os.path.join(HERE, ".."))
import server
from claudelo import approver, core

fails = 0
def check(name, cond, detail=""):
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)
    fails += 0 if cond else 1

HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
tools = {t.name: t.annotations.model_dump(by_alias=True) if t.annotations else {}
         for t in asyncio.run(server.mcp.list_tools())}
check("tools registered", len(tools) >= 30, len(tools))
bad = [n for n, a in tools.items() if not all(isinstance(a.get(h), bool) for h in HINTS)]
check("every tool has all four hints", not bad, bad)
check("no tool is open-world", not any(a["openWorldHint"] for a in tools.values()))
check("read-only tools are never destructive",
      not [n for n, a in tools.items() if a["readOnlyHint"] and a["destructiveHint"]])
read_only = {n for n, a in tools.items() if a["readOnlyHint"]}
check("chat window's no-ask tools are exactly the read-only ones", read_only == set(core.READ_ONLY_TOOLS),
      read_only ^ set(core.READ_ONLY_TOOLS))
for name in ("delete_slide", "delete_shape", "find_replace", "save_active", "write_cells", "convert"):
    check(f"{name} is destructive", tools[name]["destructiveHint"])
for name in ("add_slide", "duplicate_slide", "add_shape"):
    check(f"{name} is additive", not tools[name]["destructiveHint"] and not tools[name]["idempotentHint"])

try:
    server.tool(server.ToolAnnotations(readOnlyHint=True))
    check("tool() refuses incomplete hints", False)
except TypeError:
    check("tool() refuses incomplete hints", True)

for url in ("https://evil.example/", "http://10.0.0.5:8000/", "http://127.0.0.1.evil.example/"):
    os.environ["CLAUDELO_URL"], os.environ["CLAUDELO_TOKEN"] = url, "secret"
    r = approver.ask({"tool_name": "x", "input": {}})
    check(f"approver won't send the token to {url}", r["behavior"] == "deny" and "127.0.0.1" in r["message"], r)

print("FAILURES:", fails, flush=True)
sys.exit(1 if fails else 0)
