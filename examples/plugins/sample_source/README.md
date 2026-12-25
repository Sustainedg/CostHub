# 示例数据源插件（sample_source）

最小可运行的 CostHub 数据源插件模板：

- 只 `import costhub.plugin_sdk`，不触碰 Hub / SQLite / 内部模块；
- 通过 `plugin.json` 的 `config_schema` 声明可配置项，安装后 Web 端自动生成表单；
- `collect()` 按 `start` / `end` / `granularity` 生成确定性示例费用，重复采集幂等。

本地打包与安装：

```bash
cd examples/plugins/sample_source
zip -r sample_source.zip plugin.json plugin.py

python -m costhub plugins check sample_source   # 安装后可运行自检
```

安装后，在「系统设置 → 账号」中新增账号并选择连接器 `sample_source`，
即可在「数据源」中一键采集示例费用。
