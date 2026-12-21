# CostHub 编码规范

> 本文档对仓库内所有代码改动生效，**人类与 AI agent 一视同仁**。
> 第 1 节是铁律（违反 = 返工），第 11 节是专门针对 agent 的行为约束。
> 个人习惯与本规范冲突时，一律以本规范为准；要改规范本身，先讨论再改。

---

## 0. 项目一句话

多账号百炼（Model Studio）成本归集：`collectors/` 采集 → `CostRecord` 归一 → SQLite 落库 →
`services/` 聚合 → FastAPI 看板 / `accounting/` 推送记账系统。

架构与数据流见 [ARCHITECTURE.md](ARCHITECTURE.md)——**改代码前必读**。

---

## 1. 铁律（不可协商）

### 1.1 密钥与安全

- `accounts.json`、`config.json`、`*.credentials.json`、`.env*`、`credentials.ini`、
  `*.db`、`data/`、`out/` **永远不进 git**（已在 `.gitignore`，不许解开）。
- 密钥类值（AK/SK、token、password）不允许出现在：日志、print、异常消息、
  HTTP 响应、测试断言字符串、任何输出物里。
- 需要展示密钥字段时一律掩码（现状 `••••••`，见 `settings_service.py`；回传掩码 = 保持原值不变）。
- 测试里的密码用明显假值（如 `test-pass-123` 风格的占位口令），不用真实口令。
- 凭证缺失/解析失败必须**显式报错**；禁止静默回落到环境变量默认凭证链去采集
  （`services/collect.py` 的既有设计，不许倒退）。
- **不虚构数据**：账号未配置时返回空列表 + 明确提示，禁止编造「默认账号」「演示账号」
  （`demo-prod` 事件教训，2026-12-21 已全量清除；回归测试 `test_no_demo_account_by_default`）。

### 1.2 分层边界（谁允许做什么）

| 层 | 允许 | 禁止 |
|---|---|---|
| `collectors/` | 唯一允许 import 厂商 SDK / 调外部 API 的地方 | 在其它层出现厂商 SDK |
| `models.py` | 全系统唯一数据形状（CostRecord、DIMENSIONS、LEDGER_FIELDS） | 在别处另立记录结构 |
| `db.py` + `services/query.py` + `auth.py` | 唯一允许写 SQL 的三个文件 | 其它层 `import sqlite3` |
| `services/` | 业务口径唯一实现处；CLI 与 API 共用 | 在 `api/`、`cli.py` 里重写聚合/口径逻辑 |
| `api/app.py` | 参数校验、调服务层、组装响应 | 藏业务口径；直接摸 SQL |
| `web/static/` | 原生 JS + ECharts（vendor），只依赖 `/api/*` 契约 | 引入构建工具 / npm / 新框架 |
| 注册表 | collector / sink 的唯一扩展机制 | 用 if/else 按类型分发 |

- 改 `CostRecord` 字段 = 重大变更：必须同步 `db.py` 的 SCHEMA、`to_row`/`from_row`、
  `LEDGER_FIELDS`、前端契约与文档，缺一不可。

### 1.3 口径三条约定（动了看板和记账就对不上）

1. **总额只认 `dimension='TOTAL'` 行**；库里没有 TOTAL 才退化为「合计最大的维度」。
2. **月视图优先用 DAY 记录汇总**；没有 DAY 才用 MONTH 记录。
3. **推送记账默认口径**：维度未指定取 TOTAL 优先、粒度未指定取 DAY 优先，
   实际取数口径必须回填进返回体 `basis` 字段。

任何聚合/推送逻辑的改动，必须有 `tests/test_pipeline.py`（TestSummary / TestSinks）对应的断言保护。

### 1.4 存储与幂等

- 唯一键 `(source, account, date, granularity, dimension, group_key)` **不许改**。
- 写入一律 `upsert_records()`：重跑不产生重复行；出账延迟的金额修正**覆盖**旧值。
- SCHEMA 只有 `CREATE TABLE IF NOT EXISTS`，没有迁移框架：改表结构必须给出旧库兼容方案
  （新增列带默认值，或文档写明重建步骤），并在交付说明里讲清楚。
- 日期约定：对外边界统一 `YYYY-MM-DD` 字符串；MONTH 记录归到当月 1 号。
  接口 period 格式（`yyyyMMdd` / `yyyyMM`）与 timePeriod 边界（`yyyy-MM-dd` / `yyyy-MM`）
  的转换只许走 `collectors/modelstudio.py` 的 `_period_to_date` / `_to_period_bound`
  ——这两处有线上事故的回归测试，别绕开重写。

