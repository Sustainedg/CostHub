# 百炼（Model Studio）账单拉取 / 自动记账

> **本仓库现在有两套用法**：
> - `bailian_billing.py`：一次性脚本，直接把账单打到终端/CSV（第三节）
> - `bailian_cost/`：**模块化成本归集包**——多账号集中采集 → SQLite 落库 → 看板展示 →
>   标准化接口推送给记账系统（第三节之二，架构细节见 [ARCHITECTURE.md](ARCHITECTURE.md)）

## 一、结论：拿"百炼平台全部花费（日/月）"的三条路子

| 方案 | 接口 | 粒度 | 覆盖范围 | 适合 |
|---|---|---|---|---|
| **A. Model Studio OpenAPI（推荐）** | `GetBillingOverview`（月总览）、`GetBillingTrend`（日/月趋势） | 天 / 月 | 百炼全量消费：模型调用、训练、模型单元、容量预留、订阅费用 | 直接自动记账 |
| B. 阿里云费用与成本 OpenAPI | `QueryBillOverview` / `QueryBillDetail`（bssopenapi） | 天 / 月 | 整个阿里云账号（不只是百炼），可按商品名称筛"大模型服务平台百炼" | 账号级总账 |
| C. 账单文件落盘 OSS | 费用中心 → 账单订阅 → OSS | 账期 | 全账号账单明细 CSV，落盘后离线解析 | 做数仓 / 自建报表 |

> 百炼控制台"费用概览"页面（`bailian.console.aliyun.com/cn-beijing/costing-balance/overview`）的数据，就是方案 A 这两个接口在支撑。所以走 API = 拿到控制台上的同一份数字。

---

## 二、方案 A 细节（Model Studio OpenAPI 2026-02-10）

### 接口

```
GET https://modelstudio.cn-beijing.aliyuncs.com/modelstudio/billing/overview
    ?billMonth=2026-12
    &groupBy=[{"code":"MAAS_TYPE"}]
    &topNum=20&zeroFilter=false&locale=zh-CN&regionId=cn-beijing

GET https://modelstudio.cn-beijing.aliyuncs.com/modelstudio/billing/trend
    ?granularity=DAY
    &timePeriod={"start":"2026-12-01","end":"2026-12-19"}
    &groupBy=[{"code":"BASE_MODEL"}]
    &topNum=20&locale=zh-CN
```

> ⚠️ **`timePeriod` 的格式随 `granularity` 变化**（实测确认）：
> - `granularity=DAY` → `start`/`end` 用 `yyyy-MM-dd`，如 `2026-12-01`
> - `granularity=MONTH` → `start`/`end` 用 `yyyy-MM`，如 `2026-12`；传 `2026-12-01` 会报
>   `Telemetry.InvalidParams: timePeriod.start format illegal`
>
> 采集器内部已统一处理：调用方始终传 `YYYY-MM-DD`，`fetch_trend` 按粒度自动转换。
> 另外注意 `GetBillingOverview` 用的是 `billMonth=yyyy-MM`，别和 trend 的 `timePeriod` 混用。

- 认证：**AccessKey（AK/SK）**，不是百炼的 API Key。签名 `ACS3-HMAC-SHA256`，建议直接用官方 SDK（自动签名）。
- 接入点：`modelstudio.<region>.aliyuncs.com`（该 API 目前只有 `cn-beijing`）。
- 限流：10 QPS。
- RAM 权限：`modelstudio:GetBillingOverview`、`modelstudio:GetBillingTrend`（或直接给 `AliyunBailianFullAccess`）。

### 可用分组维度（`groupBy[].code`，一次只能一个）

