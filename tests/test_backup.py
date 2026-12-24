import gzip
import shutil
import sqlite3
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from pmbot.backup import Backup, BackupError, host_dir_name
from pmbot.config import BackupCfg, Settings

ROOT = Path(__file__).resolve().parents[1]
git = shutil.which("git")


def _db(path, rows):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE IF NOT EXISTS t(x)")
    c.executemany("INSERT INTO t VALUES(?)", [(r,) for r in rows])
    c.commit()
    c.close()


@pytest.mark.skipif(not git, reason="需要 git")
def test_backup_and_restore_roundtrip(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(remote), str(seed)], check=True)
    (seed / "README.md").write_text("x")
    for cmd in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
                ["push", "-q", "origin", "HEAD:main"]):
        subprocess.run(["git", *cmd], cwd=seed, check=True)

    data = tmp_path / "home" / "data"
    data.mkdir(parents=True)
    _db(data / "scan.db", [1, 2, 3])
    cfg = Settings(db_path=data / "scan.db", history_db_path=data / "history.db",
                   backup=BackupCfg(repo=str(remote)))
    bk = Backup(cfg, workdir=tmp_path / "work")
    subprocess.run(["git", "config", "--global", "--get", "user.name"], capture_output=True)
    (tmp_path / "work").mkdir()
    bk.ensure_clone()
    for k, v in (("user.name", "t"), ("user.email", "t@t")):
        subprocess.run(["git", "config", k, v], cwd=tmp_path / "work", check=True)
    msg = bk.run("测试")
    assert "已备份" in msg
    gz = tmp_path / "work" / host_dir_name() / "scan.db.core.gz"
    assert gz.exists() and gzip.open(gz).read(16).startswith(b"SQLite format 3")
    assert "无需备份" in bk.run("测试")           # 数据没变化就不提交

    # 本地丢了数据 → 恢复
    (data / "scan.db").unlink()
    assert "scan.db" in bk.restore()
    assert sqlite3.connect(data / "scan.db").execute("SELECT COUNT(*) FROM t").fetchone()[0] == 3
    with pytest.raises(BackupError):
        bk.restore()                                  # 本地已有文件时不覆盖，除非 --force


def test_backup_requires_repo(tmp_path):
    cfg = Settings(db_path=tmp_path / "s.db", history_db_path=tmp_path / "h.db")
    with pytest.raises(BackupError):
        Backup(cfg, workdir=tmp_path / "w").ensure_clone()


def test_env_never_backed_up():
    src = (ROOT / "src" / "pmbot" / "backup.py").read_text(encoding="utf-8")
    assert '".env"' not in src and "'.env'" not in src


@pytest.mark.skipif(not (git and (ROOT / ".git").exists()), reason="需要 git 仓库")
def test_all_source_files_tracked_by_git():
    """回归：.gitignore 曾误把 src/pmbot/data/ 忽略掉，导致安装后缺模块。"""
    tracked = set(subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True).stdout.split())
    tracked |= set(subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=ROOT, capture_output=True,
                                  text=True).stdout.split())
    missing = [str(p.relative_to(ROOT)).replace("\\", "/") for p in (ROOT / "src" / "pmbot").rglob("*.py")
               if "__pycache__" not in p.parts]
    missing = [m for m in missing if m not in tracked]
    assert not missing, f"这些源码文件没有被 git 跟踪：{missing}"


def test_set_yaml_value(tmp_path, monkeypatch):
    import pmbot.config as c
    monkeypatch.setattr(c, "ROOT", tmp_path)
    (tmp_path / "config").mkdir()
    f = tmp_path / "config" / "settings.yaml"
    f.write_text('mode: paper\nbackup:\n  enabled: true\n  repo: ""    # 注释\nalerts:\n  telegram: false\n',
                 encoding="utf-8")
    c.set_yaml_value("backup", "repo", '"me/pmbot-data"')
    t = f.read_text(encoding="utf-8")
    assert 'repo: "me/pmbot-data"  # 注释' in t and "telegram: false" in t


