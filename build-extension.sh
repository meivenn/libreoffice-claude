#!/bin/sh
# Package extension/ into dist/claude-libreoffice.oxt
set -e
cd "$(dirname "$0")"
mkdir -p dist
rm -f dist/claude-libreoffice.oxt
cd extension
find . -name __pycache__ -prune -o -type f -print | sed 's|^\./||' | sort |
  zip -q -X ../dist/claude-libreoffice.oxt -@
echo "built dist/claude-libreoffice.oxt"
