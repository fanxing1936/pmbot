"""命令行入口。

    python -m pmbot              # 打开可视化菜单（方向键选择）
    python -m pmbot run --mode paper
    python -m pmbot status
    python -m pmbot --help       # 查看全部子命令

菜单只是一层外壳，背后调用的都是这些子命令对应的函数；VPS 上用 systemd 时直接用子命令。
"""
from __future__ import annotations

import argparse
import dataclasses
import logging
import sys
from pathlib import Path

from rich.console import Console
from rich.panel import Panel

from . import reporting
from .config import ROOT, load_settings

con = Console()


def _utf8() -> None:
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8")


def _logging(level: str) -> None:
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout)], force=True)
    for noisy in ("httpx", "httpcore", "polymarket"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# ====================================================================== 动作
def _apply_switch_args(a, legacy_mode: bool = False) -> None:
    """--scan/--no-scan 等参数直接写进配置文件的 run 节，运行中的引擎下一轮就会读到。

    旧用法 --mode scan / --mode paper 也照样能用：分别等于关 / 开模拟盘。
    """
    from .config import RUN_SWITCHES, set_yaml_value
    want = {k: getattr(a, k, None) for k in RUN_SWITCHES}
    if legacy_mode and getattr(a, "mode", None) in ("scan", "paper") and want["paper"] is None:
        want["paper"] = a.mode == "paper"
    for k, v in want.items():
        if v is not None:
            set_yaml_value("run", k, "true" if v else "false")


def cmd_switch(a) -> int:
    from .config import RUN_SWITCHES, read_run_flags, set_yaml_value
    from .procs import running
    if a.name:
        if a.state is None:
            con.print("[red]用法：pmbot switch scan|paper|shadow on|off[/]")
            return 1
        set_yaml_value("run", a.name, "true" if a.state == "on" else "false")
    f = read_run_flags()
    for k, label in RUN_SWITCHES.items():
        on = getattr(f, k)
        con.print(f"  {label:<4} {'[bold]● 开[/]' if on else '[dim]○ 关[/]'}   [dim]pmbot switch {k} {'off' if on else 'on'}[/]")
    if a.name:
        con.print("运行中的引擎会在下一轮（几秒内）生效，不用重启。" if running() else "下次启动时生效：pmbot start")
    return 0


def cmd_run(a) -> int:
    if a.config is None:
        _apply_switch_args(a)
    cfg = load_settings(a.config, mode=a.mode)
    _logging(cfg.log_level)
    if cfg.mode == "live":
        con.print(Panel("[bold red]实盘模式[/]：程序会用你的钱包真实下单。\n"
                        f"资金基准 ${cfg.bankroll_usd:.0f}，单笔上限 ${cfg.strategy_a.max_usd_per_opp:.0f}，"
                        f"A3 实盘 {'开启' if cfg.execution.a3_live_enabled else '关闭'}，"
                        f"组合 {cfg.combos.mode}", border_style="red"))
    from .engine import Engine
    eng = Engine(cfg, live_confirmed=a.i_understand_live, once=a.once, combos=not a.no_combos)
    try:
        eng.run()
    except KeyboardInterrupt:
        eng.stop.set()
        con.print("[yellow]已停止[/]")
    except RuntimeError as e:
        con.print(f"[red]{e}[/]")
        return 1
    return 0


def cmd_status(a) -> int:
    cfg = load_settings(a.config)
    for mode in (["shadow", "paper", "live"] if a.mode == "all" else [a.mode]):
        reporting.portfolio_report(cfg, con, mode)
    if cfg.kill_switch.exists():
        con.print(f"[bold red]紧急停止开关已打开[/]（{cfg.kill_switch.name} 文件存在）")
    return 0


def cmd_report(a) -> int:
    cfg = load_settings(a.config)
    reporting.scan_report(cfg, con, a.hours)
    reporting.combo_report(cfg, con, a.hours)
    return 0


def cmd_history(a) -> int:
    cfg = load_settings(a.config)
    _logging("INFO")
    from .history.store import HistoryStore
    store = HistoryStore(cfg.history_db_path)
    if a.action == "stats":
        reporting.history_report(cfg, con)
    elif a.action == "api":
        from .history.api_history import fetch_api_history
        with con.status("从官方接口抓取已结算市场的历史价格……") as st:
            r = fetch_api_history(store, a.events, progress=lambda i, n: st.update(f"已处理事件 {i}/{n}"))
        con.print(f"完成：{r}")
    elif a.action == "github-download":
        from .history.github_dataset import DATASET_SIZE_GIB, DATASET_URL, stream_extract
        dest = ROOT / "data" / "github_dataset"
        con.print(Panel(f"来源：{DATASET_URL}\n（GitHub 仓库 Jon-Becker/prediction-market-analysis 的官方数据包，MIT 协议）\n"
                        f"完整压缩包约 {DATASET_SIZE_GIB} GiB。本程序流式读取，只保存 Polymarket 的 markets 和前 "
                        f"{a.files} 个 trades 文件到 {dest}，\n但网络流量要读到所需文件为止，可能是几 GiB 到几十 GiB。",
                        title="下载确认", border_style="yellow"))
        if not a.yes and not _confirm("确定开始下载吗？"):
            return 1
        with con.status("下载中……") as st:
            r = stream_extract(dest, a.files, progress=lambda b: st.update(f"已读取 {b / 2**30:.2f} GiB"))
        con.print(f"下载完成：{r}\n接下来运行：python -m pmbot history github-import")
    elif a.action == "github-import":
        from .history.github_dataset import import_local
        root = Path(a.path) if a.path else ROOT / "data" / "github_dataset"
        with con.status("导入中……") as st:
            r = import_local(store, root, progress=lambda i, n: st.update(f"读取文件 {i}/{n}"))
        con.print(f"导入完成：{r}")
    return 0


def cmd_kill(a) -> int:
    cfg = load_settings(a.config)
    if a.action == "on":
        cfg.kill_switch.write_text("stop\n", encoding="utf-8")
        con.print(f"[red]已打开紧急停止[/]：运行中的程序不再开新仓（离场和结算照常）。文件：{cfg.kill_switch}")
    else:
        cfg.kill_switch.unlink(missing_ok=True)
        con.print("[green]已关闭紧急停止[/]")
    return 0


def cmd_backup(a) -> int:
    cfg = load_settings(a.config)
    from .backup import Backup, BackupError, host_dir_name
    from .config import set_yaml_value
    try:
        if a.action == "init":
            con.print("将在你的 GitHub 账户下创建 [bold]私有[/] 仓库保存数据（交易记录不应放在公开仓库）。")
            full = Backup.create_private_repo(a.name)
            set_yaml_value("backup", "repo", f'"{full}"')
            set_yaml_value("backup", "enabled", "true")
            cfg = load_settings(a.config)
            con.print(f"[green]备份仓库：github.com/{full}[/]（已写入 settings.yaml）")
            con.print(Backup(cfg).run("初始化"))
        elif a.action == "now":
            con.print(Backup(cfg).run("手动"))
        elif a.action == "restore":
            con.print(Backup(cfg).restore(a.host, a.force))
        elif a.action == "status":
            con.print(f"备份：{'开启' if cfg.backup.enabled else '关闭'}；仓库：{cfg.backup.repo or '未设置'}；"
                      f"本机目录名：{host_dir_name()}；间隔 {cfg.backup.interval_hours} 小时；退出时备份："
                      f"{'是' if cfg.backup.on_exit else '否'}")
    except BackupError as e:
        con.print(f"[red]{e}[/]")
        return 1
    return 0


def cmd_start(a) -> int:
    from .config import RUN_SWITCHES, read_run_flags
    from .procs import log_path, running, start_background
    if running():
        con.print("[red]已经在运行。改开关不用重启：pmbot switch scan|paper|shadow on|off[/]")
        return 1
    _apply_switch_args(a, legacy_mode=True)
    try:
        pid = start_background()
    except RuntimeError as e:
        con.print(f"[red]{e}[/]")
        return 1
    f = read_run_flags()
    on = " + ".join(label for k, label in RUN_SWITCHES.items() if getattr(f, k)) or "全部关闭"
    con.print(f"已在后台启动（PID {pid}：{on}），关掉终端也会继续运行。日志：{log_path()}")
    con.print("查看：pmbot（全屏界面）或 pmbot status；停止：pmbot stop")
    return 0


def cmd_stop(a) -> int:
    from .procs import running
    if not running():
        con.print("[yellow]没有正在运行的引擎[/]")
        return 0
    cfg = load_settings(a.config)
    cfg.stop_request.write_text("stop\n", encoding="utf-8")
    con.print("已发送停止请求：运行中的程序会在当前这一轮结束后退出，并在退出前备份数据（几秒到一分钟）。")
    return 0


def cmd_config(a) -> int:
    cfg = load_settings(a.config)
    con.print(Panel(_fmt_cfg(cfg), title="当前配置（config/settings.yaml）"))
    return 0


def _fmt_cfg(cfg) -> str:
    lines = [f"mode: {cfg.mode}    bankroll_usd: {cfg.bankroll_usd}"]
    for f in dataclasses.fields(cfg):
        v = getattr(cfg, f.name)
        if dataclasses.is_dataclass(v):
            lines.append(f"[bold]{f.name}[/]: " + ", ".join(f"{k}={x}" for k, x in dataclasses.asdict(v).items()))
    return "\n".join(lines)


def cmd_latency(a) -> int:
    from .latency import main as lat
    lat()
    return 0


def cmd_check(a) -> int:
    """检查网络、配置、（如有私钥）钱包余额。不下单。"""
    cfg = load_settings(a.config)
    import os

    from .config import load_env as load_dotenv

    from .http import CLOB, GAMMA, Http
    load_dotenv()
    h = Http(attempts=2)
    for name, url in (("Gamma", f"{GAMMA}/events?limit=1"), ("CLOB", f"{CLOB}/time")):
        try:
            h.get(url)
            con.print(f"[green]✓[/] {name} 可访问")
        except RuntimeError as e:
            con.print(f"[red]✗[/] {name}：{e}")
    con.print(f"配置：mode={cfg.mode}，资金基准 ${cfg.bankroll_usd:.0f}")
    con.print(f"私钥：{'已配置' if os.environ.get('PM_PRIVATE_KEY') else '未配置（模拟盘不需要）'}；"
              f"Builder API Key：{'已配置' if os.environ.get('PM_BUILDER_API_KEY') else '未配置（组合询价需要）'}")
    if os.environ.get("PM_PRIVATE_KEY") and a.wallet:
        from .execution.traders import LiveTrader
        c = LiveTrader().client
        bal = c.get_balance_allowance(asset_type="COLLATERAL")
        con.print(f"钱包 {c.wallet}：{bal}")
    return 0


def cmd_paper_reset(a) -> int:
    cfg = load_settings(a.config)
    name = reporting.ACCOUNT_NAMES[a.account]
    if not a.yes and not _confirm(f"清空{name}的全部持仓和记录？（不影响实盘、扫描数据）"):
        return 1
    from .portfolio import Portfolio
    bank = cfg.scan.shadow_bankroll_usd if a.account == "shadow" else cfg.bankroll_usd
    Portfolio(cfg.db_path, a.account, bank).reset_paper()
    con.print(f"{name}已重置")
    return 0


def _confirm(q: str) -> bool:
    try:
        import questionary
        return bool(questionary.confirm(q, default=False).ask())
    except Exception:  # noqa: BLE001 没有终端时
        return input(f"{q} [y/N] ").strip().lower() == "y"


# ====================================================================== 菜单
MENU = [
    ("▶  启动模拟盘（paper）", ["run", "--mode", "paper"]),
    ("🔍 扫描 + 影子模拟盘（scan，模拟买卖）", ["run", "--mode", "scan"]),
    ("💰 启动实盘（live）", "live"),
    ("📊 账户与持仓", ["status", "--mode", "all"]),
    ("📈 扫描与组合报表（24 小时）", ["report"]),
    ("📚 历史数据", "history"),
    ("🛑 紧急停止：打开 / 关闭", "kill"),
    ("▶  后台启动扫描 + 影子模拟盘", ["start", "--mode", "scan"]),
    ("⏹  停止后台运行的程序（先备份）", ["stop"]),
    ("☁  立即备份数据到 GitHub", ["backup", "now"]),
    ("☁  设置数据备份（创建私有仓库）", ["backup", "init"]),
    ("🩺 连接与配置检查", ["check"]),
    ("⏱  延迟测试（选 VPS 用）", ["latency"]),
    ("⚙  查看当前配置", ["config"]),
    ("♻  重置模拟盘", ["paper-reset"]),
    ("♻  重置影子模拟盘", ["paper-reset", "--account", "shadow"]),
    ("退出", None),
]


def menu() -> int:
    import questionary

    while True:
        con.print(Panel("[bold]Polymarket 套利程序[/]  ·  互斥整套套利（A1/A3）+ 组合错价\n"
                        "方向键选择，回车确认；运行中按 Ctrl+C 回到菜单", border_style="cyan"))
        choice = questionary.select("要做什么？", choices=[c[0] for c in MENU]).ask()
        if choice is None or choice == "退出":
            return 0
        action = dict(MENU)[choice]
        try:
            if action == "live":
                con.print(Panel("实盘会用 .env 里的私钥真实下单。\n"
                                "建议顺序：扫描 1–2 周 → 模拟盘 1–2 周 → 小额实盘（先把 bankroll_usd 调小）",
                                border_style="red"))
                if not questionary.confirm("确认启动实盘？", default=False).ask():
                    continue
                main(["run", "--mode", "live", "--i-understand-live"])
            elif action == "history":
                sub = questionary.select("历史数据", choices=[
                    "查看数据与校准表", "从官方接口抓取（推荐先做，小而快）",
                    "下载 GitHub 数据集（大，需确认）", "导入已下载的 GitHub 数据集", "返回"]).ask()
                m = {"查看数据与校准表": ["history", "stats"],
                     "从官方接口抓取（推荐先做，小而快）": ["history", "api"],
                     "下载 GitHub 数据集（大，需确认）": ["history", "github-download"],
                     "导入已下载的 GitHub 数据集": ["history", "github-import"]}.get(sub)
                if m:
                    main(m)
            elif action == "kill":
                cfg = load_settings()
                main(["kill", "off" if cfg.kill_switch.exists() else "on"])
            else:
                main(action)
        except KeyboardInterrupt:
            con.print("[yellow]已中断，回到菜单[/]")
        except Exception as e:  # noqa: BLE001 菜单里出错不退出
            con.print(f"[red]出错：{e}[/]")
        questionary.press_any_key_to_continue("按任意键回到菜单").ask()


# ====================================================================== 参数
def _switch_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("开关（写进配置文件，之后一直有效）")
    g.add_argument("--scan", action=argparse.BooleanOptionalAction, default=None, help="扫描并记录（默认开）")
    g.add_argument("--paper", action=argparse.BooleanOptionalAction, default=None, help="模拟盘")
    g.add_argument("--shadow", action=argparse.BooleanOptionalAction, default=None, help="影子模拟盘")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pmbot", description="Polymarket 互斥套利 + 组合错价程序")
    p.add_argument("--config", help="配置文件路径（默认 config/settings.yaml）")
    sp = p.add_subparsers(dest="cmd")

    r = sp.add_parser("run", help="运行引擎")
    r.add_argument("--mode", choices=["scan", "paper", "live"], help="live = 实盘；scan / paper 都不下真单（账户用开关控制）")
    r.add_argument("--once", action="store_true", help="只跑一轮")
    r.add_argument("--no-combos", action="store_true", help="不运行组合策略")
    r.add_argument("--i-understand-live", action="store_true", help="实盘确认（live 模式必需）")
    _switch_args(r)
    r.set_defaults(fn=cmd_run)

    s = sp.add_parser("status", help="账户与持仓")
    s.add_argument("--mode", choices=["shadow", "paper", "live", "all"], default="all")
    s.set_defaults(fn=cmd_status)

    rp = sp.add_parser("report", help="扫描与组合报表")
    rp.add_argument("--hours", type=float, default=24)
    rp.set_defaults(fn=cmd_report)

    h = sp.add_parser("history", help="历史数据")
    h.add_argument("action", choices=["stats", "api", "github-download", "github-import"])
    h.add_argument("--events", type=int, default=300, help="api：抓取多少个已结算事件")
    h.add_argument("--files", type=int, default=20, help="github-download：保留多少个 trades 文件")
    h.add_argument("--path", help="github-import：数据目录")
    h.add_argument("--yes", action="store_true", help="跳过下载确认")
    h.set_defaults(fn=cmd_history)

    k = sp.add_parser("kill", help="紧急停止开关")
    k.add_argument("action", choices=["on", "off"])
    k.set_defaults(fn=cmd_kill)

    c = sp.add_parser("check", help="连接与配置检查")
    c.add_argument("--wallet", action="store_true", help="同时查询钱包余额（需要私钥）")
    c.set_defaults(fn=cmd_check)

    b = sp.add_parser("backup", help="数据备份到 GitHub 私有仓库")
    b.add_argument("action", choices=["init", "now", "restore", "status"])
    b.add_argument("--name", default="pmbot-data", help="init：私有仓库名")
    b.add_argument("--host", help="restore：从哪台机器的备份恢复（默认本机）")
    b.add_argument("--force", action="store_true", help="restore：覆盖本地数据库（旧文件会改名保留）")
    b.set_defaults(fn=cmd_backup)

    st = sp.add_parser("start", help="在后台启动引擎（关掉终端也继续运行）")
    st.add_argument("--mode", choices=["scan", "paper"], help="旧用法：scan = 关模拟盘，paper = 开模拟盘")
    _switch_args(st)
    st.set_defaults(fn=cmd_start)

    sw = sp.add_parser("switch", help="查看 / 切换 扫描、模拟盘、影子盘 三个开关（运行中即时生效）")
    sw.add_argument("name", nargs="?", choices=["scan", "paper", "shadow"])
    sw.add_argument("state", nargs="?", choices=["on", "off"])
    sw.set_defaults(fn=cmd_switch)
    sp.add_parser("stop", help="让后台运行的程序正常退出（会先备份）").set_defaults(fn=cmd_stop)
    sp.add_parser("config", help="查看当前配置").set_defaults(fn=cmd_config)
    sp.add_parser("latency", help="延迟测试").set_defaults(fn=cmd_latency)
    pr = sp.add_parser("paper-reset", help="重置模拟盘 / 影子模拟盘")
    pr.add_argument("--account", choices=["paper", "shadow"], default="paper")
    pr.add_argument("--yes", action="store_true")
    pr.set_defaults(fn=cmd_paper_reset)
    m = sp.add_parser("menu", help="全屏界面（默认）")
    m.add_argument("--classic", action="store_true", help="旧版问答式菜单（终端不支持全屏界面时用）")
    return p


def main(argv: list[str] | None = None) -> int:
    _utf8()
    from .config import ensure_home
    ensure_home()
    args = build_parser().parse_args(argv)
    if args.cmd == "menu" and args.classic:
        return menu()
    if not args.cmd or args.cmd == "menu":
        try:
            from .tui.app import run_tui
        except ImportError as e:   # 缺少 textual 时退回旧菜单
            con.print(f"[yellow]全屏界面不可用（{e}），改用旧版菜单[/]")
            return menu()
        return run_tui()
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
