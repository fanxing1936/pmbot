"""数据备份到 GitHub 私有仓库。

- 备份内容：data/scan.db、data/history.db 和 config/settings.yaml
- **从不备份 .env**（私钥）
- 存放位置：<仓库>/<主机名>/...，本机和 VPS 各占一个目录，互不覆盖
- 增量存法：只追加的流水表每 6 小时切成一个分片（segments/<库>/<表>/<日期>-<0..3>.<序号>.jsonl.gz），过去的时段不再变；
  其余小表放进 <库>.core.gz，每次更新。这样单个文件不会超过 GitHub 的 100MB，仓库也不会每次都多一整份数据库
- 触发时机：每隔 backup.interval_hours 小时一次，以及程序正常退出时（Ctrl+C、pmbot stop、systemd stop）
  断电 / 强制结束进程来不及备份，最多丢失一个间隔内的数据
- 认证：使用本机 git 已有的 GitHub 登录（gh auth login 或 git 凭据），程序不保存任何令牌
"""
from __future__ import annotations

import gzip
import json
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
PART_ROWS = 200_000   # 单个分片最多这么多行，数据再多也只是多几个文件
NET_RETRY_WAIT = (5, 20)   # 网络类 git 操作失败后的等待秒数

# 只追加的流水表：表名 -> 之后可能被回填的列（单独存在核心库里，否则一结算就要重传很多旧分片）
SEGMENTED: dict[str, str | None] = {
    "scans": None, "opportunities": None, "edge_snapshots": None, "combo_quotes": None, "equity": None,
    "price_obs": "outcome",
}
# 分片的时间段：UTC 日期 + 当天第几个 6 小时，例如 2026-12-24-2
SLOT = "date(ts,'unixepoch') || '-' || (CAST(strftime('%H',ts,'unixepoch') AS INTEGER) / 6)"
BACKFILL_KEY = ("source", "market_key", "token")   # price_obs：同一市场的 outcome 必定相同


class BackupError(RuntimeError):
    pass


