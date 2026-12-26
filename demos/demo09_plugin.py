# -*- coding: utf-8 -*-
"""Demo 09 · 自定义连接器插件开发（plugin_sdk）。

把 ``demos/demo09_plugin/weather_cost`` 复制到临时插件目录，用
``PluginManager`` 加载并通过 Hub 采集。展示：审计/加载/自检/禁用。
"""

from __future__ import annotations

import json
import shutil

from _bootstrap import expect, fresh_dir, make_hub, step, title


def main() -> int:
    work = fresh_dir("demo09")
    plugins_dir = work / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    source_dir = work.parent.parent / "demo09_plugin" / "weather_cost"
    target_dir = plugins_dir / "weather_cost"
    shutil.copytree(source_dir, target_dir)

    cfg_path = work / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "db_path": str(work / "costhub.db"),
                "archive_dir": str(work / "archive"),
                "accounts_file": str(work / "accounts.json"),
                "targets_file": str(work / "targets.json"),
                "plugins": {"dir": str(plugins_dir), "enabled": True},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (work / "accounts.json").write_text(
        json.dumps(
            {"accounts": {"demo-wx": {
                "connector": "weather_cost",
                "description": "虚构演示账号（天气 API 费用插件）",
            }}},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (work / "targets.json").write_text(
        json.dumps({"targets": {}}, ensure_ascii=False), encoding="utf-8"
    )

    from costhub.config import Config
    from costhub.connectors import CONNECTORS
    from costhub.plugins import PluginManager

    title("Demo 09 · 自定义连接器插件开发（plugin_sdk）")
    cfg = Config.load(str(cfg_path))
    manager = PluginManager(cfg, plugins_dir=str(plugins_dir))

    step("加载插件目录并查看状态")
    items = manager.load_all()
    record = next((it for it in items if it.get("id") == "weather_cost"), None)
    print(f"  插件状态: {record.get('status') if record else '(未发现)'} "
          f"name={record.get('name') if record else ''}")
    expect(record is not None and record.get("status") == "ok",
           "weather_cost 插件加载成功（status=ok）")
    check = manager.check_plugin("weather_cost")
    print(f"  check_plugin: ok={check.get('ok')} errors={check.get('errors')}")
    expect(check.get("ok") is True, "插件静态审计与自检通过")
    expect("weather_cost" in CONNECTORS, "插件连接器已注册到 L1 注册表")

    step("通过 Hub 采集插件数据源")
    hub = make_hub(work, plugins={"dir": str(plugins_dir), "enabled": True})
    try:
        result = hub.collect(
            "weather_cost",
            account="demo-wx",
            start="2026-12-01",
            end="2026-12-03",
            granularity="DAY",
            connector_options={"daily_amount": 12.5},
        )
        print(f"  raw_count={result.raw_count} expense_count={result.expense_count} "
              f"inserted={result.inserted}")
        expect(result.raw_count == 3 and result.expense_count == 3,
               "3 天共生成并入库 3 条费用")
        summary = hub.summary(granularity="DAY")
        print(f"  total_amount_base={summary['total_amount_base']:.2f} "
              f"by_vendor={ {r['key']: r['amount_base'] for r in summary['by_vendor']} }")
        expect(abs(summary["total_amount_base"] - 37.5) < 1e-9,
               "合计 = 3 天 × 12.5 = 37.5 CNY")
        exp = hub.records()[0]
        expect(exp.source == "weather_cost" and exp.vendor == "saas",
               "入库来源为插件名 weather_cost，供应商按插件声明映射为 saas")
    finally:
        hub.close()

    step("禁用插件（从注册表摘除）")
    disabled = manager.disable("weather_cost")
    print(f"  disable status={disabled.get('status')} "
          f"still_registered={'weather_cost' in CONNECTORS}")
    expect(disabled.get("ok") is True and "weather_cost" not in CONNECTORS,
           "禁用后插件连接器已从注册表摘除")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