def test_set_yaml_value_old_config_without_section(tmp_path, monkeypatch):
    """回归：旧版配置没有 backup 节，连续设置两项不能生成重复的节。"""
    import yaml

    import pmbot.config as c
    monkeypatch.setattr(c, "ROOT", tmp_path)
    (tmp_path / "config").mkdir()
    f = tmp_path / "config" / "settings.yaml"
    f.write_text("mode: paper\nalerts:\n  telegram: false\n", encoding="utf-8")
    c.set_yaml_value("backup", "repo", '"me/d"')
    c.set_yaml_value("backup", "enabled", "true")
    t = f.read_text(encoding="utf-8")
    assert t.count("backup:") == 1
    assert yaml.safe_load(t)["backup"] == {"repo": "me/d", "enabled": True}


# ---------------------------------------------------------------- 分片增量备份
def _repo(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True)
    (work / "README.md").write_text("x")
    for cmd in (["config", "user.name", "t"], ["config", "user.email", "t@t"], ["checkout", "-q", "-B", "main"],
                ["add", "-A"], ["commit", "-qm", "init"], ["push", "-q", "-u", "origin", "main"]):
        subprocess.run(["git", *cmd], cwd=work, check=True)
    data = tmp_path / "home" / "data"
    data.mkdir(parents=True)
    cfg = Settings(db_path=data / "scan.db", history_db_path=data / "history.db", backup=BackupCfg(repo=str(remote)))
    return cfg, Backup(cfg, workdir=work), work / host_dir_name()


DAY = 86400.0
T0 = 1797000000.0


def _fill(cfg):
    from pmbot.history.store import HistoryStore
    from pmbot.ledger import Ledger
    from pmbot.portfolio import Portfolio
    led = Ledger(cfg.db_path)
    led.db.executemany("INSERT INTO edge_snapshots VALUES(?,?,?,?,?,?)",
                       [(T0 + d * DAY + i, f"e{i}", "中文 slug", 3, 0.1 / 3, None) for d in range(3) for i in range(50)])
    led.commit()
    led.close()
    pf = Portfolio(cfg.db_path, "paper", 1800)
    pf.open_position(strategy="A1", event_id="e", slug="", title="标题", legs=[], shares=1, cost=1, expected_payout=1)
    pf.db.close()
    h = HistoryStore(cfg.history_db_path)
    h.add_obs([("live", f"m{i % 5}", f"t{i % 5}", T0 + i * DAY / 10, 0.1 + i / 1000, None) for i in range(40)])
    h.db.commit()
    h.db.close()


