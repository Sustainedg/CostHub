# CostHub 编码规范

> 本文档对仓库内所有代码改动生效，**人类与 AI agent 一视同仁**。
> 第 1 节是铁律（违反 = 返工），第 11 节是专门针对 agent 的行为约束。
> 个人习惯与本规范冲突时，一律以本规范为准；要改规范本身，先讨论再改。

---

## 0. 项目一句话

多平台费用归集：`connectors/` 采集 → `normalization/` 标准化为 `Expense` →
`hub/` 落库与查询 → `integrations/` 投递业务出口；FastAPI 看板 + CLI 统一从 Hub 取数。

架构与数据流见 [ARCHITECTURE.md](ARCHITECTURE.md)——**改代码前必读**。

---

## 1. 铁律（不可协商）

### 1.1 密钥与安全

- `accounts.json`、`config.json`、`*.credentials.json`、`.env*`、`credentials.ini`、
  `*.db`、`data/`、`out/` **永远不进 git**（已在 `.gitignore`，不许解开）。
- 密钥类值（AK/SK、token、password）不允许出现在：日志、print、异常消息、
  HTTP 响应、测试断言字符串、任何输出物里。
- 需要展示密钥字段时一律掩码（现状 `••••••`，见 `api/settings_service.py`；回传掩码 = 保持原值不变）。
- 测试里的密码/密钥用明显假值，不用真实凭证。
- 凭证缺失/解析失败必须**显式报错**；禁止静默回落到环境变量默认凭证链去采集
  （`accounts.resolve_credentials` / `hub/service.py` 的既有设计，不许倒退）。
- **不虚构数据**：账号未配置时返回空列表 + 明确提示，禁止编造「默认账号」「演示账号」；
  `accounts_template()` 为空，回归测试保护无演示账号。

### 1.2 分层边界（谁允许做什么）

| 层 | 目录 | 允许 | 禁止 |
|---|---|---|---|
| L1 连接器 | `costhub/connectors/` | 唯一允许 import 厂商 SDK / 调外部 API 的地方；产出 `RawRecord` | 产出 `Expense`、换基准币、写库、推送 |
| L2 标准化 | `costhub/normalization/` | `RawRecord` → `Expense`，统一六项口径 | 访问厂商、数据库或出口 |
| L3 费用管理中心 | `costhub/hub/` | 唯一允许写 SQLite 的层（`db.py`、`auth.py`）；编排、去重、核对、分类、归档、查询 | 让其它层直接 import sqlite3 |
| L4 业务出口 | `costhub/integrations/` | 接收已选定的 `Expense` 做格式映射、分批、幂等投递 | 读原始账单、自行查库、import hub/connectors/normalization |
| 内核 | `costhub/core/` | 共享模型、常量、错误、注册表与纯函数 | 厂商 SDK、配置读取、业务编排 |
| 认证 | `costhub/hub/auth.py` | 管理员账户、口令散列、会话；在 hub 内访问 SQLite | 明文存储口令 |
| 接口 | `costhub/api/`、`costhub/cli.py` | 参数校验、鉴权、脱敏设置读写、调 Hub、组装响应 | 藏业务口径、绕过 Hub 查库、复制聚合逻辑 |
| 展示 | `costhub/web/static/` | 原生 JS + ECharts（vendor），只依赖 `/api/*` 契约 | 引入构建工具 / npm / 新框架 |

- 账号凭证解析委托给连接器插件：`accounts.py` 仅可导入 `core`、`connectors`。
- 改 `Expense` 字段 = 重大变更：必须同步 `hub/db.py` 的 SCHEMA、`to_row`/`from_row`、
  `LEDGER_FIELDS`、前端契约与文档，缺一不可。

### 1.3 口径约定

1. **汇总默认只算 `record_type='detail'`**；`total` 行是厂商权威合计，只用于核对。
   需要厂商总额时显式传 `record_type='total'`。
2. **DAY 与 MONTH 是两套独立数据**，任何汇总/聚合都不能把两者相加：
   `summary()`/`by_period()`/`trend()` 走「想要」语义并可回退，返回 `granularity_rows`；
   `records()`/`export_rows()`/`push` 走硬过滤。看板用 `granularity_rows` 约束明细表。
3. **跨币种汇总一律使用 `amount_base`**，税额/税前额按相同汇率折算；展示舍入不回写。
4. **业务账本**：CSV 导出走 `BUSINESS_LEDGER_FIELDS`（渠道/账号/Key/业务类型/名称/
   数据口径/日期/金额/税）；`ledger_rows()` 在合计与明细并存时剔除合计行，整批只有合计行时保留；
   按口径+日期分行，不跨天合并。

任何口径/聚合/推送逻辑的改动，必须有 `tests/test_pipeline.py` 对应断言保护。

### 1.4 存储与幂等

