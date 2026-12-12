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
    gz = tmp_path / "work" / host_dir_name() / "scan.db.gz"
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
