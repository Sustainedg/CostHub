"""百炼成本归集平台。

模块划分：
  config      —— 应用配置（config.json）
  models      —— 领域模型 CostRecord + 维度字典
  db          —— SQLite 存储层（建表 / 幂等写入）
  collectors  —— 数据采集器（modelstudio / 可扩展 bssopenapi 等）
  services    —— 查询与聚合服务
  accounting  —— 记账系统对接接口（sink 插件）
  api         —— HTTP API（FastAPI）+ 看板
  cli         —— 命令行入口
"""

__version__ = "0.2.0"
