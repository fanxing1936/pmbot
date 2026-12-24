# pmbot

Polymarket 自动交易程序，命令行菜单操作。主策略是互斥事件（negRisk）整套套利，辅以组合（Combos）错价。支持三种模式：扫描、模拟盘、实盘。

> **免责声明**：本项目仅供研究和学习使用，不构成投资建议。预测市场交易有亏损风险，可能亏光本金。请先确认你所在地区可以合法使用 Polymarket。使用本程序产生的一切后果由使用者自行承担。

设计文档见 [docs/DESIGN.md](docs/DESIGN.md)。

## 安装

需要 [Node.js 18+](https://nodejs.org/) 和 [Python 3.11+](https://www.python.org/downloads/)。Windows 安装 Python 时请勾选 "Add python.exe to PATH"。

```bash
npm install -g github:fanxing1936/pmbot
pmbot
```

第一次运行 `pmbot` 时会自动完成三件事：
1. 在 `~/.pmbot/venv` 建一个独立的 Python 环境
2. 安装程序
3. 打开菜单

之后每次输入 `pmbot` 就能直接启动。

升级：再执行一次 `npm install -g github:fanxing1936/pmbot` 即可。启动器检测到版本变化会自动重装。

## 数据目录

所有个人数据都放在 `~/.pmbot`，不在程序目录里：

| 路径 | 内容 |
|---|---|
| `config/settings.yaml` | 全部参数：模式、资金、风控、策略 |
| `.env` | 私钥等密钥，需要自己从 `config/.env.example` 复制后填写。扫描和模拟盘都不需要 |
| `data/scan.db` | 扫描记录、持仓、资金曲线 |
| `data/history.db` | 历史数据和实时校准样本 |
| `STOP` | 紧急停止开关。这个文件存在时，程序不再开新仓 |

想换数据目录，设置环境变量 `PMBOT_HOME`。

## 菜单与命令

直接运行 `pmbot` 进入可视化菜单，用方向键选择。所有功能也都可以用子命令调用，适合在 VPS 上用：

```bash
pmbot run                        # 前台运行：按三个开关（扫描 / 模拟盘 / 影子盘）跑
pmbot run --mode live --i-understand-live   # 实盘（还需要 settings.yaml 里 mode: live，以及 .env 私钥）
pmbot status                     # 各账户的权益、资金曲线、持仓
pmbot report --hours 24          # 扫描统计：机会数量、持续时间、离盈利还差多少
pmbot history api                # 从官方接口抓取已结算市场的历史价格（预积累）
pmbot history github-download    # 下载 GitHub 数据集（体积大，下载前会再确认）
pmbot history github-import      # 导入已下载的数据集
pmbot history stats              # 查看数据来源和价格校准表
pmbot                            # 全屏界面：总览（权益 K 线）、机会雷达、事件 K 线、运行控制、报表、工具
pmbot menu --classic             # 旧版问答式菜单（终端不支持全屏界面时用）
pmbot start                      # 后台启动引擎（关掉终端也继续运行，同一时间只允许一个）
pmbot switch                     # 查看三个开关：扫描、模拟盘、影子盘（默认都开）
pmbot switch paper off           # 关掉模拟盘；运行中下一轮就生效，不用重启，扫描不受影响
                                 # 关掉账户只是不再开新仓，已有持仓照常止盈 / 结算
pmbot kill on | off              # 打开 / 关闭紧急停止（只停止开新仓）
pmbot stop                       # 让后台运行的程序正常退出（退出前自动备份）
pmbot backup init                # 创建私有 GitHub 仓库，开启自动备份
pmbot backup now | status        # 立即备份 / 查看备份设置
pmbot backup restore [--force]   # 从备份恢复数据（换电脑、上 VPS 时用）
pmbot check                      # 检查网络连接和配置
pmbot latency                    # 测到 Polymarket 的延迟（选 VPS 用）
```

## 策略

| 策略 | 原理 | 离场方式 |
|---|---|---|
| **A1 买齐 YES** | 互斥事件里所有结果的 YES 卖价加手续费之和 < 1，就买齐一整套。结算时必有一个结果兑付 $1 | 整套买价回升、能拿到 80% 以上的利润时提前卖出（主动止盈），否则持有到结算自动兑付 |
| **A3 铸造卖出** | 用 1 pUSD 拆出一对 YES/NO，再把 NO 转换成其余结果的 YES，得到一整套 YES；所有结果 YES 买价之和 > 1 + 手续费时整套卖出 | 开仓当场离场。实盘默认关闭，需要先小额验证 |
| **组合错价** | 把各单腿的（校准后）概率相乘作为公允价，向做市商询价，报价明显低于公允价才买 | 询卖出价达到止盈线就卖，否则持有到结算。需要 Builder API Key，默认只询价、不成交 |

手续费按 Polymarket 官方公式逐条腿计算：`股数 × 费率 × p × (1−p)`。

## 风控（默认值，在 `settings.yaml` 里改）

- 单笔 ≤ 90 USD
- 单个事件 ≤ 10%，总持仓 ≤ 70%
- 组合策略 ≤ 20%，单笔 ≤ 10 USD
- 当日亏损达到 3% 就停止开新仓
- 最近执行的回滚率超过 20% 就暂停策略 A
- 多腿下单用 FOK（全部成交否则撤销）。有腿没买到时，把已成交的腿卖掉回滚；卖不掉的部分转成"残留仓位"，由离场模块继续处理

## 历史数据与权重

| 来源 | 类型 | 权重 |
|---|---|---|
| `github`：[Jon-Becker/prediction-market-analysis](https://github.com/Jon-Becker/prediction-market-analysis) 数据集 | 预积累 | `history.weight`（默认 0.3） |
| `api`：Polymarket 官方历史价格接口 | 预积累 | 同上 |
| `live`：程序运行中自己记录、等结算后回填结果的样本 | 主动积累 | 1.0 |

这些数据用来做价格校准：统计某个价格区间的合约最后真正兑现的比例，用于修正组合策略的单腿概率。另外也统计互斥事件"所有结果都判 NO"的频率，作为 A1 的残余风险参考。

历史数据里只有成交记录，没有盘口深度，所以**不能**用来回放 A1/A3 的套利。套利机会是否真实存在，要靠扫描阶段实时积累的数据来判断。

## 数据备份

运行 `pmbot backup init`，会用你本机已登录的 GitHub 账户创建一个**私有**仓库（默认名 `pmbot-data`），之后自动备份：

- 备份时机：每 6 小时一次（防止断电丢数据），加上程序正常退出时一次（Ctrl+C、`pmbot stop`、systemd stop）
- 备份内容：`scan.db`、`history.db` 和 `settings.yaml`。增量存法：流水数据每 6 小时一个分片，传过的不再重传；恢复时自动拼回完整数据库，并核对行数。**`.env` 私钥永远不会备份**
- 每台机器单独一个目录，本机和 VPS 的备份互不覆盖
- 程序会拒绝使用公开仓库做备份，因为交易记录不应该公开
- 上 VPS 后，先 `gh auth login`，再 `pmbot backup restore --host <本机目录名>`，就能接着本机的数据继续积累
- 完整的 VPS 选型和部署步骤（含与 ai-hedge-fund 同机运行）见 [docs/VPS.md](docs/VPS.md)

如果直接结束进程或者断电，最多丢失最近一次定时备份之后的数据。

## 建议的使用顺序

1. `pmbot start` 跑 1–2 周（扫描一直开着）。用 `pmbot status` 看影子模拟盘的盈亏曲线，用 `pmbot report` 看机会出现的频率和每次持续多久。
2. 模拟盘再跑 1–2 周（`pmbot switch paper on`，默认已开）。
3. 小额实盘：先把 `bankroll_usd` 调小，单独用一个钱包，只放这部分资金。

## 部署到 VPS（Ubuntu）

```bash
# 安装 Node 18+、Python 3.11+ 之后
npm install -g github:fanxing1936/pmbot
pmbot check
pmbot latency
```

用 systemd 让程序常驻，保存为 `/etc/systemd/system/pmbot.service`：

```ini
[Unit]
Description=pmbot
After=network-online.target

[Service]
User=你的用户名
ExecStart=/usr/bin/env pmbot run
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable --now pmbot
journalctl -u pmbot -f
```

## 开发

```bash
git clone https://github.com/fanxing1936/pmbot && cd pmbot
python -m venv .venv
.venv/bin/pip install -e ".[dev]"     # Windows：.venv\Scripts\pip
.venv/bin/python -m pytest -q
.venv/bin/python -m pmbot             # 从源码运行时，数据目录就是源码目录
```

## 尚待实盘验证的事项

以下几点要先用最小金额手动确认，再放开相应功能：

- [ ] `post_orders` 批量提交 FOK 限价单，服务器是否接受
- [ ] A3 的链上步骤：通过 Relayer 调用 NegRiskAdapter `convertPositions` 是否被允许、是否收费
- [ ] 组合询价返回的 `total_required` / `net_receive` 是否已含手续费
- [ ] 结算后 `redeem_positions` 的到账情况
