# CostHub · 多数据源费用归集

把散落在各个平台的 AI / 云 / SaaS 账单，**采集 → 标准化 → 管理 → 分发**到你要用的地方。

```
第一层 数据源连接器      第二层 数据标准化      第三层 费用管理中心      第四层 业务出口
Connectors             Normalization          Expense Hub            Integration
─────────────────────────────────────────────────────────────────────────────────────────────
Alibaba Bailian   ─┐                        ┌─ 去重 dedup           ┌─ 个人记账系统 personal
DeepSeek          ─┤   RawRecord ──► Expense ┼─ 核对 reconcile       ├─ 企业财务系统 enterprise
OpenAI            ─┤   (厂商原样)  (统一口径)┤─ 异常检测 anomaly     ├─ Excel           excel
AWS               ─┤                        ├─ 费用分类 classify    ├─ API             api
Stripe            ─┤                        ├─ 落库 / 幂等 upsert   └─ 数据分析        analytics
火山引擎          ─┤                        ├─ 账单归档 archive      + 自定义出口     custom_webhook /
腾讯云            ─┤                                                custom_tabular
SaaS              ─┘
```

- **一个库**收所有供应商的花费，按基准币（默认 CNY）统一汇总。
- **采集幂等**：同一个 `dedup_key` 重复采集只更新，不会重复计费。
- **口径统一**：合计行（`record_type='total'`）只用于对账；汇总一律只算明细行（`detail`），杜绝重复计算。
- **凭证不落库**：密钥优先从环境变量 / CLI profile 读取，`accounts.json` 已被 `.gitignore` 排除。

---

## 目录

