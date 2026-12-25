# CostHub 架构说明

四层架构：**连接器 → 标准化 → 费用管理中心 → 业务出口**。
一条数据从外部 API 走到记账系统，中间要穿过四层，每层只有一个职责。

```
        ┌────────────────────────────────────────────────────────────┐
        │ 外部世界                                                   │
        │  百炼 OpenAPI · DeepSeek · OpenAI · AWS · Stripe ·           │
        │  火山引擎 · 腾讯云 · SaaS账单                                │
        └───────────────┬────────────────────────────────────────────┘
                        │  HTTP / 本地文件
        ┌───────────────▼────────────────────────────────────────────┐
 L1     │  costhub/connectors/                                      │
        │  aliyun_bailian · deepseek · openai · aws · stripe · saas  │
        │  volcengine · tencent_cloud                               │
        │  职责：把厂商响应翻译成 RawRecord，原样保留 raw 字段         │
        └───────────────┬────────────────────────────────────────────┘
                        │  RawRecord（厂商原样）
        ┌───────────────▼────────────────────────────────────────────┐
 L2     │  costhub/normalization/                                   │
        │  pipeline · rules · currency · timeparse · taxonomy        │
        │  职责：统一币种/时间/金额/供应商/费用类型/交易编号           │
        │        RawRecord → Expense                                 │
        └───────────────┬────────────────────────────────────────────┘
                        │  Expense（统一口径）
        ┌───────────────▼────────────────────────────────────────────┐
 L3     │  costhub/hub/                                              │
        │  service(编排) · dedup · reconcile · anomaly · classify   │
        │  archive · db(SQLite) · query                              │
        │  职责：去重、核对、异常检测、费用分类、落库、账单归档          │
        └───────┬───────────────────────────────┬────────────────────┘
                │                               │
        ┌───────▼──────────────┐      ┌─────────▼────────────────────┐
 L4     │ costhub/integrations/ │      │ costhub/api/  costhub/cli.py │
        │ personal · enterprise │      │ FastAPI 看板 + CLI          │
        │ excel · api · analytics│     │ costhub/web/static/ 看板前端  │
        │ custom_webhook/tabular│      │ 多目标 targets.json + 投递账本│
        └───────────────────────┘      └─────────────────────────────┘
```

图中箭头表示数据流。采集时，`ExpenseHub.collect()` 调用连接器，再把原始记录交给标准化器。
投递时，CLI 或 HTTP 入口从 Hub 取得费用，再调用出口的 `deliver()`。
入口和看板属于交互界面，`integrations/` 承担第四层的投递职责。
项目内导入方向见[编码规范](AGENTS.md)，由 `tests/test_architecture.py` 递归检查。

---

## 1. 分层与职责

| 层 | 目录 | 职责 | 关键约束 |
|---|---|---|---|
| L1 连接器 | `costhub/connectors/` | 跟外部系统打交道，翻译成 `RawRecord` | 只有这一层出现厂商 API / 签名算法；原始响应进 `raw` 不改写 |
| L2 标准化 | `costhub/normalization/` | `RawRecord` → `Expense`，统一六项口径 | 负责换算、归一和调用内核生成去重键，后续业务分类由 Hub 完成 |
| L3 费用管理中心 | `costhub/hub/` | 去重、核对、异常检测、分类、落库、归档 | 唯一的口径来源；看板和业务出口都从这里取数 |
| 认证 | `costhub/hub/auth.py` | 管理员账户、口令散列、Cookie 会话 | 在 Hub 层访问 SQLite；只存口令散列和 token 摘要 |
| L4 业务出口 | `costhub/integrations/` | 把 `Expense` 送到记账系统 / Excel / API / 报表 | 只依赖 `core`；幂等推送；不碰数据库 |
| 财务目标配置 | `costhub/targets.py` | 多实例目标（`targets.json`）：读写、`*_env` 解析、按出口 schema 脱敏 | 只依赖 `core` / `integrations`；不访问 Hub / SQLite / 连接器 |
| 内核 | `costhub/core/` | `RawRecord` / `Expense` 模型、注册表、错误类型 | 零依赖，任何层都可 import |
| 插件 SDK | `costhub/plugin_sdk.py` | 社区插件唯一稳定公开入口（重导出基类 / 模型 / HTTP 工具 / 脱敏） | 只依赖 `core` / `connectors` / `integrations` |
| 插件内核 | `costhub/plugins.py` | 插件发现 / 静态审计 / 加载 / 启停 / 自检、市场索引缓存、ZIP 安全安装 / 升级 / 卸载（目录 + entry_points 双通道） | 不导入 `hub` / `sqlite3`；单插件故障隔离；外部插件不得覆盖内置项 |
| 接口 | `costhub/api/`, `costhub/cli.py` | HTTP / 命令行编排、登录鉴权、可视化系统设置 | 只做参数校验与编排，不含业务口径；设置脱敏后读写配置/账号文件 |
| 展示 | `costhub/web/static/` | 看板前端（原生 JS + ECharts，无构建步骤） | 只依赖 `/api/*` 契约 |

