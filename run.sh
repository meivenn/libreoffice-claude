#!/bin/sh
# Start the LibreOffice MCP server, (re)building its Python env if needed.
# Setup output goes to stderr: stdout is the MCP channel.
cd "$(dirname "$0")" || exit 1
if ! .venv/bin/python -c 'import mcp, uno' 2>/dev/null; then
  { uv venv --system-site-packages --clear --python /usr/bin/python3 -q .venv &&
    uv pip install --python .venv/bin/python -q "mcp>=2.3,<3"; } >&2 || exit 1
fi
exec .venv/bin/python server.py
