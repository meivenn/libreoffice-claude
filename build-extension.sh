#!/bin/sh
# Package extension/ into dist/claude-libreoffice.oxt.
# Records this repo's location so the chat panel's edit mode finds run.sh.
# --release leaves that out (for builds made elsewhere, e.g. CI): the extension
# then uses ~/libreoffice-mcp/run.sh or mcp_server from its config file.
set -e
cd "$(dirname "$0")"
REPO="$(pwd)"
mkdir -p dist
rm -f dist/claude-libreoffice.oxt
INFO=extension/pythonpath/claudelo/build_info.json
if [ "$1" = "--release" ]; then
  rm -f "$INFO"
else
  printf '{"mcp_server": "%s/run.sh"}\n' "$REPO" > "$INFO"
fi
mkdir -p extension/registration
cp LICENSE extension/registration/license.txt
cd extension
find . -name __pycache__ -prune -o -type f -print | sed 's|^\./||' | sort |
  zip -q -X ../dist/claude-libreoffice.oxt -@
echo "built dist/claude-libreoffice.oxt"