### 数据模型

| 模型 | 层 | 定位 |
|---|---|---|
| `RawRecord` | L1 出口 / L2 入口 | 厂商原样数据。`raw` 字段留全量原始响应。 |
| `Expense` | L2 出口 / L3 入口 / L4 入口 | 统一口径数据。全系统唯一的数据形状。 |
| `UsageFact` | L2 出口 / L3 入口 | 用量事实（token / 请求数），落 `usage_facts`，不进费用主表。 |
| `BalanceSnapshot` | L2 出口 / L3 入口 | 余额快照，落 `balance_snapshots`，不是花费。 |

`RawRecord.kind`（`cost` / `usage` / `balance`）决定 `Normalizer.normalize_batch()` 的分诊去向。

`Expense` 的关键字段：

```
transaction_id   厂商交易编号（缺失时合成）
dedup_key        幂等键 = sha256("txn|<source>|<transaction_id>")[:32]
source           数据来源（连接器名）
vendor           统一供应商
account          账号名
occurred_at      带时区的发生时刻
period           周期键：DAY=2026-12-01，MONTH=2026-12-01
granularity      DAY | MONTH
record_type      detail（明细）| total（厂商合计行）
amount           原币金额
currency         原币币种
exchange_rate    原币 → 基准币的汇率
amount_base      折算到基准币的金额
base_currency    基准币（默认 CNY）
tax_amount / pretax_amount
fee_type         统一费用类型
category         费用分类
item             费用项 / 商品项
quantity / unit
dimensions       厂商维度字典（原样保留）
flags            标准化过程中的标记（金额缺失、交易编号合成……）
raw              原始响应
source_id        接入点：connector:account[:feed]（多账号 / 多取数流零撞键）
attributes       规范属性（api_key / model / service / region …），业务账本优先读它
ledger_status    active（参与统计）| superseded（被全量快照替换的旧行）
first_run_id     首次入库的采集批次
last_run_id      最近一次触及的采集批次
```

`Expense` 还提供业务视角的派生字段（`expense_business_fields()` / `ledger_rows()`）：
`channel`（渠道展示名）、`api_key`、`maas_type`、`name`、`granularity_name`（日数据/月数据）、
`period_label`（如「2026-12（整月汇总，截止 2026-12-31）」），用于明细表与业务 CSV 账本。
`api_key` / `maas_type`（取 `attributes.service`）/ `name`（取 `attributes.model/project`）
优先读 `attributes`，缺失时回落到旧的 `dimensions` / `raw`。

---

## 2. 数据流

### 2.1 采集（`ExpenseHub.collect`）

```
1. L1  连接器.collect(start, end, granularity, dimensions)
          └─► [RawRecord, RawRecord, ...]
2. L2  Normalizer.normalize_batch(raw_records)
          ├─ kind=cost    ─► [Expense, ...]        换算 + 归一 + 生成 dedup_key
          ├─ kind=usage   ─► [UsageFact, ...]      落 usage_facts（不进费用主表）
          └─ kind=balance ─► [BalanceSnapshot, ...] 落 balance_snapshots
3. L3  dedup_expenses(expenses)           批内去重
4. L3  classify_all(expenses, mark=True)   费用分类
5. L3  upsert_expenses(conn, expenses)     幂等落库（UNIQUE(dedup_key) + ON CONFLICT DO UPDATE）
5b. L3  upsert_usage_facts / upsert_balance_snapshots  事实分表幂等落库
5c. L3  全量快照替换：full_snapshot 连接器把窗口内缺席的旧行标 superseded
6. L3  reconcile_expenses(expenses)        对账 → _record_reconciliations() → reconciliations 表
7. L3  detect_anomalies(expenses)         异常检测 → _record_anomalies() → anomalies 表
8. L3  archive_raw_records / archive_expenses   账单归档（JSONL + archives 表）
9. L3  金额合计（仅 record_type='detail'）
```

第 6/7 步的 `expenses` 不是本批记录，而是按本批受影响的
`(source_id, account, period, granularity)` **从库里读出的活跃行**——合计与明细
分两次采也能正确核对，尖峰检测能看到历史样本。

`ExpenseHub.import_records` 是同一套后半段流水线，只是把第 1 步换成「外部已经拿好的
`RawRecord` 列表」——离线账单文件、测试都走这条路。两条路径都会写
`reconciliations` 和 `anomalies`。

### 2.2 出口

