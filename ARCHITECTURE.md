# 架构说明（bailian_cost）

一个「多源成本归集 → 集中展示 → 对接记账系统」的模块化实现。

```
                 ┌─────────────────────────────────────────────┐
  百炼 OpenAPI    │            bailian_cost                      │
  ───────────►   │                                             │
                 │  collectors/  ──►  CostRecord  ──►  db.py     │
  账单 CSV/       │  (可插拔)              (统一模型)   (SQLite) │
  其它云 ───────► │                                             │
                 │      ▲                        │              │
                 │      │                        ▼              │
                 │  services/collect.py    services/query.py    │
                 │  (编排/多账号)           (看板口径)            │
                 │                                │              │
                 │                                ▼              │
                 │                       api/app.py (FastAPI)    │
                 │                                │              │
                 │                    ┌───────────┴──────────┐   │
                 │                    ▼                      ▼   │
                 │          web/static (看板)        accounting/   │
                 │          原生 JS + ECharts        (记账输出端) │
                 └─────────────────────────────────────────────┘
```

## 1. 分层与职责

| 层 | 目录 | 职责 | 关键约束 |
|---|---|---|---|
| 采集层 | `bailian_cost/collectors/` | 跟外部系统打交道，把原始响应翻译成 `CostRecord` | 每个数据源一个模块；只在这里出现厂商 API |
| 模型层 | `bailian_cost/models.py` | `CostRecord` 统一数据结构、维度字典、账本字段 | 全系统唯一的数据形状 |
| 存储层 | `bailian_cost/db.py` | SQLite 落库、幂等 upsert、采集日志 | 唯一键 `(source, account, date, granularity, dimension, group_key)` |
| 服务层 | `bailian_cost/services/` | `collect.py` 编排多账号采集；`query.py` 看板口径聚合 | 看板与记账都从这里取数，口径一致 |
| 输出层 | `bailian_cost/accounting/` | 把记录送到记账系统（csv / jsonl / stdout / webhook） | 统一 `push(records, context)` 接口 + 幂等键 |
| 接口层 | `bailian_cost/api/app.py` | FastAPI：看板查询接口 + 采集/推送接口 | 只做参数校验与编排，不含业务口径 |
| 展示层 | `bailian_cost/web/static/` | 看板前端（原生 JS，无构建步骤） | 只依赖 `/api/*` 契约 |
| 命令行 | `bailian_cost/cli.py` | init / collect / query / records / export / push / serve | 与 API 共用同一套服务层 |

## 2. 数据流

1. **采集**：`services/collect.py` 解析 `accounts.json` → 为每个账号解析凭证 →
   交给 `collectors/` 里对应的采集器 → 采集器返回 `CostRecord` 列表。
2. **归一化**：采集器内部固定产出两类行：
   - `dimension='TOTAL'`：每个周期一条，是「总额」的**唯一来源**；
   - `dimension=<业务维度>`：周期内的分组明细。
3. **落库**：`db.upsert_records()` 按唯一键 upsert。
   重复采集同一天不会产生重复行；出账延迟带来的金额修正会**覆盖**旧值。
4. **聚合**：`services/query.py` 负责所有看板数字（总额、账号、维度、趋势、明细）。
5. **输出**：`accounting/` 的 sink 把记录按账本字段推给记账系统。

## 3. 三条口径约定（重要）

1. **总额只认 TOTAL 行。** 库里没有 TOTAL 行时，退化为「各维度里合计最大的那个维度」。
   这样即使同时采集 MAAS_TYPE / BASE_MODEL / API_KEY_ID 多个维度，总额也不会被重复累加。
2. **按月查询优先用 DAY 记录汇总成月**；没有 DAY 记录才用 MONTH 记录。
   避免同一个月被日明细和月汇总各算一次。
3. **推送到记账系统时**（`/api/push` 与 `cli push`）默认：
   - 维度未指定 → 取口径维度（TOTAL 优先）；
   - 粒度未指定 → 优先 DAY，没有 DAY 才用 MONTH。

   结果写进返回体的 `basis` 字段，记账系统可以据此校验。
   需要按维度推明细时显式传 `dimension=MAAS_TYPE`。

