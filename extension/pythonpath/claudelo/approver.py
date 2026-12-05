#!/usr/bin/env python3
"""Tiny MCP server (stdio, standard library only) that Claude Code calls through
--permission-prompt-tool before it uses a tool that isn't pre-approved.

It forwards the request to the chat window's server (CLAUDELO_URL, with the
per-session CLAUDELO_TOKEN), which shows Allow / Deny to the user and answers
once they choose. Any failure means "deny"."""

import json
import os
import sys
import urllib.parse
import urllib.request

TOOL = {
    "name": "approve",
    "description": "Internal: asks the user in the chat window whether a tool may run. Do not call it yourself.",
    "inputSchema": {
        "type": "object",
        "properties": {"tool_name": {"type": "string"}, "input": {"type": "object"},
                       "tool_use_id": {"type": "string"}},
        "required": ["tool_name", "input"],
    },
}


def ask(args: dict) -> dict:
    deny = {"behavior": "deny", "message": "The user did not allow this."}
    url, token = os.environ.get("CLAUDELO_URL"), os.environ.get("CLAUDELO_TOKEN", "")
    if not url:
        return deny
    # The token only ever goes to the chat window's own server on this machine
    # (approvals.py binds 127.0.0.1); refuse to send it anywhere else.
    u = urllib.parse.urlsplit(url)
    if u.scheme != "http" or u.hostname not in ("127.0.0.1", "localhost"):
        return {"behavior": "deny", "message": "Approval server is not on 127.0.0.1; refusing to send the token."}
    req = urllib.request.Request(url, data=json.dumps(args).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=3600) as r:
            d = json.loads(r.read())
    except Exception as e:
        return {"behavior": "deny", "message": f"Could not ask the user ({e})."}
    if d.get("behavior") == "allow":
        return {"behavior": "allow", "updatedInput": args.get("input") or {}}
    return {"behavior": "deny", "message": d.get("message") or deny["message"]}


def reply(msg_id, result=None, error=None):
    out = {"jsonrpc": "2.0", "id": msg_id}
    out.update({"error": error} if error else {"result": result})
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        method, msg_id = msg.get("method"), msg.get("id")
        if msg_id is None:  # notification
            continue
        if method == "initialize":
            reply(msg_id, {"protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2025-06-18"),
                           "capabilities": {"tools": {}},
                           "serverInfo": {"name": "claudelo-approver", "version": "1.0"}})
        elif method == "tools/list":
            reply(msg_id, {"tools": [TOOL]})
        elif method == "tools/call":
            params = msg.get("params") or {}
            if params.get("name") != "approve":
                reply(msg_id, error={"code": -32602, "message": "unknown tool"})
                continue
            decision = ask(params.get("arguments") or {})
            reply(msg_id, {"content": [{"type": "text", "text": json.dumps(decision)}]})
        elif method == "ping":
            reply(msg_id, {})
        else:
            reply(msg_id, error={"code": -32601, "message": "method not found"})


if __name__ == "__main__":
    main()