```
Expense[] ──► targets.json（target_id + scope + integration + options）
                   ├─ scope 过滤 accounts/vendors/categories/granularity/record_type
                   ├─ append 型按 deliveries(target_id) 过滤已成功 dedup_key
                   └─ Integration.deliver(expenses, context)
                         ├─ split_new()      出口自有 sidecar state（文件型出口）
                         ├─ 写产物（CSV / xlsx / JSON / HTTP）
                         ├─ 返回 delivered_keys / failed_keys（可选）
                         └─ Hub 把成功键写 deliveries(status='ok')
                               失败可写 status='failed'，不阻断重试
```

幂等键落在输出文件旁边的 `<path>.state.json`。文件损坏或缺失时按「什么都没推过」处理，
宁可重推也不静默丢数据。

多实例财务目标（`targets.json`）另由 Hub 的 `deliveries` 表按
`(target_id, dedup_key)` 隔离记账；旧版 `config.json → integrations.<name>` 路径继续可用。

---

## 3. 口径约定

这几条是整套设计的地基，**改任何聚合逻辑之前先读**。

### 3.1 明细与合计分离

老版本用 `dimension == 'TOTAL'` 造一条伪合计行，和维度明细混在同一张表里。
采多个维度时总额会被重复计入——这就是 double count 的根源。

新模型用 `record_type` 显式区分：

| `record_type` | 含义 | 参与汇总？ | 参与对账？ |
|---|---|---|---|
| `detail` | 明细行 | ✅ 是 | ✅ 是（作为被核对的一方） |
| `total` | 厂商给的周期合计 | ❌ **否** | ✅ 是（作为权威总额） |

所有 `summary` / `by_period` / `trend` 默认只算 `detail`。

### 3.2 粒度隔离

DAY 和 MONTH 是**两套独立数据**，任何时候都不能把两者加在一起。

同一个日历月，DAY 行的 `period` 是 `2026-12-05`，MONTH 行的 `period` 是
`2026-12-01`——两条不同的行，不是同一行的两种写法。

#### 两套粒度语义

代码里有两套**不一样**的粒度参数，别用混：

| 语义 | 在哪 | `granularity=""`（留空） | `granularity="DAY"` / `"MONTH"` |
|---|---|---|---|
| **「想要」语义**（自动回退） | `summary()` / `by_period()` / `trend()` / `top_items()` | 按缺省规则选一套 | 指定的那套**不存在**时自动回退到另一套 |
| **「硬过滤」语义** | `records()` / `export_rows()` / `count_records()` | DAY 和 MONTH **都返回** | 严格只返回那一个粒度 |

「想要」语义下 `_pick_granularity()` 的规则：

- 要 MONTH：库里有 MONTH 就用 MONTH；只有 DAY 就把 DAY **上卷**成 MONTH
  （`substr(period,1,7) || '-01'`），**不是**把 DAY 行和 MONTH 行相加；
- 要 DAY：库里有 DAY 就用 DAY；只有 MONTH 就用 MONTH。

返回的 `granularity` 标签有三种可能：`"DAY"` / `"MONTH"` / `"DAY->MONTH"`
（最后一种表示「库里只有日明细，本次按月上卷统计」）。

对账（`reconcile`）**始终在一个粒度内比较**，`(source, account, period, granularity)`
是分组键——DAY 与 MONTH 放一起比必然对不上，那正是老版本 double count 的根源。

#### 各层怎么用

| 层 | 位置 | 规则 |
|---|---|---|
| L3 查询 | `hub/query.py` → `_pick_granularity()` / `_resolve_granularity()` | 「想要」语义 |
| L3 分页 | `hub/query.py` → `count_records()` | 硬过滤语义 |
| L3 CLI | `costhub/cli.py` → `_add_granularity_filter()` | 只挂在 `records` / `export` / `push` 上 |
| L4 出口 | `integrations/base.py` → `pick_granularity()` | 聚合前先定一套，另一套不计入 |

`summary` 自己注册了 `--granularity`（默认值 `DAY`），所以 `_add_granularity_filter()`
**不能**放进通用过滤器 `_add_filters()`——那会触发 argparse 的同名参数冲突。

#### 看板的口径一致性

看板是「同一屏只讲一套口径」的典型场景：

1. `GET /api/summary?granularity=MONTH` —— 「想要」语义，可能回退；
2. 返回体里的 **`granularity_rows`** 是**实际参与统计的行粒度**
   （`DAY` 或 `MONTH`），`granularity` 只是标签（可能是 `DAY->MONTH`）；
3. `GET /api/records?granularity=<granularity_rows>&record_type=<summary 的 record_type>`
   —— **硬过滤**，明细表与 KPI 同源同口径。

第三步不能省。少了它，`/api/records` 的 `granularity=""` 会把 DAY 和 MONTH **都返回**，
看板就会出现「KPI 算了月、明细表里却混着日明细」的错位。

导出（`/api/export`）和推送（`/api/push`）也要带上同一组参数，
否则用户从看板点「导出 / 推送」，拿到的却是另一套数据。

