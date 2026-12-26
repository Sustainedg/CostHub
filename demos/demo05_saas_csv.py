# -*- coding: utf-8 -*-
"""Demo 05 · SaaS 手工账单采集（唯一零密钥的真实连接器）。

准备一份虚构的 SaaS 订阅账单 CSV，走完整的 ``ExpenseHub.collect('saas', ...)``
路径（连接器解析 -> 标准化 -> 去重 -> 分类 -> 入库 -> 核对/异常 -> 归档）。
缺金额的坏行会被跳过并写进 warnings，不会静默丢弃。
"""

from __future__ import annotations

from _bootstrap import expect, fresh_dir, make_hub, step, title

CSV_TEXT = """日期,金额,币种,供应商,项目,费用类型,交易编号
2026-12-01,68,CNY,Notion,Notion 月费,subscription,saas-1
2026-12-02,12.5,USD,Figma,Figma 席位,subscription,saas-2
2026-12-03,,CNY,Slack,Slack 月费,subscription,saas-3
"""


def main() -> int:
    work = fresh_dir("demo05")
    csv_path = work / "saas_statement.csv"
    csv_path.write_text(CSV_TEXT, encoding="utf-8")

    hub = make_hub(work)
    try:
        title("Demo 05 · SaaS 手工账单采集（CSV）")

        step("通过 Hub 采集 saas 账单文件")
        result = hub.collect(
            "saas",
            account="demo-saas",
            start="2026-12-01",
            end="2026-12-31",
            granularity="DAY",
            connector_options={"statement_file": str(csv_path)},
        )
        print(
            f"  raw_count={result.raw_count} expense_count={result.expense_count} "
            f"inserted={result.inserted} archives={result.archives}"
        )
        expect(result.raw_count == 2 and result.expense_count == 2,
               "2 条有效账单行入 Expense，1 条缺金额坏行被跳过")
        expect(any("第 3 行" in w for w in result.warnings),
               "坏行告警可定位到「第 3 行」")
        print(f"  warning: {result.warnings[0] if result.warnings else '(无)'}")

        step("明细与维度")
        for exp in hub.records():
            print(
                f"  {exp.source:<5} {exp.vendor:<5} {exp.item:<15} "
                f"{exp.amount:>6.2f} {exp.currency} -> {exp.amount_base:>7.2f} CNY "
                f"dims={exp.dimensions} attrs={exp.attributes} txn={exp.transaction_id}"
            )
        expect(all(e.source == "saas" and e.vendor == "saas" for e in hub.records()),
               "source 与 vendor 都是 saas，具体产品放到 SAAS_APP 维度")

        step("按供应商汇总")
        summary = hub.summary(vendor="saas", granularity="DAY")
        print(f"  vendor=saas total_amount_base={summary['total_amount_base']:.2f} "
              f"count={summary['count']}")
        expect(abs(summary["total_amount_base"] - 156.75) < 1e-6,
               "合计 = 68 CNY + 12.5 USD×7.10 = 156.75")

        step("账单归档")
        archives = hub.archives()
        archive_files = sorted(str(p) for p in (work / "archive").rglob("*.json"))
        print(f"  archive 记录数={len(archives)} 文件数={len(archive_files)}")
        expect(len(archives) >= 1 and len(archive_files) >= 1,
               "原始账单与标准化结果已归档为 JSON 文件")
        for item in archives[:4]:
            print(f"  - {item.get('kind')} {item.get('period')} {item.get('file_path')}")
    finally:
        hub.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
