# 在 VPS 上同时运行 pmbot 和 ai-hedge-fund

> 状态：pmbot 目前只在 Windows 上长期运行过。下面的 Linux 步骤还没在真实 VPS 上验证，第一次部署时请逐条检查。

## 1. 选机器

| 需求 | pmbot | ai-hedge-fund | 合计建议 |
|---|---|---|---|
| 内存 | 约 120–200 MB（0.5.3 起；之前一次性加载全部事件会占 2–3.5 GB） | 加载全部依赖后约 100–200 MB，回测时可能多几百 MB | **4 GB** |
| CPU | 单核约 5–10% | 大部分时间在等模型 API | **2 vCPU** |
| 磁盘 | 程序约 200 MB，数据每天几 MB | 虚拟环境约 700 MB + 缓存 | **40 GB 以上** |

地区：**必须是 Polymarket API 不限制的地区**。Polymarket 服务器在 AWS eu-west-2（伦敦）。

- 可用、离伦敦近：荷兰阿姆斯特丹、爱尔兰都柏林（这两地只限制网页端，API 开放）、芬兰赫尔辛基
- **不要用**：英国、德国（Hetzner 的纽伦堡 / 法尔肯施泰因在德国）、美国、新加坡、法国、波兰等，这些地区的 API 只能平仓、不能开仓
- 服务器的位置不会改变账户持有人本人的资格：你自己所在的地区必须是允许使用的

先按小时计费开一台，做完第 3 节的检查再决定长期使用。

## 2. 安装（Ubuntu 24.04）

```bash
sudo apt update && sudo apt install -y git tmux python3 python3-venv python3-pip nodejs npm
sudo timedatectl set-timezone Asia/Shanghai   # 可选：日志时间与本机一致
```

pmbot：

```bash
sudo npm install -g github:fanxing1936/pmbot
pmbot --help          # 首次运行会在 ~/.pmbot/venv 里装好 Python 环境
pmbot check           # 自检
```

数据：在本机运行 `pmbot backup now`，再到 VPS 上运行 `pmbot backup restore --host <本机主机名>`，从 GitHub 私有仓库取回数据。VPS 上需要先 `gh auth login`，或者配置一个只读这个私有仓库的 deploy key。

ai-hedge-fund：

```bash
git clone <你的 ai-hedge-fund 仓库> ~/ai-hedge-fund
cd ~/ai-hedge-fund && python3 -m venv .venv && .venv/bin/pip install -e .
cp .env.example ~/.hedge-fund/.env && nano ~/.hedge-fund/.env   # 只填你要用的那一个模型密钥
```

## 3. 上线前检查（每一条都要过）

```bash
curl -s https://polymarket.com/api/geoblock          # 必须看到 "blocked":false
pmbot latency                                         # 到 Polymarket 的延迟
curl -s "https://qt.gtimg.cn/q=sh600519" | head -c 120     # A 股行情源（腾讯）
~/ai-hedge-fund/.venv/bin/python -c "import yfinance as y; print(y.Ticker('AAPL').history(period='5d').tail(1))"
~/ai-hedge-fund/.venv/bin/python -c "import akshare as a; print(a.stock_zh_a_spot_em().head(2))"
```

数据中心 IP 访问 Yahoo 经常被限流，国内行情源从海外访问可能偏慢。哪一条不通，就换一家服务商或换一个地区再试。

## 4. 长期运行

pmbot 用 systemd 守护，崩溃会自动拉起，开机自动运行：

```ini
# /etc/systemd/system/pmbot.service
[Unit]
Description=pmbot
After=network-online.target

[Service]
User=<你的用户名>
ExecStart=/usr/local/bin/pmbot run --mode scan
Restart=on-failure
RestartSec=30
KillSignal=SIGTERM
TimeoutStopSec=120

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now pmbot
journalctl -u pmbot -f        # 看日志（也可以 tail -f ~/.pmbot/scan.log）
```

退出时会先自动备份到 GitHub，所以 `TimeoutStopSec` 要留够时间。

两个系统的界面都是终端界面，放在 tmux 里运行。断开 SSH 后不会退出，下次 `tmux attach` 回来继续看：

```bash
tmux new -s pm   'pmbot'                                          # pmbot 看板（只读数据库，不影响后台引擎）
tmux new -s aihf 'cd ~/ai-hedge-fund && .venv/bin/aihf'           # ai-hedge-fund 界面 / A 股监控
```

## 5. 安全

- 只用 SSH 密钥登录，关闭密码登录：`PasswordAuthentication no`
- 开启防火墙，只开放 SSH：`sudo ufw allow OpenSSH && sudo ufw enable`
- 私钥只放在 `~/.pmbot/.env`，并执行 `chmod 600`；不要放进任何仓库或备份
- 实盘仍需三道开关：`mode: live`、`--i-understand-live`、`.env` 里的私钥
