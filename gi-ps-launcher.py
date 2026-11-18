#!/usr/bin/env python3
"""GI-PS-Launcher — Genshin Impact private-server launcher (GUI + CLI). Python 3.13+, stdlib only.
No arguments: GUI (tkinter) or the text wizard. `gi-ps-launcher.py -h` for the CLI."""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # works under python -I too

from gipsl.cli import main

if __name__ == "__main__":
    sys.exit(main())
