#!/usr/bin/env python3
"""Entry point shim: implementation lives in src/localbridge/.

Kept at the repo root so existing run commands keep working:
    python localbridge_git_lite.py --config bridge.json --bind <tailnet-ip> --port 8765 --allow <source-ip>
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from localbridge.git_lite import *  # noqa: F401,F403
from localbridge.git_lite import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