def _git(args: list[str], cwd: Path, timeout: int = 300) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout)
    if r.returncode != 0:
        raise BackupError(f"git {' '.join(args[:2])} 失败：{(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout


def _git_net(args: list[str], cwd: Path, timeout: int = 900) -> str:
    """要联网的 git 操作：偶尔的 TLS 断连重试几次，不必等下一个备份周期。"""
    for wait in (*NET_RETRY_WAIT, None):
        try:
            return _git(args, cwd, timeout)
        except (BackupError, subprocess.TimeoutExpired) as e:
            if wait is None:
                raise e if isinstance(e, BackupError) else BackupError(f"git {args[0]} 超时") from e
            time.sleep(wait)
    raise AssertionError


def _write_gz(path: Path, chunks) -> int:
    """写 gzip。mtime=0：内容不变时压缩结果也不变，避免产生无意义的提交。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", compresslevel=6, mtime=0) as fo:
        for c in chunks:
            fo.write(c)
    n = path.stat().st_size
    if n > MAX_FILE_MB * 2**20:
        path.unlink()
        raise BackupError(f"{path.name} 压缩后 {n / 2**20:.0f}MB，超过 GitHub 单文件上限")
    return n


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
            _git_net(["pull", "--rebase", "--autostash", "--quiet"], self.dir)
            return
        self.dir.parent.mkdir(parents=True, exist_ok=True)
        _git_net(["clone", "--quiet", self.url, str(self.dir)], self.dir.parent)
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
    def _export(db: Path, target: Path, old: dict) -> tuple[dict, int, int]:
        """导出一个数据库，返回（清单, 写入的文件数, 写入的字节数）。没变过的时间段不重写。

        整个过程在同一个只读事务里，运行中的引擎继续写也不会读到前后不一致的数据。
        """
        src = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=60, isolation_level=None)
        nfiles = nbytes = 0
        try:
            src.execute("BEGIN")
            objs = src.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL "
                               "AND name NOT LIKE 'sqlite_%' ORDER BY type='table' DESC, name").fetchall()
            tables = [n for t, n, _ in objs if t == "table"]
            # 1) 核心库：完整的表结构 + 小表数据
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td) / "core.db"
                core = sqlite3.connect(tmp)
                for _, _, sql in objs:
                    core.execute(sql)
                for t in tables:
                    if t in SEGMENTED:
                        continue
                    cur = src.execute(f'SELECT * FROM "{t}" ORDER BY rowid')
                    core.executemany(f'INSERT INTO "{t}" VALUES({",".join("?" * len(cur.description))})', cur)
                for t in tables:
                    col = SEGMENTED.get(t)
                    if col:
                        keys = ", ".join(BACKFILL_KEY)
                        core.execute(f'CREATE TABLE "_backfill_{t}" ({keys}, value)')
                        core.executemany(f'INSERT INTO "_backfill_{t}" VALUES(?,?,?,?)', src.execute(
                            f'SELECT {keys}, MAX({col}) FROM "{t}" WHERE {col} IS NOT NULL '
                            f"GROUP BY {keys} ORDER BY {keys}"))
                core.commit()
                core.close()
                nbytes += _write_gz(target / f"{db.name}.core.gz", [tmp.read_bytes()])
            # 2) 流水表：按时间段分片
            man: dict = {}
            for t in tables:
                if t not in SEGMENTED:
                    continue
                cols = [r[1] for r in src.execute(f'PRAGMA table_info("{t}")') if r[1] != SEGMENTED[t]]
                seg = target / "segments" / db.name / t
                man[t] = {}
                days = src.execute(f"SELECT {SLOT} d, COUNT(*), MIN(rowid), MAX(rowid), SUM(rowid) "
                                   f'FROM "{t}" GROUP BY d ORDER BY d').fetchall()
                for day, *fp in days:
                    name = day or "none"
                    prev = (old.get(t) or {}).get(name)
                    if prev and prev["fp"] == fp and all((seg / f).exists() for f in prev["files"]):
                        man[t][name] = prev
                        continue
                    cur = src.execute(f'SELECT {",".join(cols)} FROM "{t}" WHERE {SLOT} IS ? '
                                      "ORDER BY rowid", (day,))
                    files, wrote = [], 0
                    while rows := cur.fetchmany(PART_ROWS):
                        f = f"{name}.{len(files)}.jsonl.gz"
                        head = json.dumps(cols).encode() + b"\n"
                        nbytes += _write_gz(seg / f, [head] + [
                            json.dumps(r, ensure_ascii=False, separators=(",", ":")).encode() + b"\n" for r in rows])
                        files.append(f)
                        wrote += len(rows)
                        nfiles += 1
                    if wrote != fp[0]:   # 宁可报备份失败，也不留下一份看起来成功、其实不全的备份
                        raise BackupError(f"{t} 的 {name} 应有 {fp[0]} 行，只写出 {wrote} 行")
                    man[t][name] = {"fp": fp, "files": files}
                keep = {f for d in man[t].values() for f in d["files"]}
                for f in seg.glob("*.jsonl.gz"):
                    if f.name not in keep:
                        f.unlink()
            return man, nfiles, nbytes
        finally:
            src.close()

    @staticmethod
    def _manifest(target: Path) -> dict:
        try:
            return json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def run(self, reason: str = "定时") -> str:
        self.ensure_clone()
        target = self.dir / host_dir_name()
        target.mkdir(parents=True, exist_ok=True)
        old = self._manifest(target).get("dbs", {})
        man, nfiles, nbytes = {}, 0, 0
        for db in (self.cfg.db_path, self.cfg.history_db_path):
            if db.exists():
                man[db.name], f, b = self._export(db, target, old.get(db.name, {}))
                nfiles, nbytes = nfiles + f, nbytes + b
        (target / "manifest.json").write_text(json.dumps({"version": 2, "dbs": man}, indent=1, sort_keys=True),
                                              encoding="utf-8", newline="\n")
        for name in man:   # 旧格式的整库文件已被取代（git 历史里仍然有）
            (target / f"{name}.gz").unlink(missing_ok=True)
        settings = self.cfg.db_path.parent.parent / "config" / "settings.yaml"
        if settings.exists():
            shutil.copy(settings, target / "settings.yaml")
        _git(["add", "-A"], self.dir)
        changed = bool(_git(["status", "--porcelain"], self.dir).strip())
        if changed:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            _git(["commit", "--quiet", "-m", f"backup {host_dir_name()} {stamp}（{reason}）"], self.dir)
        elif _git(["rev-list", "--count", "@{u}..HEAD"], self.dir).strip() == "0":
            return "数据没有变化，无需备份"
        _git_net(["push", "--quiet"], self.dir)   # 上次没推上去的提交也会在这里补推
        return (f"已备份到 github.com/{self.repo}/{host_dir_name()}"
                f"（本次更新 {nfiles} 个分片，共 {nbytes / 2**20:.1f}MB）")

    # ------------------------------------------------------------ 恢复
    @staticmethod
    def _rebuild(src: Path, name: str, tables: dict, out: Path) -> None:
        """核心库 + 分片 → 完整数据库，并核对每张表的行数。"""
        with gzip.open(src / f"{name}.core.gz", "rb") as fi, open(out, "wb") as fo:
            shutil.copyfileobj(fi, fo, 1 << 20)
        c = sqlite3.connect(out)
        try:
            for t, days in tables.items():
                col, fill = SEGMENTED.get(t), {}
                if col:
                    fill = {tuple(r[:-1]): r[-1] for r in c.execute(f'SELECT * FROM "_backfill_{t}"')}
                    c.execute(f'DROP TABLE "_backfill_{t}"')
                want = 0
                for day in sorted(days):
                    want += days[day]["fp"][0]
                    for f in days[day]["files"]:
                        with gzip.open(src / "segments" / name / t / f, "rt", encoding="utf-8") as fi:
                            cols = json.loads(fi.readline())
                            rows = (json.loads(line) for line in fi)
                            if col:
                                ix = [cols.index(k) for k in BACKFILL_KEY]
                                rows = (r + [fill.get(tuple(r[i] for i in ix))] for r in rows)
                                cols = [*cols, col]
                            c.executemany(f'INSERT INTO "{t}"({",".join(cols)}) '
                                          f'VALUES({",".join("?" * len(cols))})', rows)
                got = c.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                if got != want:
                    raise BackupError(f"{name} 的 {t} 应有 {want} 行，恢复出 {got} 行，备份可能不完整")
            c.commit()
            if c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise BackupError(f"{name} 恢复后完整性检查没有通过")
        finally:
            c.close()

    def restore(self, host: str | None = None, force: bool = False) -> str:
        self.ensure_clone()
        src = self.dir / (host or host_dir_name())
        if not src.exists():
            hosts = [p.name for p in self.dir.iterdir() if p.is_dir() and not p.name.startswith(".")]
            raise BackupError(f"备份里没有 {src.name}，可选：{hosts}")
        man = self._manifest(src).get("dbs", {})
        todo = []
        for db in (self.cfg.db_path, self.cfg.history_db_path):
            if db.name in man or (src / (db.name + ".gz")).exists():
                if db.exists() and not force:
                    raise BackupError(f"本地已有 {db}，加 --force 覆盖（会先把旧文件改名保留）")
                todo.append(db)
        # 先全部恢复到临时文件并通过检查，再替换本地文件：中途出错时本地数据不受影响
        for db in todo:
            db.parent.mkdir(parents=True, exist_ok=True)
            tmp = db.with_suffix(".restoring")
            tmp.unlink(missing_ok=True)
            try:
                if db.name in man:
                    self._rebuild(src, db.name, man[db.name], tmp)
                else:   # 旧格式：整库 gzip
                    with gzip.open(src / (db.name + ".gz"), "rb") as fi, open(tmp, "wb") as fo:
                        shutil.copyfileobj(fi, fo, 1 << 20)
            except Exception as e:
                tmp.unlink(missing_ok=True)
                raise e if isinstance(e, BackupError) else BackupError(f"{db.name} 恢复失败：{e}") from e
        stamp = int(time.time())
        for db in todo:
            # 连同 -wal / -shm 一起改名：留下旧的 -wal 会被套用到新库上，把它弄坏
            for ext in ("", "-wal", "-shm"):
                f = Path(f"{db}{ext}")
                if f.exists():
                    f.rename(f"{db.with_suffix('')}.before-restore-{stamp}.db{ext}")
            db.with_suffix(".restoring").rename(db)
        return f"已从 {src.name} 恢复：{', '.join(d.name for d in todo) or '无文件'}"