### 1.5 金额语义

- `amount: Optional[float]`：`None` = 未知，`0` = 真的零，不许互相折算、不许 `or 0` 掩盖缺失。
- 聚合结果保留 6 位小数（`_round` / `_sum` 现状）。
- 金额比较用 `assertAlmostEqual` / `round`，禁止 `==` 直比浮点。

---

## 2. Python 代码风格

- Python 3.11+。每个 `.py` 文件头：`# -*- coding: utf-8 -*-` + 模块级中文 docstring
  （写清职责 + 为什么这么设计，参考 `db.py` 开头「为什么用 SQLite」）。
- `from __future__ import annotations` 必加。
- 命名：函数/变量 `snake_case`、类 `PascalCase`、常量 `UPPER_CASE`、模块内私有 `_` 前缀。
- 类型标注：公共函数/方法签名必须完整标注；泛型用 `typing` 大写形式
  （`Dict` / `List` / `Optional` / `Tuple`），与现状一致，不混用小写内置。
- 新数据结构优先 `dataclass`（参考 `CostRecord`、`Config`）。
- 注释与 docstring 用中文，写「为什么」而不是复述代码。分节用现有横线注释风格，照抄任一模块即可：

  ```
  # --------------------------------------------------------------------------- #
  # 小节标题
  # --------------------------------------------------------------------------- #
  ```

- 行宽 ≤ 100，缩进 4 空格，字符串格式化用 f-string。
- import 顺序：标准库 → 第三方 → 本项目（相对导入），组间空行；未用的 import 删掉。
- 魔法数字必须命名成常量并放在文件顶部（参考 `LOGIN_WINDOW_SECONDS`）。

---

## 3. 错误处理

- 业务失败定义**专用异常类**（先例：`CollectorError` / `CollectError` / `SinkError`），
  继承 `Exception`，配中文 docstring。
- 转译底层异常必须 `raise XxxError("...上下文...") from e`；消息带上定位信息：
  账号、时间区间、维度（参考 `modelstudio.py` 的 `collect()`）。
- 宽捕获必须窄化或注明理由：`except Exception as e:  # noqa: BLE001 - 单维度失败不阻断整体`。
- 禁止裸 `except:`；禁止捕获后既不处理也不上抛。
- 单账号/单维度失败**不阻断**整体任务（partial 语义，结果里带 `status: partial`）；
  全部失败才抛。
- 面向用户的错误消息用中文，并给下一步动作（参考「请执行 pip install -r requirements.txt」）。

---

## 4. 扩展点开发

### 4.1 新采集器（数据源）

1. 继承 `BaseCollector`，实现 `collect(start, end, granularity, dimension) -> List[CostRecord]`；
2. `@register("name")` 装饰 + 在 `collectors/__init__.py` 里 import 一下即生效；
3. 必须产出两类行：每个周期一条 `dimension='TOTAL'` + 各分组明细行（口径约定的源头）；
4. 读 SDK 响应一律走 `_get()`（camelCase / snake_case 双兼容），不要直接 `obj.attr`；
5. 跨度限制复用 `split_span()`，凭证从 `options["credential"]` 注入。

### 4.2 新记账端（Sink）

1. 继承 `BaseSink`，实现 `push(records, context)`，返回 `{"ok": bool, "pushed": int, ...}`；
2. `register(type, cls)` 注册 + `config.example.json` 补一条示例配置；
3. 推送必须带 `idempotency_key`（基类已提供）。

### 4.3 新维度

在 `models.py` 的 `DIMENSIONS` 里补 `{"code", "name"}` 即可，看板自动显示；
**禁止**在其它任何地方硬编码维度的中文名。

---

## 5. 配置管理

- 新增配置项**四处同步**：`config.py` 的 `DEFAULTS`、`config_template()`、
  `config.example.json`、`README.md`。
- 环境变量覆盖走 `BAILIAN_COST_` 前缀，并在 `Config._apply_env` 的 mapping 里登记。
- 读配置只经 `Config.load()`；测试不许依赖仓库根的 `config.json` / `accounts.json`
  （用 tempfile 造自己的，参考 `TestApi.setUp`）。
- 配置文件非法时抛 `ValueError`，消息带文件路径与原因。

---

## 6. 数据库（SQLite）

- 连接必须经 `db.connect()`（WAL + foreign_keys + init_db 三件事它都做了）。
- SQL 参数一律 `?` 占位符；动态列名/排序键必须**白名单**
  （参考 `distinct_values()` 的 allowed 集合、`fetch_records()` 的 order 映射）。
