"""数据备份到 GitHub 私有仓库。

- 备份内容：data/scan.db、data/history.db（SQLite 在线快照后 gzip 压缩）和 config/settings.yaml
- **从不备份 .env**（私钥）
- 存放位置：<仓库>/<主机名>/...，本机和 VPS 各占一个目录，互不覆盖
- 触发时机：每隔 backup.interval_hours 小时一次，以及程序正常退出时（Ctrl+C、pmbot stop、systemd stop）
  断电 / 强制结束进程来不及备份，最多丢失一个间隔内的数据
- 认证：使用本机 git 已有的 GitHub 登录（gh auth login 或 git 凭据），程序不保存任何令牌
"""
from __future__ import annotations

import gzip
import logging
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path

from .config import ROOT, Settings

log = logging.getLogger(__name__)
MAX_FILE_MB = 95   # GitHub 单文件上限 100MB


class BackupError(RuntimeError):
    pass


def _git(args: list[str], cwd: Path, timeout: int = 300) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout)
    if r.returncode != 0:
        raise BackupError(f"git {' '.join(args[:2])} 失败：{(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout


def host_dir_name() -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in socket.gethostname()) or "host"


class Backup:
    def __init__(self, cfg: Settings, workdir: Path | None = None):
        self.cfg = cfg
        self.repo = cfg.backup.repo
        self.dir = workdir or ROOT / "backup_repo"

    @property
    def url(self) -> str:
        if "://" in self.repo or Path(self.repo).is_absolute():   # 本地路径 / 完整地址（测试或自建 git 服务器）
            return self.repo
        return f"https://github.com/{self.repo}.git"

    # ------------------------------------------------------------ 仓库
    def ensure_clone(self) -> None:
        if not self.repo:
            raise BackupError("没有配置备份仓库（settings.yaml 里 backup.repo），先运行 pmbot backup init")
        if (self.dir / ".git").exists():
            _git(["pull", "--rebase", "--quiet"], self.dir)
            return
        self.dir.parent.mkdir(parents=True, exist_ok=True)
        _git(["clone", "--quiet", self.url, str(self.dir)], ROOT)
        # 没有全局 git 身份时，提交会失败；只给这个备份仓库设一个不含个人信息的身份
        r = subprocess.run(["git", "config", "user.email"], cwd=self.dir, capture_output=True, text=True)
        if not r.stdout.strip():
            _git(["config", "user.name", "pmbot-backup"], self.dir)
            _git(["config", "user.email", "pmbot-backup@localhost"], self.dir)

    @staticmethod
    def create_private_repo(name: str) -> str:
        """用 gh 创建私有仓库，返回 owner/name。"""
        if not shutil.which("gh"):
            raise BackupError("没有找到 GitHub CLI（gh）。请手动在 GitHub 新建一个私有仓库，然后填到 backup.repo")
        owner = subprocess.run(["gh", "api", "user", "--jq", ".login"], capture_output=True, text=True).stdout.strip()
        if not owner:
            raise BackupError("gh 未登录，请先运行：gh auth login")
        full = f"{owner}/{name}"
        exists = subprocess.run(["gh", "repo", "view", full], capture_output=True, text=True).returncode == 0
        if not exists:
            r = subprocess.run(["gh", "repo", "create", full, "--private", "--add-readme",
                                "--description", "pmbot 数据备份（私有）"], capture_output=True, text=True)
            if r.returncode != 0:
                raise BackupError(f"创建仓库失败：{r.stderr.strip()[:300]}")
        else:
            vis = subprocess.run(["gh", "repo", "view", full, "--json", "visibility", "--jq", ".visibility"],
                                 capture_output=True, text=True).stdout.strip()
            if vis.upper() != "PRIVATE":
                raise BackupError(f"{full} 不是私有仓库，为避免泄露交易数据，拒绝使用")
        return full

    # ------------------------------------------------------------ 备份
    @staticmethod
    def _snapshot_gz(src: Path, dst_gz: Path) -> int:
        """SQLite 在线备份（运行中也能安全复制）→ gzip。返回压缩后字节数。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td) / src.name
            s = sqlite3.connect(src, timeout=60)
            d = sqlite3.connect(tmp)
            with d:
                s.backup(d)
            s.close()
            d.close()
            dst_gz.parent.mkdir(parents=True, exist_ok=True)
            # mtime=0：内容不变时压缩结果也不变，避免产生无意义的提交
            with open(tmp, "rb") as fi, open(dst_gz, "wb") as raw,                     gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=6, mtime=0) as fo:
                shutil.copyfileobj(fi, fo, 1 << 20)
        return dst_gz.stat().st_size

    def run(self, reason: str = "定时") -> str:
        self.ensure_clone()
        target = self.dir / host_dir_name()
        sizes = {}
        for db in (self.cfg.db_path, self.cfg.history_db_path):
            if db.exists():
                gz = target / (db.name + ".gz")
                n = self._snapshot_gz(db, gz)
                if n > MAX_FILE_MB * 2**20:
                    gz.unlink()
                    raise BackupError(f"{db.name} 压缩后 {n / 2**20:.0f}MB，超过 GitHub 单文件上限，本次跳过")
                sizes[db.name] = n
        settings = self.cfg.db_path.parent.parent / "config" / "settings.yaml"
        if settings.exists():
            shutil.copy(settings, target / "settings.yaml")
        _git(["add", "-A"], self.dir)
        if not _git(["status", "--porcelain"], self.dir).strip():
            return "数据没有变化，无需备份"
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        _git(["commit", "--quiet", "-m", f"backup {host_dir_name()} {stamp}（{reason}）"], self.dir)
        _git(["push", "--quiet"], self.dir)
        detail = "，".join(f"{k} {v / 2**20:.1f}MB" for k, v in sizes.items())
        return f"已备份到 github.com/{self.repo}/{host_dir_name()}（{detail}）"

    # ------------------------------------------------------------ 恢复
    def restore(self, host: str | None = None, force: bool = False) -> str:
        self.ensure_clone()
        src = self.dir / (host or host_dir_name())
        if not src.exists():
            hosts = [p.name for p in self.dir.iterdir() if p.is_dir() and not p.name.startswith(".")]
            raise BackupError(f"备份里没有 {src.name}，可选：{hosts}")
        done = []
        for db in (self.cfg.db_path, self.cfg.history_db_path):
            gz = src / (db.name + ".gz")
            if not gz.exists():
                continue
            if db.exists() and not force:
                raise BackupError(f"本地已有 {db}，加 --force 覆盖（会先把旧文件改名保留）")
            if db.exists():
                db.rename(db.with_suffix(f".before-restore-{int(time.time())}.db"))
            db.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(gz, "rb") as fi, open(db, "wb") as fo:
                shutil.copyfileobj(fi, fo, 1 << 20)
            done.append(db.name)
        return f"已从 {src.name} 恢复：{', '.join(done) or '无文件'}"