| 维度 | 说明 |
|---|---|
| `MAAS_TYPE` | 业务类型：`inference` 模型调用 / `training` 模型训练 / `model_units` 模型单元 / `capacity_reserved` 容量预留 |
| `BASE_MODEL` | 基础模型，如 `qwen-plus` |
| `API_KEY_ID` | API Key ID（只给 ID，不给明文）——**做分账/按 Key 记账就用这个** |
| `API_KEY_DETAIL` | 复合维度（本项目扩展）：一次下钻同时拿到 Key × 业务类型 × 基础模型，看板默认采集它 |
| `WORKSPACE_ID` | 业务空间 ID（最小分账单元） |
| `FEE_TYPE` | `billing` 账单费用 / `subscription` 订阅购买费用（Token Plan、预置吞吐、模型单元、节省计划） |
| `CHARGE_TYPE` | `postpaid` 后付费 / `prepaid` 预付费 |
| `BUSINESS_REGION` / `SERVICE_SITE` / `ARTICLE_CODE` | 地域 / 服务站点 / 商品 Code |

过滤：`filter.dimensions=[{"code":"BASE_MODEL","values":["qwen-max"],"selectType":"IN"}]`，`selectType` 取 `IN` / `NOT IN`；值里可传 `DIMENSION_FILTER_NULL_VALUE` 匹配空值。

### 返回里能拿到什么

- `totalAmount`（总消费金额，含税）/ `pretaxAmount`（不含税）/ `taxAmount`（税）/ `currency`
- `groups[]`：TopN 分组金额 + 占比
- Trend 额外给 `resultByTime[]`：`period`（DAY→`yyyyMMdd`，MONTH→`yyyyMM`）+ 每日/每月 `total` + `periodDetails[]`（该天各分组金额）

### 重要限制（做自动记账必须知道）

1. **只支持查 2026-04-01 及之后的数据**。更早的历史花费只能去"阿里云费用与成本 → 账单详情"按产品名「大模型服务平台百炼」逐月导出 CSV 再汇总（可一次导近 18 个月）。
   （SDK 里存在一个未写进文档的入参 `includeHistoryPeriod`，趋势接口可用，本工具的 `--include-history` 就是试这个；不保证长期可用。）
2. **出账有延迟**：模型推理是分钟级出账（2~10 分钟），批量推理/模型训练/知识库等是小时级出账。所以"今天"的数字要等一会儿才最终确定。
3. **当月账单有延迟**，最终以"阿里云费用与成本"为准。
4. 控制台侧的查询跨度限制：按分钟 ≤1 天、按小时 ≤7 天、**按天 ≤31 天**、按月 ≤12 个月。调 trend 时建议按 31 天一段切分。
5. `topNum` 最多 20，超出的分组合并成 `DIMENSION_GROUP_OTHERS_VALUE`；`zeroFilter` 默认 true（过滤 0 元分组）。
6. 按量付费是"预占 + 月结"，**出账 ≠ 扣款**。

---

## 三、本仓库脚本

```bash
pip install -r requirements.txt

# 先准备账号配置（ak_env 指向你 export 的环境变量名，见第四节）
cp accounts.example.json accounts.json              # 模板：prod 账号用 BAILIAN_AK_PROD/BAILIAN_SK_PROD
export BAILIAN_AK_PROD=xxx
export BAILIAN_SK_PROD=xxx
python bailian_billing.py accounts                   # 确认账号与凭证是否就绪

# 月总览（当月一共花了多少 / 按业务类型或模型拆）
python bailian_billing.py overview --month 2026-12 --group-by MAAS_TYPE

# 日趋势（自动记账）
python bailian_billing.py trend --start 2026-12-01 --end 2026-12-19 \
    --granularity DAY --group-by MAAS_TYPE --ledger ledger.csv

# 按模型 / 按 API Key 拆，并写入账本
python bailian_billing.py trend --start 2026-12-01 --end 2026-12-19 \
    --group-by BASE_MODEL --ledger ledger.csv
python bailian_billing.py trend --start 2026-12-01 --end 2026-12-19 \
    --group-by API_KEY_ID --ledger ledger.csv

# 只要原始 JSON（自己接数据库/记账系统）
python bailian_billing.py trend --start 2026-12-01 --end 2026-12-19 --json

# 多账号（详见第四节）
python bailian_billing.py accounts                    # 看账号和凭证是否就绪
python bailian_billing.py trend ... --account prod    # 指定账号
python bailian_billing.py trend ... --all-accounts    # 所有账号一起拉，写进同一个账本
```

