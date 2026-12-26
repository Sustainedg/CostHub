# CostHub 演示（demos/）

10 个可独立运行的演示脚本，覆盖四层数据流（L1 连接器 -> L2 标准化 ->
L3 费用管理中心 -> L4 业务出口）、看板/HTTP API 与社区插件。

> 另有前端看板重构方案的 **10 个可交互 HTML 演示**，见 [`ui/index.html`](ui/index.html)：
> 直接用浏览器打开即可对比风格与交互（纯静态 mock 数据，不连后端）。

所有演示**只用虚构数据与临时目录**：数据库、归档和产物都写在
`demos/out/<demo>/`（已被 `.gitignore` 的 `out/`、`*.db` 规则忽略），
不读取仓库根目录的 `config.json` / `accounts.json`，也不需要任何真实凭证。

## 运行方式

从仓库根目录执行（Windows PowerShell）：

```powershell
python demos/demo01_offline.py
# 或一次跑完全部（每个脚本独立进程）：
python demos/run_all.py
```

不需要 `pip install` 任何额外依赖（Demo 07 需要 fastapi + httpx，缺失会直接报错）。

## 清单

| # | 脚本 | 覆盖层 | 演示内容 |
|---|---|---|---|
| 01 | `demo01_offline.py` | L2 -> L3 | 离线手造 `RawRecord` 走 `import_records()`，标准化对照 + 汇总（203.5 CNY） |
| 02 | `demo02_replay.py` | L3 | 幂等重放（行数/金额不变）、批内同键保留最后一条、跨批更新 |
| 03 | `demo03_granularity.py` | L3 | 规范验收样例：DAY/MONTH 各 100、detail 才计钱、重放不变、DAY 推送不混 MONTH、粒度回退 |
| 04 | `demo04_currency.py` | L2 -> L3 | USD/EUR/CNY 折算、税额/税前额同汇率、缺币种标记、坏币种跳过告警 |
| 05 | `demo05_saas_csv.py` | L1 -> L3 | 零密钥真实连接器 `saas`：CSV 账单采集、坏行 warning、归档 |
| 06 | `demo06_anomaly.py` | L3 | 对账 mismatch / missing_total、尖峰 spike、混币种 period_mismatch |
| 07 | `demo07_dashboard.py` | API + 前端 | 未登录 401 -> 初始化管理员 -> `/api/health` `/api/meta` `/api/summary` `/api/records`；打印启动看板命令 |
| 08 | `demo08_push.py` | L4 | personal / excel / enterprise 各投两次（幂等重试）；财务目标 dry-run -> 实推 -> 重投跳过 |
| 09 | `demo09_plugin.py` | L1 / 插件 | 用 `plugin_sdk` 写的 `weather_cost` 插件：加载、自检、采集、禁用 |
| 10 | `demo10_report.py` | L3 -> L4 | `analytics` JSON + Markdown 报告（DAY 排除 MONTH）、快照幂等、CSV / JSONL 导出 |

## 目录结构

```text
demos/
├── README.md
├── _bootstrap.py          # 共用：sys.path、隔离目录、make_raw / make_hub、expect 断言
├── run_all.py             # 按顺序运行全部演示
├── demo01_offline.py
├── ...
├── demo09_plugin.py
├── demo09_plugin/
│   └── weather_cost/      # 插件源目录（plugin.json + plugin.py，仅 import costhub.plugin_sdk）
│       ├── plugin.json
│       └── plugin.py
├── demo10_report.py
└── out/                   # 运行产物（git 忽略，每次运行前清空对应子目录）
```

## 对应规范验收点

- **金额**：Demo 01/04 保留原币 `amount` 与 `amount_base`，税额/税前额同汇率折算；
  缺币种用 `currency_missing` 标记，坏币种跳过并留 warning。
- **身份**：Demo 02 展示 `dedup_key` 幂等重放、批内同键保留最后、跨批更新；
  所有去重键来自 `core.models.compute_dedup_key()`。
- **口径**：Demo 03 是 `AGENTS.md` 验收样例的脚本化版本（30+70+100 total+MONTH=100）；
  Demo 06 验证对账只在同粒度内比较。
- **投递**：Demo 08 验证追加型出口状态账本与幂等重试、财务目标 dry-run；
  Demo 10 验证快照型出口重复生成字节一致。
- **插件**：Demo 09 验证 `plugin_sdk` 稳定入口、AST 静态审计与插件启停。