- 写操作后 `commit()`；用完的连接要关闭（`try/finally`）。
- `row_factory = sqlite3.Row`，取值 `row["col"]`，不按下标。

---

## 7. API 层（FastAPI）

- 新接口：pydantic 请求模型（继承 `BaseModel`）+ 路径 `/api/*`；
  登录白名单只加真正无需鉴权的接口（`OPEN_API_PATHS`），其余一律要登录态。
- 错误统一 `HTTPException(status_code=..., detail=中文消息)`。
- 响应结构改动 = **契约变更**：必须同步 `web/static/` 前端与 `ARCHITECTURE.md` 第 5 节表格。
- 分页 `limit` ≤ 5000。

---

## 8. 前端（web/static）

- 原生 JS + vendor 里的 ECharts，**零构建、零 npm、零新框架**。
- 只通过 `/api/*` 取数；业务口径（如总额怎么算）一律用后端算好的值，
  **禁止**在前端复算口径。
- 第三方库只放 `vendor/`，升级要说明理由。

---

## 9. 测试

- 风格：`unittest.TestCase`（pytest 兼容跑：`python -m pytest tests -q`）。
- **禁止**：真实 API 调用、真实账号文件、网络依赖、读写仓库根 `data/`。
- SQLite 一律 `:memory:`；文件类 sink 用 `tempfile.mkdtemp()`。
- 修 bug **先写复现测试再修**；事故类测试注明背景（参考 `test_period_bound_format`
  「线上曾因月粒度传 2026-12-01 报 Telemetry.InvalidParams」的注释传统）。
- 口径相关改动必须补 TestSummary / TestSinks 断言。
- 可选依赖环境用 `skipTest`（参考 `TestApi.setUp` 对 fastapi/httpx 的处理）。

---

## 10. 文档与提交

- 接口 / 口径 / 配置 / 表结构变更，必须同步：`README.md`、`ARCHITECTURE.md`、`config.example.json`。
- 提交信息：conventional commits 前缀 + 中文描述——`feat:` / `fix:` / `docs:` / `refactor:` / `test:` / `chore:`，
  例如 `feat: 支持按 API_KEY_ID 维度推送记账`。
- 一次提交一个主题；与主题无关的重排、重命名、格式化不混进来。

---

## 11. Agent 行为约束（硬性规则）

以下针对在本仓库工作的 AI agent（含自动改代码的会话），与第 1 节铁律同级：

1. **动手前先读**：目标模块现状 + `ARCHITECTURE.md` 相关章节；本规范与代码现状冲突时，
   停下来问所有者，不要自行仲裁。
2. **红线即停**：涉及「口径三条约定」、「RECORD_KEY 唯一键」、SCHEMA 既有列变更、
   `.gitignore` 收缩、删除依赖——一律先确认，不得自作主张。
3. **贴风格，不贴个性**：新代码必须延续既有风格（中文注释、typing 大写泛型、专用异常类）；
   禁止顺手引入项目未使用的新范式（全面 pydantic 化、整仓 black 重排、加 lint 配置等），
   除非任务明确要求。
4. **改完必测**：任何 `.py` 改动后运行 `python -m pytest tests -q`，红灯不算完成；
   只改文档/配置模板可不跑。测试结果如实写进交付说明。
5. **密钥零接触**：不把 `accounts.json` / `config.json` 的真实值读进上下文；
   不打印、不回显、不写入任何输出物；示例一律用 `*.example.json` 或占位值。
6. **最小改动**：只改与任务直接相关的行；不顺手重构、不顺手改格式、不顺手升级依赖。
7. **依赖分家**：`requirements.txt`（全量）与 `requirements.deploy.txt`（部署最小集）分开维护；
   新增依赖必须说明理由与用途，未经确认不加。
8. **契约不猜**：API 字段名以 `ARCHITECTURE.md` 第 5 节 + `web/static` 现状为准；
   对不上时问，不要发明新字段。
9. **文档同步是完成条件**：动了契约而没同步 README + ARCHITECTURE = 任务未完成。
10. **诚实汇报**：交付说明写清「改了什么 / 为什么 / 测试结果」；没测的说没测，
    不确定的标不确定，禁止把猜测包装成事实。

---

## 12. 提交前自查清单

- [ ] `python -m pytest tests -q` 全绿
- [ ] 无密钥、真实账号数据进入改动
- [ ] 口径三条约定未被破坏（或有测试保护的显式变更）
- [ ] 新配置项四处同步（DEFAULTS / 模板 / example / README）
- [ ] 契约变更已同步 README + ARCHITECTURE
- [ ] 提交信息符合 `type: 中文描述`
- [ ] 改动范围与任务一致，没有夹带
