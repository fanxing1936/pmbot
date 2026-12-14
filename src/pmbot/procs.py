"""后台运行管理：运行锁（防止同时跑两个引擎）、后台启动、状态查询。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from .config import ROOT


def lock_path() -> Path:
    return ROOT / "data" / "run.lock"


def log_path() -> Path:
    return ROOT / "scan.log"


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259     # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def running() -> dict | None:
    """正在运行的引擎信息（pid、模式、启动时间），没有则 None。"""
    p = lock_path()
    try:
        info = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return info if pid_alive(int(info.get("pid", 0))) else None


class RunLock:
    """同一个数据目录只允许一个引擎在跑，否则两个引擎会对同一个账本重复下单。"""

    def __init__(self, mode: str, **extra):
        self.mode = mode
        self.extra = extra
        self.started = time.time()
        self.held = False

    def _write(self) -> None:
        info = {"pid": os.getpid(), "mode": self.mode, "started": self.started, **self.extra}
        lock_path().write_text(json.dumps(info), encoding="utf-8")

    def update(self, **extra) -> None:
        """运行中开关变了，同步到锁文件，界面据此显示当前在跑什么。"""
        self.extra.update(extra)
        if self.held:
            self._write()

    def __enter__(self) -> "RunLock":
        other = running()
        if other and other.get("pid") != os.getpid():
            raise RuntimeError(f"已经有一个引擎在运行（PID {other['pid']}，模式 {other.get('mode')}）。"
                               f"先运行 pmbot stop 停掉它")
        lock_path().parent.mkdir(parents=True, exist_ok=True)
        self.held = True
        self._write()
        return self

    def __exit__(self, *exc) -> None:
        if self.held:
            try:
                info = json.loads(lock_path().read_text(encoding="utf-8"))
                if info.get("pid") == os.getpid():
                    lock_path().unlink()
            except (OSError, ValueError):
                pass


def start_background(mode: str = "paper") -> int:
    """在后台启动引擎（关掉终端也继续运行），输出写到 scan.log。返回 PID。

    扫描 / 模拟盘 / 影子盘 三个开关在配置文件的 run 节里，引擎运行中也会随时读取。
    """
    if mode == "live":
        raise RuntimeError("实盘不能从这里后台启动，请在终端里手动运行并确认")
    other = running()
    if other:
        raise RuntimeError(f"已经在运行（PID {other['pid']}，模式 {other.get('mode')}）")
    env = dict(os.environ, PMBOT_HOME=str(ROOT), PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    log = open(log_path(), "a", encoding="utf-8")
    kw: dict = {"stdout": log, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL, "env": env,
                "cwd": str(ROOT)}
    cmd = [sys.executable, "-m", "pmbot", "run", "--mode", mode]
    try:
        if os.name == "nt":
            base = 0x00000008 | 0x00000200 | 0x08000000   # DETACHED | NEW_GROUP | NO_WINDOW
            try:
                # 脱离启动它的作业对象，否则启动它的终端 / 工具关闭时会被一起结束
                p = subprocess.Popen(cmd, creationflags=base | 0x01000000, **kw)   # BREAKAWAY_FROM_JOB
            except OSError:
                p = subprocess.Popen(cmd, creationflags=base, **kw)
        else:
            p = subprocess.Popen(cmd, start_new_session=True, **kw)
    finally:
        log.close()
    return p.pid


def tail_log(n: int = 200) -> list[str]:
    p = log_path()
    if not p.exists():
        return []
    with open(p, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 64 * 1024))
        data = f.read().decode("utf-8", errors="replace")
    return data.splitlines()[-n:]
