"""加载 config/settings.yaml。"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field, fields
from pathlib import Path

import yaml

_PKG = Path(__file__).resolve().parent


def _root() -> Path:
    """程序的数据目录（配置、数据库、.env 都放这里）。

    - 设置了 PMBOT_HOME 环境变量 → 用它（npm 启动器默认设为 ~/.pmbot）
    - 从源码目录运行（上两级有 pyproject.toml）→ 用源码目录
    - 其他情况 → ~/.pmbot
    """
    if os.environ.get("PMBOT_HOME"):
        return Path(os.environ["PMBOT_HOME"]).expanduser()
    repo = _PKG.parents[1]
    if (repo / "pyproject.toml").exists():
        return repo
    return Path.home() / ".pmbot"


ROOT = _root()


def ensure_home() -> None:
    """首次运行时生成默认配置和 .env 模板。"""
    (ROOT / "config").mkdir(parents=True, exist_ok=True)
    (ROOT / "data").mkdir(parents=True, exist_ok=True)
    cfg = ROOT / "config" / "settings.yaml"
    if not cfg.exists():
        shutil.copy(_PKG / "default_settings.yaml", cfg)
    ex = ROOT / "config" / ".env.example"
    if not ex.exists():
        shutil.copy(_PKG / "env.example", ex)


def set_yaml_value(section: str, key: str, value: str) -> None:
    """改写 settings.yaml 里某一节下某一项的值（逐行处理，保留注释）。

    节不存在 → 在文件末尾新建；节存在但没有这一项 → 插到这一节的末尾。
    """
    p = ROOT / "config" / "settings.yaml"
    lines = p.read_text(encoding="utf-8").splitlines()
    sec_start = sec_end = None
    for i, line in enumerate(lines):
        if line and not line[0].isspace() and not line.lstrip().startswith("#"):
            if sec_start is not None and sec_end is None:
                sec_end = i
            if line.split("#")[0].strip() == f"{section}:" and sec_start is None:
                sec_start = i
    if sec_start is None:
        lines += ["", f"{section}:", f"  {key}: {value}"]
    else:
        end = sec_end if sec_end is not None else len(lines)
        for i in range(sec_start + 1, end):
            if lines[i].strip().startswith(f"{key}:"):
                line = lines[i]
                indent = line[: len(line) - len(line.lstrip())]
                comment = "  " + line[line.index("#"):] if "#" in line else ""
                lines[i] = f"{indent}{key}: {value}{comment}"
                break
        else:
            last = end
            while last > sec_start + 1 and not lines[last - 1].strip():
                last -= 1
            lines.insert(last, f"  {key}: {value}")
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_env() -> None:
    """只从数据目录读取 .env（不读当前目录，避免误用别处的密钥文件）。"""
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
MODES = ("scan", "paper", "live")


def _mk(cls, raw: dict | None):
    raw = raw or {}
    known = {f.name for f in fields(cls)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"{cls.__name__} 有未知配置项：{sorted(unknown)}")
    return cls(**raw)


@dataclass(frozen=True)
class ScanCfg:
    interval_sec: float = 5
    events_refresh_sec: float = 600
    books_chunk: int = 200
    workers: int = 4
    stale_round_sec: float = 30       # 一轮扫描超过这么久（休眠 / 断网），这一轮的盘口不拿来下单
    shadow_enabled: bool = True        # 扫描时同时跑"影子模拟盘"
    shadow_bankroll_usd: float = 1500  # 影子模拟盘的初始资金


@dataclass(frozen=True)
class RunCfg:
    """三个独立开关，运行中改了下一轮就生效（不用重启，不打断扫描）。"""
    scan: bool = True     # 扫描并记录盘口 / 机会 / 边际快照（雷达、K 线的数据来源），默认一直开
    paper: bool = True    # 模拟盘（$bankroll_usd）
    shadow: bool = True   # 影子模拟盘（$scan.shadow_bankroll_usd）


RUN_SWITCHES = {"scan": "扫描", "paper": "模拟盘", "shadow": "影子盘"}


def parse_run(raw: dict) -> RunCfg:
    """从配置里读三个开关。没有 run 节的旧配置：模拟盘跟着 mode 走，影子盘跟着 scan.shadow_enabled 走。"""
    r = raw.get("run") or {}
    return RunCfg(scan=bool(r.get("scan", True)),
                  paper=bool(r.get("paper", raw.get("mode", "paper") in ("paper", "live"))),
                  shadow=bool(r.get("shadow", (raw.get("scan") or {}).get("shadow_enabled", True))))


def read_run_flags(path: Path | None = None) -> RunCfg:
    """直接从配置文件读当前开关（运行中的引擎每轮调用，界面也用它显示状态）。"""
    p = path or ROOT / "config" / "settings.yaml"
    try:
        return parse_run(yaml.safe_load(p.read_text(encoding="utf-8")) or {})
    except (OSError, yaml.YAMLError):
        return RunCfg()


@dataclass(frozen=True)
class StrategyACfg:
    enabled: tuple = ("A1", "A3")
    exclude_augmented: bool = True
    min_profit_pct: float = 0.015
    min_profit_usd: float = 0.3
    max_usd_per_opp: float = 90
    min_hours_to_end: float = 6
    max_days_to_end: float = 180
    min_annualized: float = 0.15       # 下单门槛：A1 持有到结算的年化至少这么多（扫描照常记录所有机会）
    min_annualized_full: float = 0.50  # 资金快用满时的门槛：占用过半后从上面那个值线性升到这里
    tail_loss_prob: float = 0.002      # 整套归零（所有结果都判 NO）的概率，从每笔期望利润里扣掉


@dataclass(frozen=True)
class RiskCfg:
    max_event_exposure_pct: float = 0.10
    max_total_exposure_pct: float = 0.70
    daily_loss_stop_pct: float = 0.03
    rollback_window: int = 20
    rollback_window_sec: float = 86400   # 回滚率只看这段时间内的执行，过了时间窗熔断会自动解除
    rollback_rate_stop: float = 0.20
    event_cooldown_sec: float = 10
    fail_cooldown_sec: float = 86400   # 某个事件下单失败（腿不全）后，这么久之内不再碰它
    max_open_per_event: int = 10        # 同一事件最多同时持有几笔 A1
    unwind_fail_prior: float = 0.10    # 估算"腿不全"概率的先验（样本少时用）
    kill_switch_file: str = "STOP"


@dataclass(frozen=True)
class ExecCfg:
    slippage_ticks: int = 0
    rollback_max_loss_pct: float = 0.05
    a3_live_enabled: bool = False


@dataclass(frozen=True)
class ExitCfg:
    check_interval_sec: float = 30
    a1_capture_ratio: float = 0.80
    recycle_when_used: float = 0.80    # 资金占用超过上限的 80% 时，允许不亏本地卖掉低收益整套来腾资金
    residual_timeout_sec: float = 300
    residual_complete_max_loss_pct: float = 0.03   # 补齐缺腿后整套成本最多比兑付高这么多，就补齐
    residual_hold_max_usd: float = 0               # 0 = 残留腿一律持有到结算，从不甩卖；>0 = 超过这个金额才按买一价清掉


@dataclass(frozen=True)
class ComboCfg:
    enabled: bool = True
    mode: str = "quote_only"
    budget_pct: float = 0.20
    max_usd_per_combo: float = 10
    max_quotes_per_min: int = 10
    legs: int = 3
    leg_price_min: float = 0.55
    leg_price_max: float = 0.92
    min_edge_usd: float = 0.02
    min_edge_pct: float = 0.05
    take_profit_pct: float = 0.25
    use_calibration: bool = True


@dataclass(frozen=True)
class HistoryCfg:
    weight: float = 0.3
    db_path: str = "data/history.db"


@dataclass(frozen=True)
class BackupCfg:
    enabled: bool = True
    repo: str = ""              # 私有数据仓库 owner/name
    interval_hours: float = 6
    on_exit: bool = True


@dataclass(frozen=True)
class UICfg:
    cn_colors: bool = False     # true = 红涨绿跌（A 股习惯）；false = 绿涨红跌（国际习惯，默认）
    refresh_sec: float = 10     # 界面自动刷新间隔


@dataclass(frozen=True)
class AlertCfg:
    telegram: bool = False


@dataclass(frozen=True)
class Settings:
    mode: str = "paper"          # 只用来区分是否实盘：live = 实盘；scan / paper 都是不下真单
    bankroll_usd: float = 1800
    scan: ScanCfg = field(default_factory=ScanCfg)
    run: RunCfg = field(default_factory=RunCfg)
    config_path: Path | None = None
    strategy_a: StrategyACfg = field(default_factory=StrategyACfg)
    risk: RiskCfg = field(default_factory=RiskCfg)
    execution: ExecCfg = field(default_factory=ExecCfg)
    exits: ExitCfg = field(default_factory=ExitCfg)
    combos: ComboCfg = field(default_factory=ComboCfg)
    history: HistoryCfg = field(default_factory=HistoryCfg)
    alerts: AlertCfg = field(default_factory=AlertCfg)
    backup: BackupCfg = field(default_factory=BackupCfg)
    ui: UICfg = field(default_factory=UICfg)
    db_path: Path = ROOT / "data" / "scan.db"
    history_db_path: Path = ROOT / "data" / "history.db"
    log_level: str = "INFO"

    @property
    def kill_switch(self) -> Path:
        return ROOT / self.risk.kill_switch_file

    @property
    def stop_request(self) -> Path:
        """pmbot stop 写入这个文件，运行中的程序看到后正常退出（并备份）。"""
        return ROOT / "STOP_RUN"


def _abs(p: str | Path) -> Path:
    p = Path(p)
    return p if p.is_absolute() else ROOT / p


def load_settings(path: str | Path | None = None, mode: str | None = None) -> Settings:
    if not path:
        ensure_home()
    p = Path(path) if path else ROOT / "config" / "settings.yaml"
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    m = mode or raw.get("mode", "paper")
    if m not in MODES:
        raise ValueError(f"mode 必须是 {MODES} 之一，当前：{m}")
    sa = dict(raw.get("strategy_a") or {})
    if "enabled" in sa:
        sa["enabled"] = tuple(sa["enabled"])
    combos = _mk(ComboCfg, raw.get("combos"))
    if combos.mode not in ("quote_only", "trade"):
        raise ValueError("combos.mode 必须是 quote_only 或 trade")
    hist = _mk(HistoryCfg, raw.get("history"))
    if not 0 <= hist.weight <= 1:
        raise ValueError("history.weight 必须在 0–1 之间（历史数据的权重要低于实时数据）")
    return Settings(
        mode=m,
        bankroll_usd=float(raw.get("bankroll_usd", 1800)),
        scan=_mk(ScanCfg, raw.get("scan")),
        run=parse_run(raw),
        config_path=p,
        strategy_a=_mk(StrategyACfg, sa),
        risk=_mk(RiskCfg, raw.get("risk")),
        execution=_mk(ExecCfg, raw.get("execution")),
        exits=_mk(ExitCfg, raw.get("exits")),
        combos=combos,
        history=hist,
        alerts=_mk(AlertCfg, raw.get("alerts")),
        backup=_mk(BackupCfg, raw.get("backup")),
        ui=_mk(UICfg, raw.get("ui")),
        db_path=_abs((raw.get("storage") or {}).get("db_path", "data/scan.db")),
        history_db_path=_abs(hist.db_path),
        log_level=raw.get("log_level", "INFO"),
    )