账本 `ledger.csv` 是**业务视角 9 列**：

`channel, account, api_key, maas_type, name, granularity_name, period_label, amount, tax_amount`

（渠道 / 账号 / Key / 业务类型 / 名称 / **数据口径** / **日期** / 金额 / 税）。
`channel` 是渠道名（如「阿里云」），不是内部 source 代号。

**数据口径 + 日期这两列必须看**：

| 口径 | 日期列显示 | 含义 |
|---|---|---|
| `日数据` | `2026-12-04（当天数据）` | 只统计这一天 |
| `月数据` | `2026-12（整月汇总，截止 2026-12-31）` | 整个月汇总，**不是** 12 月 1 日一天 |

月记录的 `date` 存在当月 1 号只是存储约定，千万别把它当成「1 号的花费」。

写入是**幂等**的：以 `(channel, account, api_key, maas_type, name, granularity_name, period_label)`
为业务键。账本按「口径 + 日期」分行，不同天不会合并；同一键重复推送时累加。
一批里同时有 `TOTAL` 和明细行时剔除 `TOTAL`（避免重复计钱），整批只有 `TOTAL` 时保留（推送默认口径要用）。

其他选项：`--filter BASE_MODEL=qwen-max,qwen-plus`、`--top-num 20`、`--region`、`--include-history`、`--json`。

---

## 三·二、`bailian_cost` 包：集中归集 + 看板 + 记账接口

一套模块化的成本归集实现：**采集器 → 统一记录模型 → SQLite → 查询服务 → 记账输出端 → 看板/API**。
多账号、多数据源都能往同一个库里汇，看板统一展示，记账系统通过固定接口取数。
完整架构见 [ARCHITECTURE.md](ARCHITECTURE.md)。

### 3.2.1 快速开始

```bash
pip install -r requirements.txt             # 含 fastapi / uvicorn / httpx
# 部署到服务器时可用最小集：pip install -r requirements.deploy.txt

# 1) 生成配置模板（config.json / accounts.json）
python -m bailian_cost init

# 2) 编辑 accounts.json 填账号凭证（见第四节），编辑 config.json 填输出端

# 3) 采集入库
python -m bailian_cost collect --all-accounts --start 2026-12-01 --end 2026-12-19

# 4) 启动看板
python -m bailian_cost serve --port 8000     # 打开 http://127.0.0.1:8000/
```

没有凭证时看板是空库（不预置任何演示账号/演示数据）。先在看板「系统设置 → 阿里云账号」里添加真实账号，
或编辑 `accounts.json` 填好凭证，再点「立即采集」。

### 3.2.2 命令行

| 命令 | 作用 |
|---|---|
| `init` | 生成 `config.json` / `accounts.json` 模板（`--force` 覆盖） |
| `accounts` | 列出账号与凭证是否就绪 |
| `collect` | 采集入库：`--start --end --granularity --dimensions --account/--all-accounts`（不传 `--granularity` 时用 `config.json` 的 `granularity`） |
| `query` | 看汇总：`--granularity DAY\|MONTH --start --end --account --dimension --json` |
| `records` | 看明细分页：`--limit --offset --dimension --json` |
| `export` | 导出明细：`--format csv\|jsonl --out out/cost.csv` |
| `push` | 推送到记账系统：`--sink csv\|jsonl\|erp` |
| `sinks` | 列出已注册的输出端类型与已配置项 |
| `serve` | 启动看板 API：`--host --port --reload` |

常用环境变量覆盖：`BAILIAN_COST_DB_PATH` / `BAILIAN_COST_REGION` / `BAILIAN_COST_ACCOUNTS_FILE` /
`BAILIAN_COST_GRANULARITY` / `BAILIAN_COST_DIMENSIONS`。

### 3.2.3 记账系统怎么对接

两种方式，二选一或都留：

**方式一：主动推送**（看板上的「推送到记账系统」按钮，或 CLI / API）