#### 分页 total 的坑

`/api/records` 的 `total` 必须用 `hub.count_records()`，**不能**拿
`summary()["count"]` 顶替。两者口径不同：`summary()` 默认只算 `detail` 行、
只算一个粒度；`count_records()` 与 `records()` 用**同一组过滤条件**。
否则会出现「total 和 items 对不上」。

#### 第四层的粒度纪律

第四层拿到的可能是一批 DAY + MONTH 混合的数据。任何聚合之前必须先决定用哪套：

- `analytics` —— `pick_granularity()` 定一套，合计只算这套；另一套的条数记在
  `summary.excluded_other_granularity`，各粒度各自的金额列在 `by_granularity`，
  读者能看到自己漏了什么；
- `excel` —— 粒度是聚合键的一部分（`(粒度, 期间, 供应商, 分类)`），
  **合计行按粒度各出一行**，两套的金额不可相加；
- `personal` / `enterprise` —— 行里带「粒度」列，否则月度行和 1 号的日明细长得一样；
- `api` —— 按粒度**拆成多个批次**发出去，每个报文只含一种粒度，
  并在报文头写明 `granularity`，接收方各自汇总不会翻倍。

### 3.3 币种

```
amount_base = amount × exchange_rate
```

- `exchange_rate` = 「1 单位原币 = 多少基准币」，由 `normalization.fx.rates` 决定。
- 汇总、排序、占比一律用 `amount_base`。
- **税额和不含税金额在汇总时同样要乘 `exchange_rate`**——只折算主金额、税额直接相加是常见的错误。

### 3.4 去重键

```
有 transaction_id：  sha256("txn|" + source + "|" + transaction_id)[:32]
无 transaction_id：  sha256("biz|" + source + "|" + account + "|" + period + "|"
                              + granularity + "|" + record_type + "|" + item + "|"
                              + currency + "|" + dimensions)[:32]
```

`source` 参与哈希，所以不同供应商的同一个 `transaction_id` 不会互相覆盖。

业务字段哈希里**包含币种**：同一个周期、同一个条目如果分别以 CNY 和 USD 上报，
它们是两笔不同的消费，不能因为业务字段相同就互相覆盖。

厂商没给 `transaction_id` 时，按同样的口径合成一个（`normalize/pipeline.py`）：

```
transaction_id = connector + "-" + sha256(
    connector | account | period | granularity | record_type | item | currency | dimensions
)[:24]
```

- 参与哈希的只有**业务字段**，不含随机数、时间戳、集合遍历顺序——同一份输入永远得到同一个编号。
- `dimensions` 按键排序后再拼，维度顺序不同不影响结果。
- `currency` 参与哈希：币种变了就是另一笔消费。
- 展示型字段（如百炼趋势里的 `percentage` 占比）**不进入** `dimensions`，不参与身份。
- 合成的行会在 `flags` 里标记 `transaction_id_synthesized`。

SaaS 固定订阅的交易编号额外带账号段：`saas-{应用}-{账号}-fixed-{周期}`，
避免同一个订阅在多个账号下互相覆盖。

连接器声明 `txn_scope="account"` 时（文件型 / SaaS / 局部 ID 厂商），L2 会把非空
`transaction_id` 归一为 `"{account}:{原交易号}"`（原值仍保留在 `raw` 里）。这样两个
账号各自导出的同名 `INV-001` 不会互相覆盖。全局唯一的交易号保持 `txn_scope="global"`。

### 3.5 对账

在**同一个** `(source, account, period, granularity)` 内：

```
total_amount_base  ==  Σ detail_amount_base   →  ok
|差额| ≤ tolerance  或  相对差 ≤ tolerance_ratio  →  ok（容差内）
否则                                                →  mismatch
有 detail 无 total                                →  missing_total
```

`hub.reconcile_tolerance` 默认 `0.01`，`hub.reconcile_tolerance_ratio` 默认 `0.001`。

---

### 3.6 复合维度与业务账本

百炼等平台一次只能 `groupBy` 一个维度。`API_KEY_DETAIL` 复合维度通过
`API_KEY_ID → MAAS_TYPE → BASE_MODEL` 逐层下钻，产出同时带三层归属的明细行；
旧配置的 `MAAS_TYPE + BASE_MODEL + API_KEY_ID` 三件套由 `normalize_dimensions()`
自动合并，采集成功后清理同一 `source + account` 下旧版单维度散落明细。
下钻请求量由 `max_drill_calls` 限制；与顶层合计的差额补成「未拆分金额」记录，保证金额不丢。

