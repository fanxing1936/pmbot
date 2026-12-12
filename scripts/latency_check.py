"""在 VPS 上可以直接运行：python scripts/latency_check.py（只依赖 httpx）。"""
import runpy
from pathlib import Path

runpy.run_path(str(Path(__file__).resolve().parents[1] / "src" / "pmbot" / "latency.py"), run_name="__main__")
