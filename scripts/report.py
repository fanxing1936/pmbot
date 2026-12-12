"""兼容旧用法：等同于 python -m pmbot report。"""
import sys

from pmbot.cli import main

raise SystemExit(main(["report", *sys.argv[1:]]))