```bash
python -m bailian_cost push --sink erp --start 2026-12-01 --end 2026-12-19
```

`erp` 是 `config.json` 里 `sinks` 段的名称，类型可以是 `webhook`（HTTP POST JSON）、
`csv`、`jsonl`、`stdout`。webhook 请求会带上 `Idempotency-Key` 头，收端可据此去重。

**方式二：拉取**（你的定时任务主动来取）

```
GET /api/export?format=csv&start=...&end=...
GET /api/records?start=...&end=...&limit=...
```

> `/api/records` 是**明细视图**，默认隐藏 `TOTAL` 合计行与金额为 0 的记录，
> 只列真实发生的费用；要拿全量行传 `exclude_total=false&exclude_zero=false`。
> 看板总额、导出、推送不受这个过滤影响（它们走各自的口径）。

接口清单见 [ARCHITECTURE.md 第 5 节](ARCHITECTURE.md)。

### 3.2.4 口径约定（防重复记账）

- 库里每个周期都有一条 `dimension=TOTAL` 的记录，是「总额」的**唯一来源**；
  同时采多个业务维度也不会把总额算重。
- 按月查询优先用日记录汇总，没有日记录才用月记录。
- 推送时默认只推口径维度（TOTAL 优先）与单一粒度（DAY 优先），返回值里的 `basis` 字段会写明实际口径；
  想推维度明细就显式指定 `--dimension API_KEY_DETAIL`。

#### 3.2.4.1 明细维度：`API_KEY_DETAIL`（Key 模型明细）

百炼接口**一次只能 groupBy 一个维度**。以前同时采 `MAAS_TYPE` + `BASE_MODEL` + `API_KEY_ID`，
同一笔钱会被拆成三套互不对应的记录：

```
2026-12-01  业务类型  inference                        ¥0.02
2026-12-01  基础模型  qwen3.7-text-embedding-flash     ¥0.02
2026-12-01  API Key   9218410                          ¥0.02
```

看不出「这笔模型调用的钱是哪把 Key 花的、用的哪个模型」。现在默认采复合维度
`API_KEY_DETAIL`，采集器按 `groupBy=API_KEY_ID → filter Key, groupBy=MAAS_TYPE →
filter Key+类型, groupBy=BASE_MODEL` 逐层下钻，产出**一条记录同时带三层归属**：

```
2026-12-01  Key 模型明细  9218410 · 模型调用 · qwen3.7-text-embedding-flash   ¥0.02
```

- `group_key` 形如 `KeyID|业务类型|基础模型`，未细分到的层级留空（如 `sk-9||`）。
- 下钻请求数 = `1 + Key 数 + (Key × 业务类型) 对数`，用 `max_drill_calls`（默认 60）兜底；
  预算用尽时停在已知层级，并把差额补成 `||` 的「未拆分金额」记录，**不丢钱**。
- 采集成功后会自动清理同 source + account 下旧版的 `MAAS_TYPE` / `BASE_MODEL` / `API_KEY_ID`
  散落明细（返回体 `cleaned` 是清理条数）；`TOTAL` 行保留，由重新采集覆盖。
- 只想看单一维度（例如只要 `API_KEY_ID`）时，`dimensions` 里单独配它即可，不会触发合并。


---

### 3.2.5 首次初始化与可视化系统设置

#### 首次初始化（创建管理员账户）

首次打开看板（`http://<host>:<port>/`）时，系统检测到库里还没有任何管理员账户，
会自动显示「初始化系统 · 创建管理员账户」页面：

1. 填写管理员用户名（3~32 位字母/数字/下划线/点/短横线或中文）；
2. 设置登录密码（至少 8 位）；
3. 点击「创建管理员并进入」，创建成功后自动登录。

说明：
- 口令用 **PBKDF2-HMAC-SHA256 + 随机盐** 存储，Cookie 会话（HttpOnly）默认 7 天有效；
- 初始化只允许执行一次，已初始化后 `POST /api/auth/setup` 会返回 403；
- 免登录的只有 `/api/health`、`/api/auth/status`、`/api/auth/setup`、`/api/auth/login`、`/api/auth/logout`；其余 `/api/*` 都需要登录，未登录返回 401；
- 登录失败 5 次（同一 IP+用户名，5 分钟窗口）会临时锁定。

