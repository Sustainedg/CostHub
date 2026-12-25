# 示例财务出口插件（sample_finance_sink）

最小可运行的第四层财务出口插件模板：

- 只 `import costhub.plugin_sdk`，接收 `Expense` 列表并产出财务快照；
- `delivery_mode = "snapshot"`：同一批输入重复投递产物保持一致；
- `config_schema` 声明的 `path` / `include_total` 会由 Web 端自动渲染到财务目标表单。

打包与安装：

```bash
cd examples/plugins/sample_finance_sink
zip -r sample_finance_sink.zip plugin.json plugin.py
```

在「系统设置 → 财务目标」中新增目标，业务出口选择 `sample_finance_sink`，
配置输出路径后即可点击「立即推送」并查看投递记录。