业务视角账本字段固定为 `channel / account / api_key / maas_type / name /
granularity_name / period_label / amount / tax_amount`（见 `BUSINESS_LEDGER_FIELDS`）。
`/api/export?format=csv` 与 `cli export` 的 CSV 输出使用 `ledger_rows()`：
一批里同时有合计与明细时剔除合计行；整批只有合计行时保留；同一业务键按口径+日期分行，
不跨天合并。明细行另带 `granularity_name` / `period_label`，防止把月记录（挂在当月 1 号）
误读成某一天的数据。

**明细视图过滤**：`/api/records` 与 `cli records` 默认隐藏金额为 0 的行
（`/api/records?exclude_zero=false`、`cli records --include-zero` 可关闭）；导出与汇总口径不受影响。

---

## 4. 扩展点

| 想加什么 | 改哪里 | 怎么加 |
|---|---|---|
| 新数据源 | `costhub/connectors/new.py` | 继承 `BaseConnector`，实现 `collect()`，声明元数据/凭证解析，用 `@register("name")` 注册 |
| 新供应商别名 | 连接器类 `vendor_aliases`，或 `config.json` → `normalization.vendor_aliases` | 不用改共享词典 |
| 新汇率 | `config.json` → `normalization.fx.rates` | 不用改代码 |
| 新费用分类 | `costhub/core/models.py` → `CATEGORIES` + `costhub/hub/classify.py` → `KEYWORD_RULES`（连接器默认分类可用 `default_category` 声明，`hub.vendor_categories` 可按 vendor 覆盖） | 分类枚举仍需改 core；单平台默认分类不用 |
| 新业务出口 | `costhub/integrations/new.py` | 继承 `BaseIntegration`，实现 `deliver()`，`@register("name")` 注册 |
| 新财务目标实例 | `targets.json` | 引用已注册出口 `integration`，配置 `scope` / `options`；Web「财务目标」面板或 `PUT /api/targets/{target_id}` |
| 新看板接口 | `costhub/api/app.py` | 加路由，口径一律调 `hub` 层 |
| 新 CLI 命令 | `costhub/cli.py` | 加子命令 + `HANDLERS` 注册 |

### 连接器契约

```python
class BaseConnector:
    name: str          # 注册名，同时是 Expense.source
    vendor: str        # 统一供应商
    label: str         # 中文名，出现在 connectors 列表里
    supports_dimensions: bool
    default_options: dict          # 连接器专属默认参数（替代全局百炼默认值）
    default_dimensions: list       # 未指定维度时的默认采集维度
    capabilities: dict             # 粒度 / 是否输出合计 / 记录种类 / 数据起始日
    vendor_aliases: dict           # 厂商标识 -> 统一 vendor code
    dimension_catalog: list        # 该平台支持的维度词典
    default_category: str          # 该平台默认费用分类
    credential_fields: list        # 凭证字段名（展示用，不含值）
    requires_credentials: bool
    txn_scope: str                 # global | account（身份作用域）
    full_snapshot: bool            # 是否按窗口返回全量快照（true 时旧行自动 superseded）
    dimension_mapping: dict        # 厂商维度 -> 规范属性（api_key/model/service/region…）
    credential_modes: list         # 设置页可用凭证模式（env/ak_env/ak/api_key_env…）
    plugin_api_version: int        # 插件 API 版本（Phase 3）
    config_schema: list            # 通用配置 Schema（驱动设置页自动渲染）
    description: str               # 一句话说明

    @classmethod
    def resolve_credentials(cls, spec: dict, name: str = "") -> dict: ...

    def collect(self, start, end, granularity="DAY", dimensions=None) -> Iterable[RawRecord]: ...
```

`@register` 会把连接器声明的供应商词典、别名、维度词典与默认分类登记到 `core`，
`/api/meta` 可直接展示；新增平台不需要改 `core/models.py` 的共享词典表。
账号配置的选项合成顺序（低到高）：连接器 `default_options` →
`config.json` 的 `connectors.<name>` → 账号里的非凭证字段。旧版全局 `connector`
分节与顶层连接器键只对 `aliyun_bailian` 保留兼容。凭证由
`BaseConnector.resolve_credentials` 按 `connector` 委托给对应插件解析，
`accounts.py` 不再按凭证字段猜平台。

官方云厂商连接器 `volcengine`（火山引擎 `ListBillDetail`）与 `tencent_cloud`
（腾讯云 `DescribeBillDetail`）只用标准库实现 Volc-SigV4 / TC3-HMAC-SHA256 签名
（纯函数 `build_volc_signed_headers()` / `build_tc3_headers()` 便于单测），通过
`core/timewindow.py` 的 `split_month_windows()` 把查询窗口拆成自然月请求，并在
连接器类上声明完整 `config_schema`（地域、接口地址、分页大小等）与能力元数据；
两者均为 `txn_scope="account"`、`full_snapshot=True`、`emits_total=False`，不产出
合计行，原始响应完整保留在 `raw`，坏行跳过并写可定位 warning。两者都把原始
`BillID` / `TransactionId` 保留在 `raw`，同时在 `transaction_id` 中加入粒度、日期、
币种与组件 / 维度摘要，避免同一账单在 DAY / MONTH 或多条明细拆行时撞键；腾讯云
凭证解析兼容 `secret_id` / `secret_key` 及对应 `*_env` 别名，配置首选
`access_key_id_env` / `access_key_secret_env`。