#### 可视化系统设置（顶栏「系统设置」）

给管理员提供图形化配置界面，保存即写入 `config.json` / `accounts.json`（原子写、无需手动改文件）：

| 标签页 | 可配置项 |
|---|---|
| 采集与存储 | `region`、`endpoint`、`locale`、`top_num`、默认 `granularity`、`data_start_date`、`max_span_days/months`、`max_drill_calls`、`dimensions`、`db_path`、`accounts_file`、`server.host/port`（重启生效） |
| 阿里云账号 | 新增/编辑/删除账号、设为默认、一键「检查凭证」；支持环境变量 / AccessKey / aliyun profile / credentials.ini 四种凭证方式 |
| 记账输出端 | 新增/编辑/删除 `sinks`（`csv` / `jsonl` / `stdout` / `webhook`，webhook 支持 URL、headers、timeout） |
| 安全 | 查看当前管理员信息、修改登录密码（修改后其他设备需重新登录） |

> **「默认采集粒度」怎么生效**：看板筛选区的粒度默认值来自它；点「立即采集」用的是
> **筛选区当前选中的粒度**（可见、可临时改）。`POST /api/collect` 不传 `granularity`
> 时也用这个配置值。CLI `collect` 同理：不传 `--granularity` 就取配置。

接口一览（均需登录）：

```
GET    /api/auth/status             # {setup_required, authenticated, user}
POST   /api/auth/setup              # 首次初始化：{username, password, password_confirm?}
POST   /api/auth/login              # {username, password}
POST   /api/auth/logout
POST   /api/auth/password             # {old_password, new_password, new_password_confirm?}
GET    /api/settings                # 配置视图（密钥/请求头自动脱敏为 ••••••）
PUT    /api/settings                # {config: {...}} 更新采集/存储配置
POST   /api/settings/accounts       # 新增或更新阿里云账号
DELETE /api/settings/accounts/{name}
POST   /api/settings/accounts/default   # {name}
GET    /api/settings/accounts/check     # 检查各账号凭证是否可用
POST   /api/settings/sinks          # 新增或更新记账输出端
DELETE /api/settings/sinks/{name}
```

> 脱敏约定：GET 接口不会返回任何明文密钥（access_key_id/secret、security_token、webhook headers）；
> 保存时字段值仍为掩码 `••••••` 表示「保持不变」，留空表示「清空」。

## 四、添加自己的阿里账号

### 4.1 先建一个只读账单的 RAM 子账号（强烈建议）

> 不要用主账号的 AccessKey。给它单独建一个 RAM 子账号，只授予下面两个只读权限，密钥泄露也翻不了天。

1. 控制台 → **访问控制 RAM** → 身份管理 → **用户** → 创建用户（自定义名称，如 `bailian-billing`），**不**开通控制台登录。
2. 该用户 → **认证管理** → 创建 **AccessKey**，保存 AK / SK（只显示一次）。
3. **权限管理** → 新建自定义权限策略，内容见本仓库 `ram-policy-billing.json`：

   ```json
   {
     "Version": "1",
     "Statement": [{
       "Effect": "Allow",
       "Action": ["modelstudio:GetBillingOverview", "modelstudio:GetBillingTrend"],
       "Resource": ["*"]
     }]
   }
   ```

   也可直接用系统策略 `AliyunBailianFullAccess`（权限更大，不建议）。
4. 把该策略授权给刚建的子账号。
5. 拿到 AK/SK 后按 4.2 存起来。

用 aliyun CLI 一次搞定（可选）：