- 唯一键 `UNIQUE(dedup_key)` **不许改**；`dedup_key` 由 `core.models.compute_dedup_key()` 计算。
- 写入一律 `upsert_expenses()`：重跑不产生重复行；出账延迟的金额修正**覆盖**旧值。
- SCHEMA 只有 `CREATE TABLE IF NOT EXISTS`：新增表可直接建；改既有列必须给旧库兼容方案
  （新增列带默认值或文档写明重建步骤），并在交付说明讲清楚。
- 日期约定：对外边界统一 `YYYY-MM-DD`；MONTH 记录 period 归到当月 1 号。
  百炼 timePeriod 的格式转换只走 `connectors/aliyun_bailian.py` 的 `_to_period_bound`，
  别绕开重写（有月粒度回归测试）。

### 1.5 金额语义

- `amount: Optional[float]`：`None` = 未知，`0` = 真的零；缺失值在标准化层记 `flags`，不许静默掩盖。
- 聚合结果保留 6 位小数。
- 金额比较用 `assertAlmostEqual` / `round`，禁止 `==` 直比浮点。

---

## 2. Python 代码风格

- Python 3.11+。每个 `.py` 文件头：`# -*- coding: utf-8 -*-` + 模块级中文 docstring。
- `from __future__ import annotations` 必加。
- 命名：函数/变量 `snake_case`、类 `PascalCase`、常量 `UPPER_SNAKE_CASE`、模块内私有 `_` 前缀。
- 类型标注：公共函数/方法签名必须完整标注；泛型用 `typing` 大写形式
  （`Dict` / `List` / `Optional` / `Tuple`），与现状一致。
- 新数据结构优先 `dataclass`（参考 `Expense`、`Config`）。
- 注释与 docstring 用中文，写「为什么」而不是复述代码；分节沿用现有横线注释风格。
- 行宽尽量 ≤ 100，缩进 4 空格，字符串格式化用 f-string。
- import 顺序：标准库 → 第三方 → 本项目（相对导入），组间空行；未用的 import 删掉。
- 魔法数字必须命名成常量并放在文件顶部（参考 `LOGIN_WINDOW_SECONDS`、`MAX_DRILL_CALLS_DEFAULT`）。
- 厂商 SDK 与可选依赖按需加载（参考 `connectors/aliyun_bailian.py` 的 `_load_sdk()`）。

---

## 3. 错误处理

- 业务失败定义**专用异常类**，放在 `core/errors.py`（`ConnectorError` / `CredentialError` /
  `NormalizationError` / `HubError` / `IntegrationError` / `AuthError` / `SettingsError`）。
- 转译底层异常必须 `raise XxxError("...上下文...") from e`；消息带定位信息：
  账号、时间区间、维度。
- 宽捕获必须窄化或注明理由：`except Exception as e:  # noqa: BLE001 - ...`。
- 禁止裸 `except:`；禁止捕获后既不处理也不上抛。
- 单账号/单维度失败**不阻断**整体任务（partial 语义）；全部失败才抛。
- 面向用户的错误消息用中文，并给下一步动作。

---

## 4. 扩展点开发

### 4.1 新采集器（数据源）

1. 继承 `BaseConnector`，实现 `collect(start, end, granularity, dimensions)`；
2. `@register("name")` 注册 + 在 `connectors/__init__.py` 里 import；
3. 在类上声明 `default_options`、`default_dimensions`、`capabilities`、`vendor_aliases`、
   `dimension_catalog`、`default_category`、`credential_fields` 与必要的 `resolve_credentials()`；
   不要修改全局默认配置或共享词典表；
4. 读 SDK 响应一律走 `_get()`（camelCase / snake_case 双兼容），不要直接 `obj.attr`；
5. 跨度限制复用 `split_span()`，凭证由 `accounts.connector_options()` 注入 `credentials`。

### 4.2 新业务出口（Integration）

1. 继承 `BaseIntegration`，实现 `deliver(expenses, context)`，返回 `{"ok": bool, "count": int, ...}`；
2. `@register("name")` 注册 + 在 `integrations/__init__.py` 里 import；
3. 复用基类的 `split_new()` / `load_delivered()` / `save_delivered()` 实现幂等；
4. 在 `config.example.json` 补一条示例配置。

### 4.3 新维度

在连接器的 `dimension_catalog` 声明 `{"code", "name"}`（会注册到 core）；百炼的
`API_KEY_DETAIL` 是复合下钻维度，走 `AliyunBailianConnector._collect_key_detail`。
展示名集中在 `core/models.py` 的字典，禁止散落硬编码。

---

## 5. 配置管理

- 连接器默认参数由连接器类声明；覆盖写在 `config.json → connectors.<name>` 或账号配置里。
- 新增配置项四处同步：`config.py` 的 `DEFAULTS`、`config_template()`、`config.example.json`、`README.md`。
- 环境变量覆盖走 `COSTHUB_` 前缀，并在 `Config._apply_env` 的 mapping 里登记。
  旧的 `COSTHUB_REGION` 等仅对 `aliyun_bailian` 兼容读取。