> 明细导出（`/api/export`、`cli export`）默认导出**全部行**（含 TOTAL 行与各维度行），
> 它是给人看的明细表；直接拿去求和会重复，接入前请用 `--dimension` / `--granularity` 收窄。

## 4. 扩展点

### 4.1 接入新的数据源（采集器）

```python
from bailian_cost.collectors.base import BaseCollector, register
from bailian_cost.models import CostRecord

@register("bssopenapi")            # 阿里云费用中心
class BssCollector(BaseCollector):
    name = "bssopenapi"

    def collect(self, start, end, granularity="DAY", dimension=None):
        return [CostRecord(source="bssopenapi", account=self.account, date=...,
                           granularity=granularity, dimension="TOTAL",
                           group_key="TOTAL", group_name="合计",
                           amount=..., currency="CNY")]
```

在 `bailian_cost/collectors/__init__.py` 里 import 一下即可生效；
上层服务、API、看板不需要任何改动。

### 4.2 接入新的记账系统（输出端）

```python
from bailian_cost.accounting.base import BaseSink, register

@register("erp")
class ErpSink(BaseSink):
    def push(self, records, context=None):
        ...   # 返回 {"ok": True, "pushed": len(records), ...}
```

之后在 `config.json` 的 `sinks` 段里加一项即可（`{"erp": {"type": "erp", ...}}`），
看板的「推送目标」下拉会自动出现它。

### 4.3 接入新的维度

百炼支持 `MAAS_TYPE / BASE_MODEL / API_KEY_ID / WORKSPACE_ID / FEE_TYPE /
CHARGE_TYPE / BUSINESS_REGION / SERVICE_SITE / ARTICLE_CODE`。
在 `models.py` 的 `DIMENSIONS` 里补上中文名即可，看板会自动显示。

## 5. HTTP 接口契约

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 状态、记录数、库路径、最后采集时间 |
| GET | `/api/meta` | 账号、维度、粒度、已配置输出端、采集器、数据区间 |
| GET | `/api/summary` | 汇总：总额 / 分账号 / 分维度 / 趋势序列 |
| GET | `/api/records` | 明细分页（`limit` ≤ 5000，`offset`，`sort`） |
| GET | `/api/export` | `format=csv\|jsonl` |
| POST | `/api/collect` | 触发采集：`{accounts, start, end, granularity, dimensions}` |
| POST | `/api/push` | 推送记账：`{sink, start, end, account, dimension, source, granularity}` |

看板前端在 `/`，静态资源在 `/static`。

## 6. 配置

`config.json`（模板见 `config.example.json`）：

```json
{
  "region": "cn-beijing",
  "dimensions": ["MAAS_TYPE", "BASE_MODEL", "API_KEY_ID"],
  "db_path": "data/cost.db",
  "accounts_file": "accounts.json",
  "sinks": {
    "csv":  { "type": "csv",  "path": "out/cost.csv" },
    "jsonl":{ "type": "jsonl","path": "out/cost.jsonl" },
    "erp":  { "type": "webhook", "url": "https://erp/api/costs",
              "headers": { "Authorization": "Bearer ..." }, "timeout": 30 }
  },
  "server": { "host": "127.0.0.1", "port": 8000 }
}
```

也可用环境变量覆盖关键项：
`BAILIAN_COST_DB_PATH / REGION / ENDPOINT / LOCALE / TOP_NUM / ACCOUNTS_FILE /
GRANULARITY / DATA_START_DATE / DIMENSIONS`。

## 7. 目录一览

```
bailian_cost/
├── __init__.py
├── __main__.py
├── cli.py                  # 命令行入口
├── config.py               # 配置与模板
├── db.py                   # SQLite 存储层
├── models.py               # CostRecord / 维度字典 / 账本字段
├── accounting/
│   ├── base.py             # Sink 基类 + 注册表 + 幂等键
│   └── sinks.py            # csv / jsonl / stdout / webhook
├── collectors/
│   ├── base.py             # Collector 基类 + 注册表
│   └── modelstudio.py      # 百炼账单采集器（唯一调 API 的地方）
├── services/
│   ├── collect.py          # 多账号采集编排
│   └── query.py            # 看板口径聚合
├── api/
│   └── app.py              # FastAPI 应用
└── web/static/             # 看板前端（原生 JS）
```