```bash
aliyun ram --version 2015-05-01 CreateUser --UserName bailian-billing
aliyun ram --version 2015-05-01 CreateAccessKey --UserName bailian-billing
aliyun ram --version 2015-05-01 CreatePolicy --PolicyName BailianBillingReadOnly \
    --PolicyDocument "$(cat ram-policy-billing.json)" --Description "只读百炼账单"
aliyun ram --version 2015-05-01 AttachPolicyToUser --UserName bailian-billing \
    --PolicyName BailianBillingReadOnly --PolicyType Custom
```

### 4.2 密钥放哪里（4 种方式，按推荐顺序）

| # | 方式 | 配置 | 适合 |
|---|---|---|---|
| 1 | **环境变量** | 账号里写 `ak_env`/`sk_env` 指向 `ALIBABA_CLOUD_ACCESS_KEY_ID` / `ALIBABA_CLOUD_ACCESS_KEY_SECRET`（或自定义名字，见 4.3） | 脚本/CI，最省事 |
| 2 | **aliyun CLI 的 profile** | `~/.aliyun/config.json` 里的 `profiles`（支持 AK / STS / RAM Role / OIDC / CloudSSO 各种模式） | 本机多账号切换 |
| 3 | **SDK 的 credentials.ini** | `~/.alibabacloud/credentials.ini`，或用 `ALIBABA_CLOUD_CREDENTIALS_FILE` 指定 | 老 SDK 习惯 |
| 4 | **明文写进 accounts.json** | `access_key_id` / `access_key_secret` | 临时测试，**别提交到 git** |

> ⚠️ 账号必须**显式声明**用哪种凭证方式：写 `ak_env` / `sk_env` 指向你 export 的环境变量名，
> 或写 `access_key_id` / `access_key_secret`，或 `profile`，或 `credentials_file`。
> 都不会配时**直接报错**，不会偷偷用官方默认凭证链（环境变量 → CLI profile → ECS RAM Role…）去采集。

**Windows（PowerShell）临时设置：**

```powershell
$env:ALIBABA_CLOUD_ACCESS_KEY_ID = "<your-access-key-id>"
$env:ALIBABA_CLOUD_ACCESS_KEY_SECRET = "..."
```

持久化（重开终端仍生效）：`setx ALIBABA_CLOUD_ACCESS_KEY_ID "<your-access-key-id>"` / `setx ALIBABA_CLOUD_ACCESS_KEY_SECRET "..."`

**Git Bash / Linux：**

```bash
export ALIBABA_CLOUD_ACCESS_KEY_ID=<your-access-key-id>
export ALIBABA_CLOUD_ACCESS_KEY_SECRET=...
```

**aliyun CLI profile**（`~/.aliyun/config.json`）格式，或直接用 CLI 生成：

```bash
aliyun configure --profile bailian-billing --mode AK \
    --access_key_id <your-access-key-id> --access_key_secret ... --region cn-beijing
```

生成的 JSON 形如：

```json
{
  "current": "bailian-billing",
  "profiles": [
    {"name": "bailian-billing", "mode": "AK",
     "access_key_id": "<your-access-key-id>", "access_key_secret": "...",
     "region_id": "cn-beijing"}
  ]
}
```

### 4.3 accounts.json：一个文件管多个账号

```bash
python bailian_billing.py accounts --init-accounts   # 生成 accounts.json 模板（空的，需自己填）
python bailian_billing.py accounts               # 列出账号 + 凭证来源（不打印密钥）
```

`accounts.json`：

```json
{
  "default": "prod",
  "accounts": {
    "prod": {
      "description": "主账号 - 生产",
      "ak_env": "BAILIAN_AK_PROD",
      "sk_env": "BAILIAN_SK_PROD",
      "region": "cn-beijing"
    },
    "sub": {
      "description": "RAM 子账号 - 只读账单",
      "profile": "bailian-billing",
      "region": "cn-beijing"
    },
    "staging": {
      "description": "测试账号（STS 临时密钥）",
      "access_key_id": "STS.xxx",
      "access_key_secret": "...",
      "security_token": "..."
    }
  }
}
```

每个账号可用的字段：