- 读配置只经 `Config.load()`；测试不许依赖仓库根的 `config.json` / `accounts.json`
  （用 tempfile 造自己的）。
- 配置文件非法时抛 `ValueError`，消息带文件路径与原因。
- 系统设置接口写入配置/账号文件一律原子替换；读视图必须脱敏。

---

## 6. 数据库（SQLite）

- 仅 `hub/` 可 `import sqlite3`；连接经 `hub.db.open_db()/connect()`。
- SQL 参数一律 `?` 占位符；动态列名/排序键必须**白名单**。
- 写操作后 `commit()`；用完的连接要关闭（`try/finally`）。
- `row_factory = sqlite3.Row`，取值 `row["col"]`，不按下标。
- `users` / `auth_sessions` 为新增表；口令只存 PBKDF2-HMAC-SHA256 散列+盐，token 只存 SHA-256 摘要。

---

## 7. API 层（FastAPI）

- 新接口：pydantic 请求模型 + 路径 `/api/*`；错误统一 `HTTPException(status_code=..., detail=中文消息)`。
- 登录白名单只放 `OPEN_API_PATHS` 里的接口；除白名单外的 `/api/*` 都要登录态，未登录返回 401。
- 响应结构改动 = **契约变更**：必须同步 `web/static/` 前端与 `ARCHITECTURE.md`。
- 分页 `limit` ≤ 5000。
- `/api/meta` 与设置接口不得下发任何密钥明文；敏感字段回传掩码表示保持不变。

---

## 8. 前端（web/static）

- 原生 JS + vendor 里的 ECharts，**零构建、零 npm、零新框架**。
- 只通过 `/api/*` 取数；业务口径一律用后端算好的值，**禁止**在前端复算口径。
- 第三方库只放 `vendor/`，升级要说明理由。

---

## 9. 测试

- 风格：`unittest.TestCase`（pytest 兼容跑：`python -m pytest tests -q`）。
- **禁止**：真实 API 调用、真实账号文件、网络依赖、读写仓库根 `data/`。
- SQLite/文件类测试用 `tempfile.mkdtemp()`；测试结束清理。
- 修 bug **先写复现测试再修**；事故类测试注明背景。
- 口径相关改动必须补 `TestHubQueryLayer` / `TestApiLayer` / `TestLayer4Granularity` 等对应断言。
- 可选依赖环境用 `skipTest`。

---

## 10. 文档与提交

- 接口 / 口径 / 配置 / 表结构变更，必须同步：`README.md`、`ARCHITECTURE.md`、`config.example.json`。
- 提交信息：conventional commits 前缀 + 中文描述——`feat:` / `fix:` / `docs:` / `refactor:` / `test:` / `chore:`。
- 一次提交一个主题；与主题无关的重排、重命名、格式化不混进来。

---

## 11. Agent 行为约束（硬性规则）

1. **动手前先读**：目标模块现状 + `ARCHITECTURE.md` 相关章节；本规范与代码现状冲突时，
   停下来问所有者，不要自行仲裁。
2. **红线即停**：涉及「口径约定（detail/total、DAY/MONTH 隔离）」、「`dedup_key` 唯一键」、
   `expenses` / `users` 等 SCHEMA 既有列变更、`.gitignore` 收缩、删除依赖——一律先确认，不得自作主张。
3. **贴风格，不贴个性**：新代码必须延续既有风格；禁止顺手引入项目未使用的新范式。
4. **改完必测**：任何 `.py` 改动后运行 `python -m pytest tests -q`，红灯不算完成；
   只改文档/配置模板可不跑。测试结果如实写进交付说明。
5. **密钥零接触**：不把 `accounts.json` / `config.json` 的真实值读进上下文；
   不打印、不回显、不写入任何输出物；示例一律用 `*.example.json` 或占位值。
6. **最小改动**：只改与任务直接相关的行；不顺手重构、不顺手改格式、不顺手升级依赖。
7. **依赖分家**：`requirements.txt`（全量）与 `requirements.deploy.txt`（部署最小集）分开维护；
   新增依赖必须说明理由与用途，未经确认不加。
8. **契约不猜**：API 字段名以 `ARCHITECTURE.md` 第 6 节 + `web/static` 现状为准；对不上时问。
9. **文档同步是完成条件**：动了契约而没同步 README + ARCHITECTURE = 任务未完成。
10. **诚实汇报**：交付说明写清「改了什么 / 为什么 / 测试结果」；没测的说没测，不确定的标不确定。

---

## 12. 提交前自查清单

- [ ] `python -m pytest tests -q` 全绿
- [ ] 无密钥、真实账号数据进入改动
- [ ] 口径约定未被破坏（或有测试保护的显式变更）
- [ ] 新配置项四处同步（DEFAULTS / 模板 / example / README）
- [ ] 契约变更已同步 README + ARCHITECTURE
- [ ] 提交信息符合 `type: 中文描述`
- [ ] 改动范围与任务一致，没有夹带
