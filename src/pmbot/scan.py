"""兼容旧入口：python -m pmbot.scan 等同于 python -m pmbot run --mode scan。"""
from __future__ import annotations

import sys

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main(["run", "--mode", "scan", *sys.argv[1:]]))
