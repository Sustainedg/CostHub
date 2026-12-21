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
| 认证层 | `bailian_cost/auth.py` | 管理员账户与会话（口令散列 + Cookie 会话） | 口令只存散列；库里只存 token 摘要 |
| 配置层 | `bailian_cost/settings_service.py` | 读写 `config.json` / `accounts.json`，敏感字段脱敏 | 写入一律原子写；脱敏值回传 = 保持原值 |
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

> 明细导出（`/api/export`、`cli export`）与所有 CSV sink 统一走
> `models.ledger_rows()`，输出**业务视角 9 列**：
> `channel / account / api_key / maas_type / name / granularity_name / period_label / amount / tax_amount`
> （渠道 / 账号 / Key / 业务类型 / 名称 / 数据口径 / 日期 / 金额 / 税）。
>
> - `channel` 由 `source` 经 `CHANNEL_NAMES` 映射（`modelstudio` → `阿里云`）。
> - **`granularity_name` + `period_label` 是防误读的关键**：月记录的 `date` 是当月 1 号
>   （存储约定），必须显示成「月数据 / 2026-12（整月汇总，截止 2026-12-31）」，
>   不能让人以为那是 12 月 1 日一天的花费。日数据则显示「日数据 / 2026-12-04（当天数据）」。
> - 账本按「口径 + 日期」分行，**不跨天合并**；同一键重复推送时累加。
> - 一批里同时有 `TOTAL` 与明细时剔除 `TOTAL`（避免重复计钱）；
>   整批只有 `TOTAL` 时保留（推送默认口径就是 TOTAL）。
> - `/api/records` 额外给出 `granularity_name` / `period_label` 两个字段，前端直接显示。
>
> **明细视图过滤**：`/api/records` 与 `cli records` 默认隐藏 `TOTAL` 合计行和金额为 0
> （含 NULL）的记录，只列真实发生的费用。这只是**展示层**过滤，不改库、不影响
> 口径聚合（`/api/summary`）、导出与推送；需要看全部行时传 `exclude_total=false`
> `exclude_zero=false`（CLI 用 `--include-total` / `--include-zero`）。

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

> 维度中文名**只能写在 `models.py` 的 `DIMENSIONS`** 里，其它地方禁止硬编码。

### 4.4 复合维度 `API_KEY_DETAIL`（Key × 业务类型 × 基础模型）

账单接口一次只能 `groupBy` 一个维度，但 `filter` 支持多维度组合。
所以「某把 Key 花了某笔模型调用费、其中多少属于某个基础模型」这类归属关系，
只能靠 `groupBy=API_KEY_ID` → `filter API_KEY_ID` → `filter API_KEY_ID+MAAS_TYPE`
逐层下钻得到（实现见 `ModelStudioCollector._collect_key_detail`）。

- 产出行的 `dimension` 固定为 `API_KEY_DETAIL`，`group_key` 形如
  `Key|业务类型|基础模型`（未细分到的层级留空，保证同一天内唯一）。
- `models.normalize_dimensions()` 负责把旧配置里的
  `MAAS_TYPE + BASE_MODEL + API_KEY_ID` 三件套合并成这一个复合维度，
  避免同一笔费用在明细里被拆成互相对不上的多套记录。
- 这是**明细维度**，不是口径维度：总额仍然只认 `dimension='TOTAL'` 行（见第 3 节）。
- 落账本时 `record_to_ledger_row()` 把 `attrs` 摊成 `api_key / maas_type / name` 三列，
  所以账本一行就是「哪把 Key、什么业务类型、哪个模型、多少钱、多少税」。

## 5. HTTP 接口契约

### 5.1 业务接口（需登录）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 状态、记录数、库路径、最后采集时间 |
| GET | `/api/meta` | 账号、维度、粒度、已配置输出端、采集器、数据区间 |
| GET | `/api/summary` | 汇总：总额 / 分账号 / 分维度 / 趋势序列 |
| GET | `/api/records` | 明细分页（`limit` ≤ 5000，`offset`，`sort`）。默认隐藏 `TOTAL` 合计行与金额为 0 的记录，`exclude_total=false` / `exclude_zero=false` 可关闭 |
| GET | `/api/export` | `format=csv\|jsonl` |
| POST | `/api/collect` | 触发采集：`{accounts, start, end, granularity, dimensions}`。`granularity` 省略时用 `config.json` 的 `granularity`，返回体回显实际使用的 `granularity` |
| POST | `/api/push` | 推送记账：`{sink, start, end, account, dimension, source, granularity}` |