- [快速开始](#快速开始)
- [演示脚本](#演示脚本)
- [命令一览](#命令一览)
- [配置](#配置)
- [第一层：数据源连接器](#第一层数据源连接器)
- [第二层：数据标准化](#第二层数据标准化)
- [第三层：费用管理中心](#第三层费用管理中心)
- [第四层：业务出口](#第四层业务出口)
- [插件系统（双端插件化）](#插件系统双端插件化)
- [看板与 HTTP API](#看板与-http-api)
- [口径约定（防重复记账）](#口径约定防重复记账)
- [安全](#安全)
- [开发与测试](#开发与测试)
- [从旧版迁移](#从旧版迁移)

---

## 快速开始

```bash
pip install -r requirements.txt        # 全量依赖（开发 / 测试 / 部署）
# 部署最小集（不含 pytest）：pip install -r requirements.deploy.txt

# 1) 生成配置模板
python -m costhub init

# 2) 编辑 accounts.json：填账号 + 凭证来源；编辑 config.json：填业务出口

# 3) 看凭证是否就绪（只显示来源，绝不打印密钥）
python -m costhub accounts

# 4) 采集入库
python -m costhub collect --all-accounts --start 2026-12-01 --end 2026-12-19

# 5) 启动看板
python -m costhub serve --port 8000      # http://127.0.0.1:8000/
```

首次打开看板会进入「初始化系统」：创建管理员账户后自动登录；之后所有 `/api/*`
（除登录/健康检查白名单外）都需要登录态。账号与业务出口也可以在看板「系统设置」里维护。

## 演示脚本

`demos/` 下有 10 个可独立运行的演示脚本，覆盖四层数据流、看板/HTTP API 与社区插件；
全部使用虚构数据与 `demos/out/` 隔离目录，不需要真实凭证：

```bash
python demos/demo01_offline.py    # 单个演示
python demos/run_all.py           # 依次运行全部 10 个
```

清单、覆盖层与运行说明见 [demos/README.md](demos/README.md)。

前端重构的 10 个设计方向还提供了可直接打开的静态 HTML 演示：
`demos/ui/index.html`（浏览器打开即可对比，mock 数据，不连后端）。

---

## 命令一览

| 命令 | 层 | 作用 |
|---|---|---|
| `init` | — | 生成 `config.json` / `accounts.json` 模板（`--force` 覆盖） |
| `connectors` | L1 | 列出所有数据源连接器及其支持的维度 |
| `integrations` | L4 | 列出所有业务出口及其必填参数 |
| `accounts` | — | 列出账号与凭证状态（不打印密钥） |
| `collect` | L1→L3 | 采集入库：`--connector --account/--all-accounts --start --end --granularity --dimensions` |
| `summary` | L3 | 汇总：`--granularity --start --end --source --vendor --account --category --json` |
| `records` | L3 | 明细分页：`--limit --offset --record-type --granularity --json` |
| `reconcile` | L3 | 查看对账结果（合计行 vs 明细行） |
| `anomalies` | L3 | 查看异常检测结果（`--kind spike / missing_total / ...`） |
| `archives` | L3 | 查看账单归档清单 |
| `export` | L3 | 导出明细：`--format csv\|jsonl --out out/cost.csv --granularity` |
| `push` | L4 | 推送到业务出口或财务目标：`--integration <名字> [--option k=v] [--granularity]` 或 `--target <目标id> [--dry-run] [--force]` |
| `migrate` | L3 | 把老库 `cost_records` 迁移到 `expenses` |
| `serve` | — | 启动看板 / API：`--host --port --reload` |

全局筛选参数（`summary` / `records` / `export` / `push` 通用）：

```
--start / --end        日期区间 YYYY-MM-DD
--source               数据来源（连接器名，如 openai）
--vendor               统一供应商（aliyun_bailian / deepseek / openai / aws / stripe / volcengine / tencent_cloud / saas）
--account              账号名
--fee-type             费用类型（usage / postpaid / subscription ...）
--category             费用分类（ai_inference / saas_subscription ...）
--record-type          detail（默认）| total（厂商合计行）
```

### `--granularity` 有两套语义

`DAY` 和 MONTH 是**两套独立数据**（详见[口径约定](#口径约定防重复记账)）。
因此 `--granularity` 在不同命令上含义不同：

| 命令 | 语义 | 留空 | `--granularity DAY` / `MONTH` |
|---|---|---|---|
| `summary` | **「想要」** | 默认 `DAY` | 要的那套不存在时**自动回退**到另一套（库里只有 MONTH 时，`--granularity DAY` 就按 MONTH 统计） |
| `records` / `export` / `push` | **「硬过滤」** | DAY 和 MONTH **都返回** | **严格只给**那一个粒度 |

```bash
python -m costhub summary  --granularity MONTH      # 自动回退，输出里会标「粒度=MONTH」
python -m costhub records --granularity DAY         # 只出 DAY 的行
python -m costhub export  --granularity MONTH --out out/month.csv
python -m costhub push    --integration excel --granularity DAY
```

`summary` 的输出第一行会写明实际用的粒度（`DAY` / `MONTH` / `DAY->MONTH`，
最后一种表示「库里只有日明细，本次按月上卷统计」）；发生回退时还会额外标一行粒度
（`行粒度=DAY`），提醒你这次统计的是哪套数据。

`/api/summary` 的返回体里同样有两个字段：

| 字段 | 含义 |
|---|---|
| `granularity` | 标签：`DAY` / `MONTH` / `DAY->MONTH`（可能是回退） |
| `granularity_rows` | **实际参与统计的行粒度**：`DAY` 或 `MONTH`（库为空时为空串） |

看板用 `granularity_rows` 给明细表做硬过滤，保证 KPI 和明细列表是同一套数据。

环境变量覆盖（`COSTHUB_` 前缀）：

```
COSTHUB_DB_PATH  COSTHUB_ACCOUNTS_FILE  COSTHUB_TARGETS_FILE  COSTHUB_ARCHIVE_DIR
COSTHUB_GRANULARITY  COSTHUB_BASE_CURRENCY
```

`COSTHUB_REGION` / `COSTHUB_ENDPOINT` / `COSTHUB_LOCALE` / `COSTHUB_TOP_NUM` /
`COSTHUB_DIMENSIONS` / `COSTHUB_DATA_START_DATE` 仅为兼容旧配置保留，只对
`aliyun_bailian` 生效；新连接器请使用下面的 `connectors.<name>` 分节或账号配置。

---

## 配置

`config.json` 按四层分组。连接器专属默认参数由连接器类自己声明；需要覆盖时，
优先写在 `connectors.<连接器名>` 分节里（或直接写在 `accounts.json` 的账号配置里）：

```jsonc
{
  "db_path": "data/costhub.db",
  "accounts_file": "accounts.json",
  "targets_file": "targets.json",
  "archive_dir": "data/archive",
  "granularity": "DAY",

  // 第一层：按连接器名分组的默认参数（账号配置的同名字段会覆盖这里）
  "connectors": {
    "aliyun_bailian": {
      "region": "cn-beijing",
      "dimensions": ["API_KEY_DETAIL"],
      "max_drill_calls": 60
    },
    "volcengine": {
      "region": "cn-beijing",
      "page_size": 300
    },
    "tencent_cloud": {
      "region": "ap-guangzhou",
      "amount_field": "Cost",
      "currency": "CNY"
    }
  },
  // 旧版兼容：顶层 / connector 分节里的百炼默认值只对 aliyun_bailian 生效
  "connector": {},

  // 第二层：标准化规则
  "normalization": {
    "base_currency": "CNY",
    "amount_precision": 6,
    "fx": { "rates": { "CNY": 1.0, "USD": 7.1, "EUR": 7.75 } },
    "vendor_aliases": {},     // 自定义供应商别名
    "fee_type_aliases": {},   // 自定义费用类型别名
    "category_aliases": {}    // 自定义分类别名
  },

  // 第三层：费用管理中心
  "hub": {
    "archive": true,
    "vendor_categories": {},   // 可按 vendor 覆盖默认分类
    "reconcile_tolerance": 0.01,
    "reconcile_tolerance_ratio": 0.001,
    "spike_multiplier": 5.0,
    "spike_min_samples": 5
  },

  // 第四层：业务出口
  "integrations": {
    "excel":      { "enabled": true,  "path": "out/costhub.xlsx" },
    "personal":   { "enabled": false, "path": "out/personal.csv" },
    "enterprise": { "enabled": false, "path": "out/enterprise.csv", "cost_center": "" },
    "analytics":  { "enabled": true,  "path": "out/analytics.json" },
    "api":        { "enabled": false, "url": "https://example.com/api/costs", "token_env": "MY_API_TOKEN" },
    "custom_webhook": {
      "enabled": false, "url": "https://finance.example.com/api/vouchers",
      "auth_type": "bearer", "auth_secret_env": "FINANCE_API_TOKEN",
      "field_mapping": { "voucher_date": "period", "amount": "amount_base",
                         "dept": "attributes.project", "subject": "mapped_subject" },
      "account_mapping": { "ai_inference": "6602.01-AI算力费" }
    },
    "custom_tabular": {
      "enabled": false, "path": "out/vouchers.csv", "format": "csv",
      "granularity": "MONTH", "include_bom": true
    }
  },

  "server": { "host": "127.0.0.1", "port": 8000 }
}
```

`accounts.json` 描述「数据源接入点」。一个账号 = 一个接入点，用 `connector` 字段指明走哪个连接器：

> 账号可按连接器的 `config_schema` 保存专属参数（放在 `options` 或顶层均可），
> 还可保存 `collect_granularity` / `collect_dimensions` 作为账号级采集偏好（优先级：
> CLI/API 显式参数 > 账号偏好 > 全局默认）。Web 设置页按 Schema 自动渲染表单。

```jsonc
{
  "default": "prod",
  "accounts": {
    "prod": {
      "description": "阿里云 RAM 子账号 - 只读账单",
      "connector": "aliyun_bailian",
      "ak_env": "ALIBABA_CLOUD_ACCESS_KEY_ID",
      "sk_env": "ALIBABA_CLOUD_ACCESS_KEY_SECRET",
      "region": "cn-beijing"
    },
    "ds":  { "description": "DeepSeek 开放平台", "connector": "deepseek", "api_key_env": "DEEPSEEK_API_KEY" },
    "oa":  { "description": "OpenAI 组织",       "connector": "openai",  "api_key_env": "OPENAI_API_KEY",
             "organization_id": "org-xxxxxxxx" },
    "aws": { "description": "AWS IAM 用户",      "connector": "aws",    "access_key_id_env": "AWS_ACCESS_KEY_ID",
             "access_key_secret_env": "AWS_SECRET_ACCESS_KEY", "region": "us-east-1" },
    "st":  { "description": "Stripe 账号",       "connector": "stripe", "api_key_env": "STRIPE_API_KEY" },
    "volc":{ "description": "火山引擎账单",       "connector": "volcengine",
             "access_key_id_env": "VOLCENGINE_ACCESS_KEY_ID",
             "access_key_secret_env": "VOLCENGINE_ACCESS_KEY_SECRET", "region": "cn-beijing" },
    "tc":  { "description": "腾讯云账单",         "connector": "tencent_cloud",
             "access_key_id_env": "TENCENTCLOUD_SECRET_ID",
             "access_key_secret_env": "TENCENTCLOUD_SECRET_KEY", "region": "ap-guangzhou" },
    "saas":{ "description": "SaaS 手工账单目录",  "connector": "saas",   "statements_dir": "statements" }
  }
}
```

- 凭证解析委托给对应连接器：通用连接器支持 `api_key_env` / `token_env` /
  `access_key_id_env` + `access_key_secret_env`；阿里云百炼还支持 `profile` /
  `credentials_file`；本地文件型连接器（如 `saas`）无需凭证。**不会**静默回落读取
  默认环境变量（如 `ALIBABA_CLOUD_ACCESS_KEY_ID`）：用环境变量就必须在账号里
  显式写 `ak_env` / `sk_env` / `api_key_env` 等字段。
- 除凭证与元字段外的任意连接器专属配置（如 OpenAI 的 `source`、`timeout`）都会透传给
  连接器的 `options`，也可以放在账号配置的 `options` 对象里，不再依赖共享白名单。
- 账号里出现 `access_key_id` 不会被误判成某个平台，凭证始终由 `connector` 指定的插件解析。
- 看板「系统设置」按连接器声明的 `credential_modes` 渲染凭证方式，不再对百炼写死：
  百炼保留 `env`（`ak_env`/`sk_env`）/ `profile` / `ini` / `ak` 四种；AWS、火山、
  腾讯云等 AK/SK 厂商用 `ak_env`（`access_key_id_env` + `access_key_secret_env`）或 `ak`；
  API Key 类用 `api_key_env` / `api_key`。

---

## 第一层：数据源连接器

连接器只做一件事：**把厂商的原始响应翻译成 `RawRecord`**。原始字段一律保留在 `raw` 里，
不做任何改写——改写是第二层的事。

```bash
python -m costhub connectors
```

| 连接器 | vendor | 取数方式 | 凭证 |
|---|---|---|---|
| `aliyun_bailian` | `aliyun_bailian` | Model Studio `GetBillingOverview` / `GetBillingTrend` | AccessKey（AK/SK，ACS3 签名） |
| `deepseek` | `deepseek` | 余额接口 + CSV 账单文件 + 余额快照 | API Key |
| `openai` | `openai` | `/v1/organization/costs`、`/v1/organization/usage/*` | API Key（+ `organization_id`） |
| `aws` | `aws` | Cost Explorer（内置 SigV4 签名） | AWS IAM AK/SK（可选 session token） |
| `stripe` | `stripe` | 发票 API（自动处理最小货币单位） | API Key |
| `volcengine` | `volcengine` | 火山引擎 `ListBillDetail`（内置 Volc-SigV4 签名） | AK/SK（`access_key_id_env` + `access_key_secret_env` 或明文） |
| `tencent_cloud` | `tencent_cloud` | 腾讯云 `DescribeBillDetail`（内置 TC3-HMAC-SHA256 签名） | SecretId/SecretKey（`access_key_id_env` + `access_key_secret_env`，兼容 `secret_id_env` / `secret_key_env`） |
| `saas` | `saas` | 本地 CSV/JSON 账单目录，或固定订阅额 | 无（读本地文件） |

### 火山引擎 / 腾讯云连接器（Phase 6）

两个官方云厂商连接器只依赖标准库完成签名与 HTTP，能力声明一致：

| 项目 | 火山引擎 `volcengine` | 腾讯云 `tencent_cloud` |
|---|---|---|
| 接口 | `POST https://billing.volcengineapi.com/`，`Action=ListBillDetail`，`Version=2022-01-01` | `POST https://billing.tencentcloudapi.com/`，`Action=DescribeBillDetail`，`Version=2018-07-09` |
| 签名纯函数 | `build_volc_signed_headers()`（Volc-SigV4 / HMAC-SHA256） | `build_tc3_headers()`（TC3-HMAC-SHA256） |
| 查询窗口 | 按自然月自动拆分（`BillPeriod=YYYY-MM`，`DAY`→`GroupPeriod=1`，`MONTH`→`GroupPeriod=0`） | 按自然月自动拆分（`MONTH` 传 `Month=YYYY-MM`，`DAY` 传单月 `BeginTime`/`EndTime`） |
| 翻页 | `Limit=300` + `Offset` 递增，触顶写 warning | `Limit=300` + `Offset` 递增，透传 `Context` 游标，触顶写 warning |
| 金额 | 优先 `PayableAmount`，回退 `AfterDiscountAmount`；`Currency` 默认 `CNY` | 按 `amount_field` 取 `Cost`（默认）或 `CashPayAmount`；`currency` 默认 `CNY` |
| 费用类型 | `BillingMode`：`PrePaid`→`prepaid`、`PostPaid`→`postpaid` | `PayMode`：`prePay`→`prepaid`、`postPay`→`postpaid` |
| 规范属性 | `PRODUCT`→`service`、`PROJECT`→`project`、`REGION`→`region`、`INSTANCE_ID`→`instance` | `BUSINESS_CODE`→`service`、`PRODUCT_CODE`→`sku`、`PROJECT`→`project`、`REGION`→`region`、`INSTANCE_ID`→`instance` |
| 身份与快照 | `txn_scope="account"`、`full_snapshot=True`、不产出合计行；`transaction_id` 以 `BillID` 为前缀并附带粒度 / 日期 / 币种 / 计费项与维度摘要，原始 `BillID` 保留在 `raw` | 同左；`TransactionId` 同样附带粒度 / 日期 / 币种、组件内容（含 0/1 条 `ComponentSet`）与维度摘要，原始 `TransactionId` 保留在 `raw` |

配置 Schema 由连接器类声明（`region` / `endpoint` / `page_size` / `timeout`，腾讯云另有
`amount_field` 与 `currency`），设置页自动渲染；凭证通过账号显式配置，不静默回落默认环境变量。
腾讯云连接器兼容 `secret_id_env` / `secret_key_env`（以及明文 `secret_id` / `secret_key`），
但 Web 设置页推荐统一使用 `access_key_id_env` / `access_key_secret_env`。

### 阿里云百炼的可用维度

百炼 OpenAPI 一次只能按一个维度分组，所以 `dimensions` 是列表而非字典。默认使用复合维度
`API_KEY_DETAIL`（Key × 业务类型 × 基础模型）；旧配置里的
`MAAS_TYPE + BASE_MODEL + API_KEY_ID` 三件套会自动合并成它，避免同一笔钱被拆成三套对不上的明细：

| 维度 | 说明 |
|---|---|
| `MAAS_TYPE` | 业务类型：`inference` / `training` / `model_units` / `capacity_reserved` |
| `BASE_MODEL` | 基础模型，如 `qwen-plus` |
| `API_KEY_ID` | API Key ID（只给 ID，不给明文）——按 Key 分账用这个 |
| `API_KEY_DETAIL` | 复合维度：逐层下钻拿到 Key / 业务类型 / 基础模型，账本按三层业务字段展示；下钻请求数由 `max_drill_calls` 限制，TopN 截断差额补成「未拆分金额」 |
| `WORKSPACE_ID` | 业务空间 ID（最小分账单元） |
| `FEE_TYPE` | `billing` 账单费用 / `subscription` 订阅费用 |
| `CHARGE_TYPE` | `postpaid` 后付费 / `prepaid` 预付费 |
| `BUSINESS_REGION` / `SERVICE_SITE` / `ARTICLE_CODE` | 地域 / 服务站点 / 商品 Code |

### 百炼接口的几个硬限制（做自动记账必须知道）

1. **只支持查 2026-04-01 及之后的数据**。更早的历史只能去「阿里云费用与成本 → 账单详情」按产品名「大模型服务平台百炼」逐月导出 CSV。
2. **出账有延迟**：模型推理分钟级出账（2~10 分钟），批量推理/模型训练/知识库小时级出账。所以「今天」的数字要等一会儿才最终确定。
3. **当月账单有延迟**，最终以「阿里云费用与成本」为准。
4. 查询跨度限制：按分钟 ≤1 天、按小时 ≤7 天、**按天 ≤31 天**、按月 ≤12 个月。
5. `topNum` 最多 20，超出的分组合并成 `DIMENSION_GROUP_OTHERS_VALUE`。
6. 按量付费是「预占 + 月结」，**出账 ≠ 扣款**。

### 扩展一个连接器

继承 `BaseConnector`，声明元数据/能力并实现 `collect()`，注册即可；**不需要修改共享的
配置默认值、凭证解析、供应商/维度/分类词典**：

```python
from costhub.connectors.base import BaseConnector, register

@register("my_vendor")
class MyVendorConnector(BaseConnector):
    name = "my_vendor"
    vendor = "my_vendor"
    label = "我的供应商"
    supports_dimensions = True
    default_options = {"region": "cn-beijing", "timeout": 30}
    default_dimensions = ["PROJECT"]
    capabilities = {
        "granularities": ["DAY", "MONTH"],
        "emits_total": False,
        "record_kinds": ["cost"],
        "data_start_date": None,
    }
    vendor_aliases = {"我的供应商": "my_vendor", "my-vendor": "my_vendor"}
    dimension_catalog = [{"code": "PROJECT", "name": "项目"}]
    default_category = "cloud_infra"
    credential_fields = ["api_key"]
    default_api_key_env = "MY_VENDOR_API_KEY"
    # 多厂商语义声明（Phase 2）：
    txn_scope = "account"       # 交易号是否只在账号内唯一（文件型/SaaS 用 account）
    full_snapshot = True        # 是否按窗口返回全量快照（重采后旧行会被 superseded）
    dimension_mapping = {"PROJECT": "project", "REGION": "region"}
    credential_modes = ["ak_env", "ak"]   # 设置页据此渲染凭证方式（无需改前端）

    def collect(self, start, end, granularity="DAY", dimensions=None):
        for row in self._fetch(start, end):
            yield RawRecord(
                connector=self.name, vendor=self.vendor, account=self.account,
                occurred_at=row["ts"], amount=row["amount"], currency=row["cur"],
                transaction_id=row["id"], fee_type="usage", item=row["sku"],
                granularity=granularity, record_type=RECORD_TYPE_DETAIL, raw=row,
            )
```

注册表见 `costhub/core/registry.py`，连接器基类见 `costhub/connectors/base.py`。
需要专属凭证链（如 OIDC / profile）时，覆盖
``BaseConnector.resolve_credentials(spec, name)`` 类方法即可；返回扁平 dict 并带
不含密钥的 ``source`` 说明。

---

## 第二层：数据标准化

把 `RawRecord` 翻译成 `Expense`——**全系统唯一的数据形状**。统一六件事：

| 统一项 | 落到哪个字段 | 说明 |
|---|---|---|
| 币种 | `currency` / `exchange_rate` / `amount_base` | 原币金额保留在 `amount`；`amount_base` 是按 `base_currency` 折算后的金额 |
| 时间 | `occurred_at` / `period` / `granularity` | `occurred_at` 是带时区的时刻；`period` 是该粒度下的周期键（DAY=`2026-12-01`，MONTH=`2026-12-01`） |
| 金额 | `amount` / `amount_base` / `tax_amount` / `pretax_amount` | 含税 / 不含税 / 税额分别存放 |
| 供应商 | `vendor` | 别名表 `normalization.vendor_aliases` 归一 |
| 费用类型 | `fee_type` | 别名表 `normalization.fee_type_aliases` 归一 |
| 交易编号 | `transaction_id` / `dedup_key` | 有交易编号的用它；没有的用业务字段哈希兜底 |

### 去重键 `dedup_key`

```
有 transaction_id：  sha256("txn|<source>|<transaction_id>")[:32]
没有 transaction_id： sha256("biz|<source>|<账号>|<周期>|<粒度>|<类型>|<条目>|<币种>|<维度>")[:32]
```

`source` 参与哈希，所以不同供应商的同一个 `transaction_id` 不会互相覆盖。

没有交易编号时，业务字段哈希里**包含币种**：同一个周期、同一个条目如果分别以 CNY 和
USD 上报，它们是两笔不同的消费，不能因为业务字段相同就互相覆盖。

### 事实类型分诊（cost / usage / balance）

连接器用 `RawRecord.kind` 标明事实类型，标准化层按类型路由，**不再把所有东西都塞进
`expenses`**：

| kind | 产出 | 落库表 | 说明 |
|---|---|---|---|
| `cost` | `Expense` | `expenses` | 费用主表，参与汇总 / 对账 / 异常 / 出口 |
| `usage` | `UsageFact` | `usage_facts` | token / 请求数等用量，不产生 0 元费用、不触发对账误报 |
| `balance` | `BalanceSnapshot` | `balance_snapshots` | 账户余额快照，不是花费 |

`Normalizer.normalize_batch()` 一次分诊三类；`ExpenseHub.collect()` / `import_records()`
都走它。`RawRecord.feed` 用来区分同一连接器下的取数流，参与接入点 `source_id`
（`connector:account[:feed]`）。

`Expense` 新增两个 Phase 2 字段：`source_id`（接入点）与 `attributes`（按连接器
`dimension_mapping` 映射出的 `api_key` / `model` / `service` / `region` 等规范属性，
业务账本优先读它）。

### 汇率

默认汇率表在 `costhub/normalization/currency.py`（`DEFAULT_RATES_TO_CNY`），
可以在 `config.json` 的 `normalization.fx.rates` 里覆盖：

```json
{ "normalization": { "fx": { "rates": { "USD": 7.15, "EUR": 7.8 } } } }
```

**所有汇总一律走 `amount_base`**，绝不跨币种直接相加 `amount`。
税额和不含税金额在汇总时同样要乘 `exchange_rate`——这一点很容易写错，已在 `hub/query.py` 里处理。

---

## 第三层：费用管理中心

`ExpenseHub` 是第三层的编排入口，负责去重、核对、异常检测、分类、落库、归档。

```python
from costhub.config import Config
from costhub.hub import ExpenseHub

cfg = Config.load()
hub = ExpenseHub(db_path=cfg.db_path, config=cfg.data)
result = hub.collect("openai", account="oa", start="2026-12-01", end="2026-12-19")
print(result.to_dict())
hub.close()
```

### 落库与幂等

SQLite（WAL 模式），`expenses` 表上有 `UNIQUE(dedup_key)`，写入用
`INSERT ... ON CONFLICT(dedup_key) DO UPDATE`。所以：

- 重复采集同一批数据 → 行数不变，只更新金额（出账延迟导致的修正会自动覆盖）；
- 出账延迟、退款、重算造成的金额变化 → 覆盖写，不会多出一条。

`expenses` 还带接入点与账本列：`source_id`、`attributes`、`ledger_status`
（`active` / `superseded`）、`first_run_id` / `last_run_id`。查询默认只取
`ledger_status='active'`；审计排查可显式 `include_superseded=True`。

**全量快照替换**：连接器声明 `full_snapshot=True`（百炼 / AWS / 火山引擎 / 腾讯云等按窗口返回全量快照的
平台）时，同一 `source_id + 粒度 + [start,end]` 窗口内、本次运行没再出现的旧活跃行会被
标成 `superseded`（软删，不物理删除）。厂商重算或 TopN 变化后旧行自动退场，
不再需要任何平台专用清理逻辑。

事实分表：用量进 `usage_facts`、余额进 `balance_snapshots`，各自 `UNIQUE(dedup_key)`，
重复采集同样幂等覆盖。

### 核对（reconcile）

在**同一个** `(source, account, period, granularity)` 内：

```
合计行金额（record_type='total'）  ==  明细行金额之和（record_type='detail'）  →  ok
差额超过容差                                                            →  mismatch
有明细但没有合计行                                                       →  missing_total
```

容差：绝对差 ≤ `hub.reconcile_tolerance`（默认 0.01）**或**相对差 ≤ `hub.reconcile_tolerance_ratio`（默认 0.001）即通过。

**DAY 和 MONTH 是两套独立数据，核对时绝不混在一起比。** 这正是老版本 double count 的根源。

结果会持久化到 `reconciliations` 表，`collect()` 和 `import_records()` 两条路径都会写。

核对与异常检测在落库与快照替换之后，按本批受影响的 `(source_id, account, period,
granularity)` **从库里读取活跃行重算**，而不是只看本批记录。这样「合计和明细分两次采」
不会再误报 `missing_total`，尖峰检测也能看到历史样本。

### 异常检测（anomaly）

| 类型 | 触发条件 |
|---|---|
| `spike` | 同一供应商下，单笔金额远超该组中位数（`hub.spike_multiplier` 倍，默认 5×；样本数需 ≥ `hub.spike_min_samples`，默认 5） |
| `missing_total` | 某周期有明细但没有合计行，无法做总额核对 |
| `period_mismatch` | 同一 `(来源, 账号, 周期)` 出现多个币种 |
| `amount_missing` | 厂商没给金额，按 0 入账 |
| `zero_amount` / `negative_amount` | 金额为 0 / 为负（可能是退款） |
| `currency_missing` | 币种缺失，可能被按基准币入账 |
| `time_missing` | 时间缺失，已用当前时间占位 |
| `transaction_id_synthesized` | 厂商未提供交易编号，已按业务字段生成 |

结果持久化到 `anomalies` 表，同一 `(dedup_key, kind)` 只保留最新一条。

### 费用分类（classify）

按「供应商 + 费用类型 + 费用项」把每一笔归到 `CATEGORIES` 里的一类：

```
ai_inference      AI 推理
ai_training       AI 训练
ai_platform       AI 平台订阅
cloud_infra       云基础设施
saas_subscription SaaS 订阅
payment           支付与手续费
tax               税费
other             其它
```

判定顺序：厂商自带的分类优先 → 关键字匹配 → 费用类型 → 供应商兜底 → `other`。
`classify_all(..., mark=True)` 会在 `flags` 里留下分类依据，方便回溯。

### 账单归档（archive）

每次采集会把**原始记录**和**标准化后的记录**各归档一份到 `archive_dir`，
文件名形如 `<period>.<granularity>.<kind>.json`，并在 `archives` 表里登记来源、
账号、周期、粒度、条数。粒度进文件名是为了让同一天的 DAY 与 MONTH 归档互不覆盖。
原始账单留档是长期对账的兜底。

---

## 第四层：业务出口

业务出口统一实现 `deliver(expenses, context) -> dict`，全部支持**幂等推送**：
输出目录旁会写一个 `<path>.state.json`，记录已推送的 `dedup_key`，重复推送不会产生重复行。

```bash
python -m costhub integrations
```

| 出口 | 产物 | 说明 |
|---|---|---|
| `personal` | `<path>.csv` + 文本流水账 | 个人记账系统；12 列中文表头（含「粒度」列），UTF-8 BOM（Excel 直接打开不乱码）；`mode` 可选 `csv` / `ledger_text` |
| `enterprise` | 总账 CSV + 凭证 JSON | 企业财务系统；借贷科目按 `category` 自动映射（`ai_inference`→`管理费用-AI服务`，`saas_subscription`→`管理费用-软件订阅`）；含「粒度」列；`mode` 可选 `file` / `webhook` |
| `excel` | `.xlsx`（`明细`/`汇总`/`说明` 三个 sheet） | 没装 `openpyxl` 时自动降级为同名 `.csv`；`汇总` 只统计明细行，**合计行按粒度各出一行**（DAY / MONTH 不可相加） |
| `api` | HTTP POST/PUT | 带 `Idempotency-Key` 头和 `idempotency_key` 字段；**按粒度拆批**，每个报文只含一种粒度并写明 `granularity`；支持 `batch_size` 分批、Token / API Key 鉴权 |
| `analytics` | `report.json` + `report.md` | 数据分析报告：趋势、Top 项、供应商份额、多币种分布；**一次只算一套粒度**，另一套记在 `excluded_other_granularity`，各粒度金额见 `by_granularity` |
| `custom_webhook` | HTTP POST/PUT 财务 API | 零代码自定义出口：`field_mapping` 把 Expenses 映射成任意 JSON 字段（支持 `attributes.*`、`mapped_subject` 科目映射）；**DAY/MONTH 按粒度拆批**（附 `X-CostHub-Granularity` 头），批请求带 `X-CostHub-Idempotency-Key`；部分失败返回/抛出精确已成功键，下次只补送失败批 |
| `custom_tabular` | 自定义列 CSV / XLSX | 零代码财务表格 / 凭证导出：`columns` 自定义表头与字段路径，`account_mapping` 分类→会计科目；`granularity` 指定时严格只导一套粒度；快照重复生成结果一致；无 `openpyxl` 时 xlsx 自动降级 csv |

推送：

```bash
python -m costhub push --integration excel --option path=out/book.xlsx
python -m costhub push --integration api   --option url=https://example.com/api/costs --option token_env=MY_TOKEN
python -m costhub push --integration excel --option path=out/book.xlsx --start 2026-12-01 --end 2026-12-31
python -m costhub push --integration excel --option path=out/day.xlsx --granularity DAY
python -m costhub push --target kingdee_cn
python -m costhub push --target finance_hook --dry-run
```

返回里 `count` 是本次真正写出的条数，`skipped` 是因为已经推过而跳过的条数。

### 第四层的粒度纪律

推给第四层的可能是一批 DAY + MONTH 混合的数据。第四层做任何聚合之前
必须先决定用哪一套，**绝不把两者加在一起**：

- `pick_granularity()`（`costhub/integrations/base.py`）按需挑一套，另一套原样返回给调用方；
- 逐行台本（`personal` / `enterprise`）带「粒度」列——否则月度行和恰好落在 1 号的
  日明细长得一样，没法判断哪些行可以相加；
- 聚合型出口（`excel` / `analytics`）要么按粒度分桶，要么在报告里显式说明漏了哪一套。

### 扩展一个业务出口

```python
from costhub.integrations.base import BaseIntegration, register

@register("my_erp")
class MyERP(BaseIntegration):
    name = "my_erp"
    label = "我的 ERP"

    def deliver(self, expenses, context):
        for e in expenses:
            ...  # 写进你的系统
        return {"ok": True, "count": len(expenses), "skipped": 0}
```

业务出口的项目内依赖限于本包和 `costhub.core`。默认用标准库，Excel 可按需加载 `openpyxl`。

### 多实例财务目标（`targets.json`）与投递幂等账本

同一个费用账本可同时投递到多个财务目标（金蝶 / 飞书 / 自研 ERP / Excel …），
每个目标在 `targets.json` 里用 `target_id` 独立配置出口、筛选范围与选项（示例见
[`targets.example.json`](targets.example.json)）：

```jsonc
{
  "targets": {
    "kingdee_cn": {
      "name": "国内主体-金蝶凭证",
      "integration": "custom_tabular",
      "enabled": true,
      "scope": { "accounts": ["prod"], "vendors": [], "categories": [],
                 "granularity": "MONTH", "record_type": "detail" },
      "options": { "path": "out/kingdee_voucher.csv",
                   "account_mapping": { "ai_inference": "6602.01-AI算力费" } }
    }
  }
}
```

- SQLite `deliveries` 表（schema v3）按 `(target_id, dedup_key)` 记录投递状态，
  目标之间互不影响；只有 `status='ok'` 的键会在重放时跳过，`failed` 可在重试时补送。
- `delivery_mode="append"`（默认，`custom_webhook` / `api` / `personal` / `enterprise`）
  是增量追加型；`delivery_mode="snapshot"`（`excel` / `analytics` / `custom_tabular`）
  是快照报表型，重复生成产物保持一致。
- 目标选项里 `secret` 字段支持 `*_env` 环境变量绑定：仅解析 Schema 显式声明的变量名，
  未设置时显式报错，**不静默回落**。
- 旧版 `config.json → integrations.<name>` 与 `--integration` 用法完全保留。

---

## 插件系统（双端插件化）

数据源（L1 连接器）与财务出口（L4 业务出口）共用**同一套插件契约**：一份
`plugin.json` 清单 + 一份 `config_schema` 字段协议 + 一个稳定公开的 `costhub.plugin_sdk`。
社区开发者只需 `import costhub.plugin_sdk`，无需触碰任何内部路径。

### 插件清单 `plugin.json`

```json
{
  "id": "costhub-connector-example",
  "name": "示例数据源",
  "version": "1.0.0",
  "kind": "connector",
  "entrypoint": "plugin:MyConnector",
  "plugin_api_version": 1,
  "author": "community",
  "description": "一句话说明支持什么账单 / 财务系统",
  "trust_level": "community",
  "config_schema": [
    { "key": "region", "label": "地域", "type": "string", "default": "cn-beijing" },
    { "key": "api_key", "label": "API Key", "type": "secret", "env_fallback": true, "group": "credential" }
  ]
}
```

- `kind`：`connector`（数据源）或 `integration`（财务出口）；
- `entrypoint`：`模块:类名`，类必须分别继承 `BaseConnector` / `BaseIntegration`；
- `config_schema`：支持的字段原语有 `string` / `number` / `boolean` / `url` / `select` /
  `secret` / `kv_map` / `json`；`secret` 字段在读取视图里一律掩码，`env_fallback=true`
  时允许只填 `<key>_env` 环境变量名。

纯模型与校验 / 脱敏工具见 `costhub/core/plugins.py`
（`PluginManifest` / `FieldSchema` / `validate_config_schema` / `mask_config_by_schema`）。

### 双通道发现与目录结构

`PluginManager`（`costhub/plugins.py`）支持两条发现通道：

1. **Obsidian 风格目录**：`data/plugins/<plugin_id>/plugin.json` + 入口模块；
2. **Python 包 entry_points**：社区包在自己的 `pyproject.toml` 里声明
   `[project.entry-points."costhub.connectors"]` 或 `[project.entry-points."costhub.integrations"]`。

```
data/plugins/
└── costhub-connector-example/
    ├── plugin.json
    └── plugin.py          # 定义 MyConnector，entrypoint 指向 plugin:MyConnector
```

加载状态记录在 `data/plugins/installed.json`（`enabled` / `source` / `sha256` 等）。

### 安全与故障隔离

- **AST 导入边界扫描**：第三方插件禁止导入 `sqlite3` / `_sqlite3` / `costhub.hub` /
  `costhub.api` / `costhub.normalization` / `costhub.accounts` / `costhub.targets` /
  `costhub.plugins`；
- **防覆盖**：外部插件不得覆盖内置插件或其它外部插件（注册表 `origin()` 追踪来源）；
- **故障隔离**：单个插件语法错、缺依赖、API 版本不兼容、重名冲突或越权导入，
  只把该插件记为 `status="error"`，绝不拖垮主进程；错误信息经 `redact_text` 脱敏。

### 命令行管理

```bash
python -m costhub plugins list            # 列出内置 + 外部插件（--json 输出 JSON）
python -m costhub plugins enable  <id>    # 启用外部插件
python -m costhub plugins disable <id>    # 禁用并从注册表摘除
python -m costhub plugins check   <id>    # 静态审计 + 元信息 / 脱敏自检
```

### 插件市场（Phase 5）

`costhub/plugins.py` 在插件内核之上提供完整的社区市场生命周期：

- **市场索引**：`fetch_marketplace_index(cfg, force_refresh=False)` 拉取
  `config.plugins.registry_urls` 指向的 `index.json` 并合并去重，结果缓存到
  `<plugins.dir>/marketplace_cache.json`（默认 TTL 300 秒）；单源不可达只记入
  `errors` 并继续使用其它源 / 旧缓存，不会拖垮页面。
- **安装 / 升级**：`install_from_zip(cfg, zip_path, expected_sha256=..., trust_level=..., source=...)`
  校验体积、SHA256、ZipSlip / 符号链接、唯一 `plugin.json`、API 版本、AST 导入边界
  与防覆盖内置项后原子替换目录并热加载；`install_from_marketplace(cfg, plugin_id)`
  查索引 → 下载 Release ZIP → 强制校验 SHA256，并校验 ZIP 内清单 `id` / `kind` 与索引
  条目一致 → 安装。市场索引源与下载 URL 仅允许 `http/https`（含重定向目标），
  `homepage` 非 HTTP(S) 会被过滤；同 `plugin_id` 升级会先备份旧目录，失败自动回滚。
- **卸载**：`uninstall_plugin(cfg, plugin_id, force=False)` 检查 `accounts.json` 与
  `targets.json` 引用；被引用且未传 `force=True` 时返回 `{"ok": false, "references": [...]}`
  并拒绝删除；确认后摘除注册项、删除插件目录并清理 `installed.json`。
- **Web 插件市场**：看板顶部「插件市场」提供「已安装插件 / 社区插件市场 / 上传私有插件」
  三个视图，支持按类型筛选、搜索、一键安装 / 升级、启停、自检、卸载、引用计数、
  快捷跳转配置账号 / 财务目标，以及拖拽上传私有 `.zip` 并展示安装校验日志。

HTTP API（全部需要登录，不加入 `OPEN_API_PATHS`）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/plugins` | 已安装插件（内置 + 外部），含 `enabled` / `status` / `error` / `version` / `trust_level` / `used_by` 引用计数 |
| GET | `/api/plugins/marketplace` | 市场目录（`kind` / `q` / `refresh=1`），标注 `installed` / `installed_version` / `update_available` |
| POST | `/api/plugins/install` | 从市场安装或升级（`{"plugin_id": "..."}`） |
| POST | `/api/plugins/upload` | 上传私有 `.zip`（受 `plugins.allow_unverified_zip` 控制，10MB 上限） |
| POST | `/api/plugins/{plugin_id}/enable` / `disable` | 启用 / 停用外部插件 |
| POST | `/api/plugins/{plugin_id}/check` | 在线静态审计 + 契约 / 脱敏自检 |
| DELETE | `/api/plugins/{plugin_id}` | 卸载插件（支持 `?force=1`；被引用时返回 409 + 引用列表） |

社区插件示例与开发指南：

- [examples/plugins/sample_source](examples/plugins/sample_source)：最小数据源插件；
- [examples/plugins/sample_finance_sink](examples/plugins/sample_finance_sink)：最小财务出口插件；
- [docs/插件开发指南.md](docs/插件开发指南.md)：SDK 用法、`plugin.json` / `config_schema`、
  本地自测、ZIP 打包、上架 `costhub-plugins` 索引仓库与 GitHub Actions 审核模板。

### 配置

`config.json` 新增 `plugins` 分节（模板见 `config.example.json`）：

```json
{
  "plugins": {
    "dir": "data/plugins",
    "enabled": true,
    "registry_urls": [],
    "allow_unverified_zip": true
  }
}
```

CLI 与 `api.app.create_app()` 启动时都会幂等调用 `load_plugins(cfg)`，重复启动不会重复注册。

---

## 看板与 HTTP API

```bash
python -m costhub serve --host 127.0.0.1 --port 8000
```

打开 http://127.0.0.1:8000/ 就是看板：首次初始化管理员，之后登录使用。前端采用
方案 A「清爽 SaaS 工作台」：固定侧边栏 + 子页面工作台，所有页面通过 hash 路由切换
（`#/overview`、`#/records`、`#/reconcile`、`#/archives`、`#/targets`、`#/deliveries`、
`#/plugins`、`#/settings/accounts` 等），日期/粒度/账号/供应商/分类筛选写入 URL，
刷新或分享链接可还原；支持实时筛选、chips 条件、KPI 与图表下钻、列排序/列显示控制、
明细详情抽屉、手动明暗主题与响应式移动布局。

看板仍保持零构建：`costhub/web/static/` 下为 `index.html`、`styles.css`、`app.js`
（认证/路由/全局筛选）以及 `js/core.js`、`js/charts.js`、`js/settings.js`、
`js/dashboard.js`、`js/plugins.js`，全部 `/api/*` 端点与响应字段保持不变。页面覆盖
KPI、趋势/供应商/账号三张图、业务化明细表、对账与异常、账单归档、财务目标与投递记录、
一键采集（进度条 + 结果摘要）、CSV 导出、业务出口/目标推送，以及可视化系统设置
（采集与存储 / 账号 / 财务目标 / 业务出口 / 修改密码）与「插件市场」（已安装 /
社区市场 / 上传私有插件）。

看板的口径是自洽的：先取 `/api/summary`（「想要」语义，可能回退），拿到实际使用的
`granularity_rows` 和 `record_type`，再用它们去硬过滤 `/api/records`——
所以 **KPI 的金额和明细表看到的行永远对得上**，不会出现「KPI 按月、表里混着日明细」。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查 + 库路径 + 最后采集时间 |
| GET | `/api/meta` | 元数据：账号、连接器（含 `capabilities` / `default_options` / `credential_fields` / `credential_modes` / `txn_scope` / `full_snapshot` / `dimension_mapping`）、业务出口、供应商、分类、维度、日期范围、`default_granularity` |
| GET | `/api/summary` | 汇总：KPI + 趋势 + 按供应商/账号/分类拆分（`granularity` = 「想要」语义） |
| GET | `/api/records` | 明细分页：`limit` / `offset` + 各种筛选（`granularity` = 硬过滤）；默认隐藏金额为 0 的行，可用 `exclude_zero=false` 关闭；行里带 `channel` / `api_key` / `maas_type` / `name` / `granularity_name` / `period_label` |
| GET | `/api/export` | 导出 CSV（业务视角 9 列：渠道/账号/Key/业务类型/名称/数据口径/日期/金额/税）或 JSONL（`granularity` = 硬过滤） |
| GET | `/api/reconcile` | 对账结果列表 |
| GET | `/api/anomalies` | 异常列表（`kind` 可选） |
| GET | `/api/archives` | 归档清单 |
| POST | `/api/collect` | 触发采集；`granularity` 省略时用 `config.json` 的默认采集粒度 |
| POST | `/api/push` | 推送到业务出口（请求体里可带 `granularity` 做硬过滤） |
| GET | `/api/auth/status` | 认证状态：`{setup_required, authenticated, user}`（免登录） |
| POST | `/api/auth/setup` | 首次创建管理员（免登录，已初始化返回 403） |
| POST | `/api/auth/login` | 登录并下发 HttpOnly 会话 Cookie（免登录；失败限流） |
| POST | `/api/auth/logout` | 登出（免登录） |
| GET | `/api/auth/me` | 当前登录用户 |
| POST | `/api/auth/password` | 修改登录密码（`old_*` / `new_*` / `new_*_confirm`） |
| GET | `/api/settings` | 系统设置视图：脱敏后的 config、账号与业务出口 |
| PUT | `/api/settings` | 更新采集/存储配置（区域、维度、默认粒度、路径、server 等） |
| POST / DELETE | `/api/settings/accounts`、`/api/settings/accounts/{name}` | 新增/更新/删除账号；敏感字段返回掩码，回传掩码 = 保持原值 |
| POST | `/api/settings/accounts/default` | 设置默认账号 |
| GET | `/api/settings/accounts/check` | 检查各账号凭证可用性（不返回密钥） |
| POST / DELETE | `/api/settings/integrations`、`/api/settings/integrations/{name}` | 新增/更新/停用业务出口配置 |
| GET | `/api/targets` | 财务目标列表（按出口 `config_schema` 脱敏） |
| PUT / DELETE | `/api/targets/{target_id}` | 新增/更新/删除财务目标（`scope` + `options`，掩码回传保持原值） |
| POST | `/api/targets/{target_id}/push` | 触发目标推送（支持 `start` / `end` / `dry_run` / `force`） |
| GET | `/api/deliveries` | 投递幂等账本日志（`target_id` / `status` / `limit`） |
| GET | `/api/plugins` | 已安装插件列表（含状态、版本、信任等级与 `used_by` 引用计数） |
| GET | `/api/plugins/marketplace` | 社区插件市场目录（`kind` / `q` / `refresh=1`） |
| POST | `/api/plugins/install` | 从市场安装 / 升级插件（校验 SHA256） |
| POST | `/api/plugins/upload` | 上传私有插件 ZIP（受 `allow_unverified_zip` 与大小限制） |
| POST | `/api/plugins/{plugin_id}/enable` / `disable` / `check` | 启停与在线自检 |
| DELETE | `/api/plugins/{plugin_id}` | 卸载插件（`?force=1` 强制，引用检查） |

`/api/records` 的 `total` 与 `items` 用**同一组过滤条件**计算（`hub.count_records()`），
不会出现「total 和 items 对不上」。

所有接口都在 `costhub/api/app.py`，业务口径全部来自第三层，API 层只做参数校验和编排。

---

## 口径约定（防重复记账）

这几条是整套设计的核心，**改代码前先读一遍**：

1. **汇总只算 `record_type='detail'`。** `total` 行是厂商给的权威合计，只用于核对，永远不参与求和。
2. **DAY 和 MONTH 是两套独立数据**，任何汇总都不会把它们混在一起。查月就拿 MONTH，查天就拿 DAY；库里只有一套时自动回退（`summary`），或者用硬过滤明确指定（`records` / `export` / `push`）。
3. **跨币种一律先折算再相加**，用 `amount_base`，不用 `amount`。税额 / 不含税金额同理。
4. **`dedup_key` 是唯一真相**。它由 `source + transaction_id` 决定，保证「同一笔钱在同一个库里只有一行」。
5. **推送是幂等的**。业务出口靠 sidecar state 文件记住已推送的 `dedup_key`；多实例财务目标另有 `deliveries` 表按 `(target_id, dedup_key)` 隔离记账。
6. **口径差异要显式说明**。Excel 汇总和 analytics 报告里都标了 `detail_only`，并单独列出被排除的合计行条数；第四层聚合前也必须先定下用哪一套粒度。
7. **粒度要能分辨**。逐行台本都带「粒度」列——月度行（归属期是当月 1 号）和恰好落在 1 号的日明细，在其它字段上完全一样。
8. **同一屏只讲一套口径**。看板的 KPI 走「想要」语义（可能回退），明细表则用 `granularity_rows` 做硬过滤；导出与推送也带上同一组参数。任何一屏里都不允许出现 DAY 与 MONTH 相加。

---

## 安全

- **永远不要把明文密钥写进 `accounts.json` 并提交到版本库。** 本仓库已把 `accounts.json`、`.env`、`*.db`、`data/`、`out/`、`ledger*.csv` 加进 `.gitignore`。
- 看板登录使用 PBKDF2-HMAC-SHA256 口令散列 + Cookie 会话；数据库只保存口令散列和 token 摘要。
- 凭证必须显式配置：不再静默回落到环境变量默认凭证链；`accounts.json` 模板默认为空，不预置演示账号。
- 推荐的凭证来源，按优先级：
  1. **环境变量**（`*_env` / `api_key_env` 指向的变量）；
  2. **aliyun CLI 的 profile**（`~/.aliyun/config.json`，支持 AK / STS / RAM Role / OIDC / CloudSSO）；
  3. **SDK 的 `credentials.ini`**；
  4. 明文字段（仅限临时测试，**别提交**）。
- **建只读 RAM 子账号**：不要用主账号 AccessKey。给子账号只授
  `modelstudio:GetBillingOverview` + `modelstudio:GetBillingTrend`（策略模板见本仓库 `ram-policy-billing.json`），密钥泄露也翻不了天。
- 定期轮换 AK/SK（RAM 控制台 → 认证管理 → 禁用旧密钥）。
- 定时任务里用环境变量或 profile，不要把密钥写进 crontab / 任务计划命令行。
- `accounts` 命令和 `/api/meta` 接口**只显示凭证来源，不显示密钥本身**。
- `targets.json` 的密钥同样不提交版本库：敏感字段 GET 时一律返回掩码，推荐用
  `*_env` 指向环境变量；`/api/targets` 与投递日志不含明文凭证。

---

## 开发与测试

```bash
python -m unittest discover -s tests -v
python -m pytest tests -q
```

测试覆盖：标准化（换算 / 归一 / 去重键）、去重幂等、对账、粒度纪律、跨币种汇总、
分类、各层查询口径、七个业务出口的产物与幂等、多实例财务目标与投递幂等账本、
动态 config_schema 设置、分层依赖方向（AST 静态检查）、HTTP API。

开发前阅读[编码规范](AGENTS.md)、[CODING_STANDARDS.md](CODING_STANDARDS.md)、[CLAUDE.md](CLAUDE.md) 和[架构说明](ARCHITECTURE.md)。
数据按四层流转。Hub 编排连接器与标准化，CLI 或 HTTP 入口从 Hub 查询费用并交给业务出口。
业务出口无需导入 Hub。单独检查导入边界可运行 `python -m unittest discover -s tests -p "test_architecture.py"`。

---

## 从旧版迁移

老库（`cost_records` 表）可以一键迁到新表（`expenses`）：

```bash
python -m costhub migrate
```

字段映射：`dimension == 'TOTAL'` 的伪合计行 → `record_type='total'`；其余 → `record_type='detail'`。
老库的 `amount` 按 `currency` 折算成 `amount_base`，并补齐 `dedup_key`。

表结构升级由 `costhub/hub/migrations.py` 的 `schema_version` 管理：打开库时会幂等应用
缺失的迁移（v1 基础结构、v2 事实分表 + 接入点/快照列、v3 多目标投递幂等账本
`deliveries`）。空库初始化、旧库升级、重复执行
都安全；没有需要保留的历史账单时也可以直接删库重建。

其它改名：

| 旧 | 新 |
|---|---|
| `bailian_cost` 包 | `costhub` 包 |
| `python -m bailian_cost` | `python -m costhub` |
| `BAILIAN_COST_*` 环境变量 | `COSTHUB_*` 环境变量 |
| `sinks` / `--sink` | `integrations` / `--integration` |
| `collectors/` | `connectors/` |
| `CostRecord` | `RawRecord`（L1）/ `Expense`（L2） |
| `dimension='TOTAL'` 伪行 | `record_type='total'` 真实合计行 |

数据库表结构用 `CREATE TABLE IF NOT EXISTS` 直接建出，**不做版本化升级**：
本项目没有需要保留的历史数据，旧结构删库重建即可（账单随时可重新采集）。
详见 [ARCHITECTURE.md §7.1](ARCHITECTURE.md)。

---

## 参考文档

- [GetBillingOverview（查询账单总览）](https://docs.bailian.console.aliyun.com/zh/model-studio/api-modelstudio-2026-02-10-getbillingoverview)
- [GetBillingTrend（查询账单趋势）](https://docs.bailian.console.aliyun.com/zh/model-studio/api-modelstudio-2026-02-10-getbillingtrend)
- [账单查询与成本管理](https://docs.bailian.console.aliyun.com/zh/model-studio/bill-query-and-cost-management)
- [认证（AccessKey / ACS3-HMAC-SHA256）](https://docs.bailian.console.aliyun.com/zh/model-studio/token-plan-api-authentication)
- [模型用量（Token 用量、免费额度）](https://docs.bailian.console.aliyun.com/zh/model-studio/model-usage-statistics)

架构细节见 [ARCHITECTURE.md](ARCHITECTURE.md)。
