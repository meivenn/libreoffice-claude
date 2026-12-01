#!/bin/sh
# Package extension/ into dist/claude-libreoffice.oxt.
# Records this repo's location so the chat panel's edit mode finds run.sh.
set -e
cd "$(dirname "$0")"
REPO="$(pwd)"
mkdir -p dist
rm -f dist/claude-libreoffice.oxt
printf '{"mcp_server": "%s/run.sh"}\n' "$REPO" > extension/pythonpath/claudelo/build_info.json
cd extension
find . -name __pycache__ -prune -o -type f -print | sed 's|^\./||' | sort |
  zip -q -X ../dist/claude-libreoffice.oxt -@
echo "built dist/claude-libreoffice.oxt"