看板前端在 `/`，静态资源在 `/static`。

### 5.2 认证接口（免登录）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/auth/status` | `{setup_required, authenticated, user}`——前端据此决定显示登录页还是初始化页 |
| POST | `/api/auth/setup` | 首次初始化管理员：`{username, password, password_confirm?}`；已初始化后返回 403 |
| POST | `/api/auth/login` | 登录：`{username, password}`；成功后下发 HttpOnly 会话 Cookie |
| POST | `/api/auth/logout` | 登出：删会话 + 清 Cookie |
| GET | `/api/auth/me` | 当前登录用户（需登录） |
| POST | `/api/auth/password` | 修改密码：`{old_password, new_password, new_password_confirm?}` |

免登录白名单由 `api/app.py` 的 `OPEN_API_PATHS` 定义；
**除白名单外的所有 `/api/*` 都要登录态**，未登录返回 401。

### 5.3 系统设置接口（需登录）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/settings` | 配置视图：账号、输出端、脱敏后的 config |
| PUT | `/api/settings` | 更新采集/存储配置：`{config: {...}}` |
| POST | `/api/settings/accounts` | 新增或更新阿里云账号 |
| DELETE | `/api/settings/accounts/{name}` | 删除账号 |
| POST | `/api/settings/accounts/default` | 设为默认账号：`{name}` |
| GET | `/api/settings/accounts/check` | 检查各账号凭证是否可用 |
| POST | `/api/settings/sinks` | 新增或更新记账输出端 |
| DELETE | `/api/settings/sinks/{name}` | 删除输出端 |

**脱敏约定**：GET 不返回任何明文密钥（`access_key_id` / `access_key_secret` /
`security_token` / webhook `headers` 一律显示为 `••••••`）；
保存时字段值仍是掩码表示「保持不变」，传空字符串表示「清空该项」。

## 6. 配置

`config.json`（模板见 `config.example.json`）：

```json
{
  "region": "cn-beijing",
  "dimensions": ["API_KEY_DETAIL"],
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

`accounts.json`（模板见 `accounts.example.json`）管多账号：
每个账号必须**显式声明**凭证方式（`ak_env` / `access_key_id` / `profile` /
`credentials_file`），系统**不会**静默回落到官方默认凭证链
（`ALIBABA_CLOUD_ACCESS_KEY_ID` → CLI profile → RAM Role…）去采集。

### 6.1 数据库表结构

| 表 | 用途 | 关键列 |
|---|---|---|
| `cost_records` | 采集明细落库 | 唯一键 `(source, account, date, granularity, dimension, group_key)` |
| `collect_runs` | 采集执行日志 | `status` / `records` / `error` |
| `users` | 管理员账户 | `username` 唯一；`password_hash` / `password_salt`（PBKDF2-HMAC-SHA256） |
| `auth_sessions` | 登录会话 | `token_hash` 主键（只存 SHA-256 摘要）；`expires_at` 过期即失效 |

`users` / `auth_sessions` 是**纯新增表**，用 `CREATE TABLE IF NOT EXISTS` 建表，
旧库升级无需重建（下次 `db.connect()` 自动补齐）。

## 7. 目录一览

```
bailian_cost/
├── __init__.py
├── __main__.py
├── cli.py                  # 命令行入口
├── config.py               # 配置与模板
├── db.py                   # SQLite 存储层
├── models.py               # CostRecord / 维度字典 / 账本字段
├── auth.py                 # 管理员账户 + 会话认证
├── settings_service.py     # config.json / accounts.json 读写与脱敏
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

仓库根目录还有两个老脚本：`bailian_accounts.py`（多账号配置与凭证解析，
被 `services/collect.py` 与 `api/app.py` 柔性导入）和 `bailian_billing.py`
（单次查询用的命令行入口）。

## 8. 依赖

| 文件 | 用途 |
|---|---|
| `requirements.txt` | 全量依赖（本地开发 / 测试 / 部署） |
| `requirements.deploy.txt` | 部署最小集（不含 pytest） |

新增依赖必须说明理由与用途，未经确认不加。