凭证通过 `self.resolve_secret("api_key", "token")` 取，优先级：
明文字段 → 环境变量（`{name}_env` 指定的名字，或同名大写变量）→ 报错。
**连接器里不允许出现 `print` 密钥、也不允许把密钥塞进 `raw`。**

### 业务出口契约

```python
class BaseIntegration:
    name: str
    label: str
    required_options: list         # 必需配置项
    plugin_api_version: int        # 插件 API 版本（Phase 3）
    config_schema: list            # 通用配置 Schema（驱动设置页自动渲染）
    description: str               # 一句话说明
    delivery_mode: str             # append（增量，默认）| snapshot（快照报表）

    def deliver(self, expenses: List[Expense], context: Dict[str, Any]) -> Dict[str, Any]: ...

    @classmethod
    def metadata(cls) -> dict: ...  # 含 required_options/config_schema/plugin_api_version/delivery_mode
```

返回 `{"ok": bool, "count": int, "skipped": int, ...}`。
推荐用基类提供的 `split_new()` / `load_delivered()` / `save_delivered()` 实现幂等。

### 插件契约、`plugin_sdk` 与插件管理器（Phase 3）

数据源与财务出口共用一套插件底座：

- **清单与 Schema 纯模型**（`costhub/core/plugins.py`）：`PluginManifest` 强校验
  `id` / `kind` / `entrypoint`；`FieldSchema` 声明字段原语
  （`string`/`number`/`boolean`/`url`/`select`/`secret`/`kv_map`/`json`）；
  `validate_config_schema()` / `mask_config_by_schema()` / `secret_keys_from_schema()`
  供后端设置校验与脱敏共用。
- **注册表来源追踪**（`costhub/core/registry.py`）：`Registry.register()` 支持
  `builtin` / `plugin_id` / `allow_override`，外部插件禁止静默覆盖已有项；
  `unregister()` / `unregister_by_plugin()` / `origin()` 支持安全摘除。
- **稳定 SDK**（`costhub/plugin_sdk.py`）：社区插件唯一需要 import 的模块，
  重导出 `BaseConnector` / `BaseIntegration` / `RawRecord` / `Expense` /
  `FieldSchema` / `PluginManifest` / `request_json` / `paginate` /
  `pick_granularity` / `http_post_json` / 错误与脱敏工具。
- **插件管理器**（`costhub/plugins.py`）：`PluginManager.load_all()` 双通道发现
  （`data/plugins/<id>/plugin.json` 目录 + `entry_points`）、`audit_plugin_source()`
  AST 审计（禁止 `sqlite3` / `costhub.hub` / `costhub.api` 等）、故障隔离、
  `enable()/disable()/check_plugin()`；状态记录在 `data/plugins/installed.json`。
- **启动加载**：`cli.py` 与 `api/app.py::create_app()` 启动时幂等调用
  `load_plugins(cfg)`；CLI 另有 `python -m costhub plugins list|enable|disable|check`。

### 社区插件市场与安全安装（Phase 5）

- **市场索引协议**：`index.json`（`schema_version` / `updated_at` / `plugins[]`，
  条目含 `id` / `kind` / `version` / `download_url` / `sha256` / `trust_level` /
  `permissions` 等）。`fetch_marketplace_index(cfg, force_refresh=False)` 拉取
  `config.plugins.registry_urls` 全部来源并按 `id` 合并去重，单源失败记入
  `errors` 后继续；结果缓存到 `<plugins.dir>/marketplace_cache.json`，默认 TTL 300s。
- **安全安装**：`install_from_zip()` 依次校验 ZIP 体积（10MB）、合法 ZIP、
  可选 `expected_sha256`、ZipSlip（绝对路径 / `..`）、符号链接、解压总大小、
  唯一 `plugin.json`、`PluginManifest` / `plugin_api_version`、
  `audit_plugin_source()` AST 边界、内置插件 / 注册名防覆盖，随后在
  `<plugins.dir>` 内原子替换目录（同 `plugin_id` 升级先备份旧目录，失败回滚）、
  写入 `installed.json` 并 `manager.reload()` 热加载。
- **市场安装**：`install_from_marketplace(cfg, plugin_id)` 查索引 → 下载 Release ZIP →
  强制校验 `sha256`，并校验清单 `id` / `kind` 与索引条目一致 → 调用 `install_from_zip()`。
  索引源与下载 URL（含重定向目标）仅允许 `http/https`，`homepage` 非 HTTP(S) 会被置空。