| 字段 | 含义 |
|---|---|
| `description` | 备注（会打印在 `accounts` 列表里） |
| `ak_env` / `sk_env` / `token_env` | 从哪些环境变量取 AK/SK/STS Token；未指定 `ak_env` 时回落到 `ALIBABA_CLOUD_ACCESS_KEY_ID` |
| `access_key_id` / `access_key_secret` / `security_token` | 明文凭证（不推荐，会进版本库） |
| `profile` | aliyun CLI `~/.aliyun/config.json` 里的 profile 名（AK/STS/RAM Role/OIDC/CloudSSO 都支持） |
| `aliyun_config_file` | 指定 CLI 配置文件路径（默认 `~/.aliyun/config.json`） |
| `credentials_file` / `profile_name` | SDK `credentials.ini` 路径 + 段名 |
| `region` / `endpoint` | 该账号专用地域 / 接入点（命令行 `--region` 优先） |

用法：

```bash
python bailian_billing.py trend --start 2026-12-01 --end 2026-12-19 --account prod --ledger ledger.csv
python bailian_billing.py overview --month 2026-12 --account sub --group-by MAAS_TYPE
python bailian_billing.py trend --start 2026-12-01 --end 2026-12-19 --all-accounts --ledger ledger.csv
```

`--all-accounts` 会逐个账号拉取，写进同一个账本，用 `account` 列区分；某个账号凭证缺失只会跳过该账号并给出提示，不影响其它账号。

### 4.4 安全注意

- `accounts.json` 里若写了明文密钥，**务必不要提交到 git**（本仓库已把 `accounts.json`、`.env`、`ledger*.csv` 加进 `.gitignore`）。建议只用 `ak_env`/`profile` 方式。
- 定期轮换 AK/SK（RAM 控制台 → 认证管理 → 禁用旧密钥）。
- 定时任务里用环境变量或 profile，不要把密钥写进 crontab / 任务计划命令行。
- 子账号只给 `modelstudio:GetBillingOverview` + `modelstudio:GetBillingTrend`，不要给 `AliyunBailianFullAccess`。

---

## 五、自动记账的建议流水线

1. **每天定时**（例如每天 10:00，避开出账高峰）：拉取"昨天 + 前 3 天"的 DAY 粒度数据，写入账本。
   - 出账延迟是分钟级~小时级，拉"最近 3~7 天"再覆盖写，可自动修正延迟出账/退款的数字。
2. **每月 1 日**跑一次 `overview --month <上月>` 作为对账校验，与账本中该月每日汇总比对，差异写告警。
3. **对账口径**：`amount`（含税）用于成本归集，`pretaxAmount` 用于财务/发票口径；`FEE_TYPE` 可区分 `billing`（按量）与 `subscription`（订阅）——订阅费是订单制，不要按天摊，否则和账单对不上。
4. **告警**：百炼控制台"预算管理"设月度预算与"达到预算后立即停止"；阿里云"高额消费预警"设阈值。
5. **要账号级全量花费**（不只是百炼）：用方案 B/C。`bssopenapi` 的 `QueryBillOverview`/`QueryBillDetail` 按 `BillingCycle=2026-12` 取账单，筛 ProductName = 大模型服务平台百炼；账单 CSV 落盘 OSS 是做长期归档最稳的方式。

---

## 六、参考文档

- [GetBillingOverview（查询账单总览）](https://docs.bailian.console.aliyun.com/zh/model-studio/api-modelstudio-2026-02-10-getbillingoverview)
- [GetBillingTrend（查询账单趋势）](https://docs.bailian.console.aliyun.com/zh/model-studio/api-modelstudio-2026-02-10-getbillingtrend)
- [账单查询与成本管理（控制台口径、字段说明）](https://docs.bailian.console.aliyun.com/zh/model-studio/bill-query-and-cost-management)
- [认证（AccessKey / ACS3-HMAC-SHA256）](https://docs.bailian.console.aliyun.com/zh/model-studio/token-plan-api-authentication)
- [模型用量（Token 用量、免费额度）](https://docs.bailian.console.aliyun.com/zh/model-studio/model-usage-statistics)
