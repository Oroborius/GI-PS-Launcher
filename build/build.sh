#!/bin/sh
# One-file build (Linux; on Windows run the same pyinstaller line in a venv shell).
# Needs: python3 -m pip install pyinstaller pillow   (and the tk package so tkinter is bundled;
#        Pillow is optional — without it the build has no background art, plain theme only)
set -e
cd "$(dirname "$0")"
python3 -c 'import tkinter' 2>/dev/null || echo "WARNING: tkinter missing — the binary will only have the CLI/wizard"
python3 -m PyInstaller --clean --noconfirm --distpath dist --workpath work gi-ps-launcher.spec
ls -l dist