- **卸载与引用检查**：`uninstall_plugin(cfg, plugin_id, force=False)` 扫描
  `accounts.json` 的 `connector` 与 `targets.json` 的 `integration` 引用；
  未传 `force=True` 且仍有引用时返回 `{"ok": false, "references": [...]}` 不修改任何文件，
  确认后从注册表摘除并删除插件目录与状态记录。
- **Web / API**：顶部「插件市场」提供已安装 / 社区市场 / 上传私有插件三视图；
  `/api/plugins*` 全部受登录鉴权保护，私有上传受 `plugins.allow_unverified_zip`
  与大小限制控制。社区示例见 `examples/plugins/`，开发与上架流程见
  `docs/插件开发指南.md`。

---

## 5. 存储

SQLite（WAL 模式），单文件，默认 `data/costhub.db`。

| 表 | 用途 | 唯一键 |
|---|---|---|
| `expenses` | 标准化后的费用明细（含 `source_id` / `attributes` / `ledger_status` / `first_run_id` / `last_run_id`） | `UNIQUE(dedup_key)` |
| `usage_facts` | 用量事实（token / 请求数等），**不是费用** | `UNIQUE(dedup_key)` |
| `balance_snapshots` | 账户余额快照，**不是费用** | `UNIQUE(dedup_key)` |
| `collect_runs` | 采集日志 | 无 |
| `bill_archives` | 账单归档清单 | `UNIQUE(source, account, period, granularity, kind)` |
| `reconciliations` | 对账结果 | `UNIQUE(source, account, period, granularity)` |
| `anomalies` | 异常检测结果 | 无（按 `dedup_key + kind` 覆盖写） |
| `users` | 管理员账户（PBKDF2-HMAC-SHA256 散列 + 盐） | `username` 唯一 |
| `auth_sessions` | 登录会话（只存 token 的 SHA-256 摘要） | `token_hash` 主键 |
| `deliveries` | 下游多目标投递幂等账本（`target_id` / `integration` / `dedup_key` / `status` / `external_id` / `message` / `delivered_at`） | `UNIQUE(target_id, dedup_key)` |
| `schema_version` | 结构版本（v1 基础结构、v2 事实分表与快照列、v3 `deliveries`） | `version` 主键 |

写库统一走 `INSERT ... ON CONFLICT(dedup_key) DO UPDATE`，所以：

- 重复采集 → 行数不变，金额更新（出账延迟 / 退款 / 重算自动修正）；
- 不会因为多采几次而膨胀。

所有查询默认只统计 `ledger_status='active'` 的行；`superseded` 旧行只在
`include_superseded=True` 的审计查询里出现。全量快照连接器（`full_snapshot=True`）
在同一 `source_id + 粒度 + [start,end]` 窗口重采时，会把本次没有出现的旧活跃行标成
`superseded`（软删），替代了旧的平台专用硬删除清理。

归档文件按 `来源/账号/日期` 分桶写成 JSON，文件名带粒度
`<period>.<granularity>.<kind>.json`，放在 `archive_dir`，一份原始（`raw`）、
一份标准化（`normalized`）。粒度必须进文件名与唯一键：DAY 与 MONTH 可能落在
同一个 `period`（当月 1 号），不区分会互相覆盖。

`users` / `auth_sessions` 是纯新增表，用 `CREATE TABLE IF NOT EXISTS` 建出，旧库打开时自动补齐。

---

## 6. HTTP API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查、库路径、最后采集时间 |
| GET | `/api/meta` | 账号、连接器、业务出口、供应商、分类、维度、日期范围、`default_granularity` |
| GET | `/api/summary` | 汇总：KPI + 趋势 + 按供应商/账号/分类拆分 |
| GET | `/api/records` | 明细分页（默认隐藏 0 金额行；行内带业务视角字段） |
| GET | `/api/export` | 导出 CSV（业务 9 列）/ JSONL |
| GET | `/api/reconcile` | 对账结果 |
| GET | `/api/anomalies` | 异常列表 |
| GET | `/api/archives` | 归档清单 |
| POST | `/api/collect` | 触发采集（`granularity` 省略时取配置默认值） |
| POST | `/api/push` | 推送到业务出口 |
| GET | `/api/auth/status` | 初始化/登录状态（免登录） |
| POST | `/api/auth/setup` / `login` / `logout` | 首次初始化/登录/登出（免登录） |
| GET | `/api/auth/me` | 当前登录用户 |
| POST | `/api/auth/password` | 修改登录密码 |
| GET/PUT | `/api/settings` | 读取/更新脱敏后的配置与账号视图 |
| POST/DELETE | `/api/settings/accounts*` | 账号增删改、默认账号、凭证检查 |
| POST/DELETE | `/api/settings/integrations*` | 业务出口配置增改与停用 |
| GET | `/api/targets` | 多实例财务目标列表（按出口 `config_schema` 脱敏） |
| PUT/DELETE | `/api/targets/{target_id}` | 新增 / 更新 / 删除财务目标（`scope` 与 `options` 校验、secret 掩码保留） |
| POST | `/api/targets/{target_id}/push` | 触发目标投递（`start` / `end` / `dry_run` / `force`） |
| GET | `/api/deliveries` | 投递账本日志（`target_id` / `status` / `limit`，按目标隔离） |
| GET | `/api/plugins` | 已安装插件（内置 + 外部，含状态 / 版本 / 信任等级 / `used_by` 引用计数） |
| GET | `/api/plugins/marketplace` | 社区插件市场目录（`kind` / `q` / `refresh=1`） |
| POST | `/api/plugins/install` | 从市场安装 / 升级插件（强制校验 SHA256） |
| POST | `/api/plugins/upload` | 上传私有插件 ZIP（受 `allow_unverified_zip` 与 10MB 限制） |
| POST | `/api/plugins/{plugin_id}/enable` / `disable` / `check` | 插件启停与在线静态审计 / 自检 |
| DELETE | `/api/plugins/{plugin_id}` | 卸载外部插件（`?force=1`；被引用时 409 + 引用列表） |

