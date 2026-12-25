# CostHub 编码规范

适用于仓库中的开发、代码生成和评审。先按数据流定位改动，再按导入表检查边界。运行方式见 [README](README.md)，表结构和查询契约见 [架构说明](ARCHITECTURE.md)。

## 四层数据流

**第一层 连接器 → 第二层 标准化 → 第三层 费用管理中心 → 第四层 业务出口**

| 需求 | 代码位置 | 输入、输出和限制 |
|---|---|---|
| 对接账单、分页、签名、解析厂商字段 | L1 `connectors/` | `BaseConnector.collect()` 产出 `RawRecord`。区分明细和合计，保留原始账单字段。不得换算基准币、写库或推送。 |
| 统一时间、币种、金额、供应商、费用类型和交易编号 | L2 `normalization/` | `Normalizer.normalize()` 将单条 `RawRecord` 转为 `Expense`。复用 `rules.py`、`currency.py`、`timeparse.py`、`taxonomy.py`。不访问厂商、数据库或出口。 |
| 入库、去重、核对、分类、异常、归档、查询 | L3 `hub/` | 在线走 `ExpenseHub.collect()`，离线原始记录走 `import_records()`。两条路径的业务规则保持一致。对外提供费用和查询结果。 |
| 记账、制表、生成报表、向外部 API 投递 | L4 `integrations/` | `BaseIntegration.deliver()` 接收已选定的 `Expense` 和上下文，返回投递报告。只做目标格式映射、分批和交付，不读取原始账单或自行查库。 |

例如，新增 SaaS 账单列名映射放在 L1，补充币种别名放在 L2，按关键字归类放在 L3，修改财务 CSV 表头放在 L4。入站 HTTP 路由在 `api/app.py`，出站 HTTP 请求在 `integrations/api.py`。

## Python 导入边界

下表列出本包之外允许引用的项目模块。同包内部可相互引用，避免循环导入。

| 调用方 | 可导入 |
|---|---|
| 根 `__init__.py`、`core`、`config.py` | 无其他项目模块 |
| `accounts.py` | `core`、`connectors`（仅用于把凭证解析委托给连接器插件） |
| `targets.py` | `core`、`integrations`（财务目标配置、选项解析与按出口 Schema 脱敏） |
| `connectors`、`normalization`、`integrations` | `core` |
| `hub` | `core`。仅 `service.py` 可调用连接器和标准化器，`db.py` 可在旧账迁移时复用标准化逻辑 |
| `plugin_sdk.py` | `core`、`connectors`、`integrations`（社区插件唯一稳定公开入口） |
| `plugins.py` | `core`、`config`、`connectors`、`integrations`（禁止 `hub` 与 `sqlite3`） |
| `api`、`cli.py`、`jobs.py` | `accounts`、`targets`、`config`、`core`、`hub`、`connectors`、`integrations`、`plugins` |
| `__main__.py` | `cli` |

- `core` 放共享模型、常量、错误、注册表和纯函数。禁止放厂商 SDK、配置读取和业务编排。
- 入口负责参数校验、读取配置、展示插件元信息、调用 Hub 和投递；登录鉴权与可视化系统设置（`api/settings_service.py`）只做鉴权、配置/账号文件脱敏读写与参数校验。禁止绕过 Hub 调用采集、直接执行 SQL 或复制费用计算逻辑。看板通过 `/api/*` 取数，保留现有响应字段和兼容别名。
- `hub/auth.py` 在 Hub 层访问 SQLite 管理管理员账户与会话；除 `api/app.py` 的 `OPEN_API_PATHS` 外，`/api/*` 必须登录。凭证必须来自账号显式配置，禁止静默回落默认环境变量凭证链或虚构默认/演示账号。
- 仅 Hub 可使用 SQLite。SQL 值使用绑定参数，动态列名使用白名单。变更表结构时覆盖空库初始化、旧库升级和重复迁移。
- `tests/test_architecture.py` 检查静态导入和 SQLite 边界。动态加载、实际调用、第三方依赖和前端逻辑需人工评审。不得通过动态导入或转导出绕开规则。

## 费用正确性

1. **金额**。保留原币 `amount`、`currency` 与汇率。跨币汇总使用同一基准币的 `amount_base`，税额和税前额按相同汇率折算。复用现有精度设置，展示舍入不得回写。缺失值与真实零值分开处理，回退要有 `flags` 或明确的错误记录。
2. **身份**。L2 将 `raw.connector` 映射到 `Expense.source`，缺交易号时使用 `synthesize_transaction_id()`，统一调用 `core.models.compute_dedup_key()`。禁止使用随机数、采集时刻或列表位置标识账单。批内同键保留最后一条，跨批同键更新。
3. **冲突风险**。现有交易号路径只按来源和交易号识别，不自动区分账号。合成编号包含连接器、账号、周期、粒度、行类型、条目、币种和维度。新来源应验证跨账号、跨币种和明细与合计是否撞键。局部唯一的编号需按稳定业务范围区分并保留原值。修改已有键前给出历史数据和出口投递状态的迁移方案。
4. **统计**。默认消费只计 `detail`，`total` 用于核对。DAY 与 MONTH 分开处理。`summary` 可回退或按月上卷，保留 `granularity_rows`。`records`、`export`、`push` 指定粒度时严格过滤。分页总数与列表共用筛选条件。
5. **投递**。复用 `integrations/base.py` 的粒度和幂等工具。追加型出口只在成功后记录状态，远端重试复用幂等键，快照型报表重复生成结果应一致。验证部分失败后重试不会漏送或重复入账。

验收样例：同一账号同一周期有两条 DAY 明细 30、70，一条 DAY 合计 100，另有 MONTH 明细 100，均为 CNY。按日和按月各查一次，消费都应为 100。重放同一批数据后行数不变，指定 DAY 推送时不得混入 MONTH。

## 编码与交付

- Python 使用 UTF-8、四空格缩进。模块、函数、变量用 `snake_case`，类用 `PascalCase`，常量用 `UPPER_SNAKE_CASE`。公共接口标注参数和返回类型，中文文档字符串说明单位、粒度、副作用及异常。沿用现有文件风格，避免无关重排。
- 插件继承对应基类，用 `@register(...)` 注册稳定名称，并在本包 `__init__.py` 导入。连接器默认参数、能力（`capabilities`）、供应商别名、维度词典、默认分类和凭证解析（`resolve_credentials`）都在连接器类上声明，不写进全局配置或共享词典表。同步更新脱敏示例、README 和注册测试。厂商 SDK 与可选依赖按需加载，Excel 保留无 `openpyxl` 时的 CSV 回退。
- 使用 `core/errors.py` 对应层的异常，转换异常保留因果链。网络调用设置超时。批量处理跳过坏行时应能定位原因，禁止把请求失败当作零费用。
- 密钥仅在需要时解析。日志、异常、归档、测试夹具和 `/api/meta` 不得包含凭证、授权头或带密钥的 URL。只提交示例配置，不提交本地配置、数据库、账单或投递状态。
- 测试使用 `unittest`、临时目录、模拟响应和虚构账号。L1 验证原始字段、空页和失败，L2 验证缺失值与重复转换，L3 验证重放及统计口径，L4 验证产物、失败重试和幂等。改动哪一层就补对应回归用例，跨层变更补端到端用例。

提交前从仓库根目录执行以下命令，并说明涉及的层、契约变化、迁移影响和测试结果。

```powershell
python -m unittest discover -s tests -p "test_architecture.py"
python -m unittest discover -s tests -v
```