def _dump(p):
    c = sqlite3.connect(p)
    out = {t: sorted(c.execute(f"SELECT * FROM {t}").fetchall(), key=repr)
           for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    out["_schema"] = sorted(r[0] for r in c.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL"))
    c.close()
    return out


@pytest.mark.skipif(not git, reason="需要 git")
def test_segmented_roundtrip_is_exact_and_incremental(tmp_path):
    cfg, bk, target = _repo(tmp_path)
    _fill(cfg)
    (target).mkdir()
    (target / "scan.db.gz").write_bytes(b"old format")
    assert "已备份" in bk.run("测试")
    assert not (target / "scan.db.gz").exists()                       # 旧的整库文件被取代
    assert "无需备份" in bk.run("测试")
    segs = {p: p.stat().st_mtime_ns for p in target.rglob("*.jsonl.gz")}
    assert len(list((target / "segments/scan.db/edge_snapshots").iterdir())) == 3

    # 新增一天的数据，并给旧市场回填结算结果：旧分片都不应该重写
    c = sqlite3.connect(cfg.db_path)
    c.execute("INSERT INTO edge_snapshots VALUES(?,?,?,?,?,?)", (T0 + 9 * DAY, "new", "", 3, 0.5, None))
    c.commit()
    c.close()
    h = sqlite3.connect(cfg.history_db_path)
    h.execute("UPDATE price_obs SET outcome=1.0 WHERE market_key='m1'")
    h.commit()
    h.close()
    assert "1 个分片" in bk.run("测试")
    assert all(p.stat().st_mtime_ns == t for p, t in segs.items())

    want = _dump(cfg.db_path), _dump(cfg.history_db_path)
    for wal in ("-wal", "-shm"):
        Path(f"{cfg.db_path}{wal}").write_bytes(b"stale")             # 残留的旧日志不能影响新库
    with pytest.raises(BackupError):
        bk.restore()
    bk.restore(force=True)
    assert (_dump(cfg.db_path), _dump(cfg.history_db_path)) == want
    assert list(cfg.db_path.parent.glob("scan.before-restore-*.db"))  # 旧文件改名保留


@pytest.mark.skipif(not git, reason="需要 git")
def test_large_day_is_split_and_deleted_rows_are_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr("pmbot.backup.PART_ROWS", 20)
    cfg, bk, target = _repo(tmp_path)
    _fill(cfg)
    bk.run("测试")
    seg = target / "segments/scan.db/edge_snapshots"
    assert len(list(seg.iterdir())) == 9                              # 每天 50 行 → 3 个文件
    c = sqlite3.connect(cfg.db_path)
    c.execute("DELETE FROM edge_snapshots WHERE ts < ?", (T0 + 40,))
    c.commit()
    c.close()
    bk.run("测试")
    want = _dump(cfg.db_path)
    bk.restore(force=True)
    assert _dump(cfg.db_path) == want


@pytest.mark.skipif(not git, reason="需要 git")
def test_damaged_backup_leaves_local_data_untouched(tmp_path):
    cfg, bk, target = _repo(tmp_path)
    _fill(cfg)
    bk.run("测试")
    want = _dump(cfg.db_path)
    f = next((target / "segments/scan.db/edge_snapshots").iterdir())
    lines = gzip.open(f, "rb").read().splitlines(keepends=True)
    f.write_bytes(gzip.compress(b"".join(lines[:-3])))                # 少了几行
    with pytest.raises(BackupError, match="不完整"):
        bk.restore(force=True)
    assert _dump(cfg.db_path) == want and not list(cfg.db_path.parent.glob("*.restoring"))


@pytest.mark.skipif(not git, reason="需要 git")
def test_unpushed_commit_is_pushed_next_time(tmp_path, monkeypatch):
    monkeypatch.setattr("pmbot.backup.NET_RETRY_WAIT", ())
    cfg, bk, target = _repo(tmp_path)
    _fill(cfg)
    remote = tmp_path / "remote.git"
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(BackupError):
        bk.run("测试")
    hook.unlink()
    assert "已备份" in bk.run("测试")                                  # 数据没变，但上次的提交要补推
    log = subprocess.run(["git", "log", "--oneline"], cwd=remote, capture_output=True, text=True, encoding="utf-8")
    assert len(log.stdout.splitlines()) == 2


@pytest.mark.skipif(not git, reason="需要 git")
def test_old_whole_file_backup_still_restores(tmp_path):
    cfg, bk, target = _repo(tmp_path)
    _fill(cfg)
    want = _dump(cfg.db_path)
    target.mkdir()
    (target / "scan.db.gz").write_bytes(gzip.compress(cfg.db_path.read_bytes()))
    cfg.db_path.unlink()
    assert "scan.db" in bk.restore()
    assert _dump(cfg.db_path) == want


@pytest.mark.skipif(not git, reason="需要 git")
def test_incomplete_export_fails_loudly(tmp_path, monkeypatch):
    """回归：分组条件和取数条件不一致时，曾写出空分片还显示备份成功。"""
    monkeypatch.setattr("pmbot.backup.SLOT", "random()")
    cfg, bk, _ = _repo(tmp_path)
    _fill(cfg)
    with pytest.raises(BackupError, match="只写出"):
        bk.run("测试")


@pytest.mark.skipif(not git, reason="需要 git")
def test_segments_are_split_every_six_hours(tmp_path):
    cfg, bk, target = _repo(tmp_path)
    _fill(cfg)
    c = sqlite3.connect(cfg.db_path)
    c.execute("DELETE FROM edge_snapshots")
    day = (T0 // DAY) * DAY
    c.executemany("INSERT INTO edge_snapshots VALUES(?,?,?,?,?,?)", [(day + h * 3600, "e", "", 3, None, None)
                                                                      for h in range(24)])
    c.commit()
    c.close()
    bk.run("测试")
    names = sorted(p.name.split(".")[0][-2:] for p in (target / "segments/scan.db/edge_snapshots").iterdir())
    assert names == ["-0", "-1", "-2", "-3"]