`/api/summary` 除了新字段，还保留了一组**兼容旧看板**的别名键
（`series` / `total` / `currency` / `by_dimension`），
这样老前端不用改也能跑。

`/api/meta` 与 `/api/settings` 透出连接器和业务出口的完整 `config_schema`、
`capabilities` 与 `delivery_mode`，**绝不下发密钥**。账号保存支持按连接器
`config_schema` 校验 / 脱敏专属参数，以及 `collect_granularity` /
`collect_dimensions` 采集偏好。前端通过通用 `config_schema` 动态表单渲染任意
源 / 出口插件配置（8 种字段类型，`secret` 支持“直接输入 / 环境变量名”切换），
并可在「财务目标」面板配置多目标、立即推送与查看投递记录。

除 `OPEN_API_PATHS`（健康检查、auth 状态/初始化/登录/登出）外，所有 `/api/*`
都要求已登录；未登录返回 401。登录失败按 IP+用户名限流（5 分钟 5 次）。
系统设置接口对密钥/请求头等敏感值返回掩码 `••••••`，提交时回传掩码表示保持不变。

### 粒度参数

| 端点 | 参数 | 语义 |
|---|---|---|
| `/api/summary` | `granularity` | 「想要」语义（`DAY` / `MONTH`，缺省 `DAY`，没有就回退）；返回体里的 `granularity_rows` 是实际行粒度 |
| `/api/records` | `granularity` | 硬过滤（留空 = DAY + MONTH 都给） |
| `/api/export` | `granularity` | 硬过滤（同上） |
| `/api/push` | `granularity`（请求体） | 硬过滤：只投递该粒度的费用 |

`/api/records` 返回的 `total` 由 `hub.count_records()` 计算，
与 `items` 用**同一组过滤条件**（详见 §3.2「分页 total 的坑」）。

---

## 7. 从旧库迁移

```bash
python -m costhub migrate
```

| 旧（`cost_records`） | 新（`expenses`） |
|---|---|
| `dimension == 'TOTAL'` 的伪合计行 | `record_type='total'` |
| 其余行 | `record_type='detail'` |
| `amount` + `currency` | `amount` + `currency` + `exchange_rate` + `amount_base` |
| `(source, account, date, granularity, dimension, group_key)` 唯一键 | `dedup_key` 唯一键 |
| `group_key` | `item` + `dimensions` |

迁移只读老表、只写新表，可重复执行。

### 7.1 库结构版本

结构升级统一由 `costhub/hub/migrations.py` 的 `schema_version` 与有序 `MIGRATIONS`
管理，`hub.db.init_db()` 打开库时幂等应用：

| 版本 | 内容 |
|---|---|
| v1 | 基础结构：`expenses` / `collect_runs` / `bill_archives` / `reconciliations` / `anomalies` / `users` / `auth_sessions`，并补齐旧库缺列与归档唯一索引 |
| v2 | 事实分表 `usage_facts` / `balance_snapshots`；`expenses` 增加 `source_id` / `attributes` / `ledger_status` / `first_run_id` / `last_run_id` 与索引 `idx_expenses_source_status` |
| v3 | 多实例财务目标投递幂等账本 `deliveries` 与索引 `idx_deliveries_target_key` / `idx_deliveries_target_status` |

空库初始化、从 v1/v2 升级、重复执行都已覆盖（`tests/test_phase2.py` / `tests/test_phase4_targets.py`）。本项目不保留历史
账单数据，若需要可直接删库重建；业务出口 sidecar（`*.state.json`）不改写旧键。
