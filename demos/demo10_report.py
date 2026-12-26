# -*- coding: utf-8 -*-
"""Demo 10 · 聚合报表 + 数据分析出口。

多账号 / 多来源 / 多币种 / 混合粒度的数据，演示：
  * analytics 出口生成 JSON + Markdown 报告，DAY 报告不混入 MONTH；
  * 快照型出口重复生成结果字节级一致；
  * export 导出 CSV / JSONL，粒度严格过滤。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json

from _bootstrap import expect, fresh_dir, make_hub, make_raw, step, title


def main() -> int:
    work = fresh_dir("demo10")
    hub = make_hub(work)
    try:
        title("Demo 10 · 聚合报表 + 数据分析出口")
        hub.import_records(
            [
                make_raw(
                    connector="openai", vendor="openai", account="demo-a",
                    occurred_at="2026-12-01", amount=20.0, currency="USD",
                    transaction_id="r1", item="gpt-4o", fee_type="usage",
                ),
                make_raw(
                    connector="aws", vendor="aws", account="demo-b",
                    occurred_at="2026-12-02", amount=10.0, currency="EUR",
                    transaction_id="r2", item="EC2", fee_type="usage",
                ),
                make_raw(
                    connector="aliyun_bailian", vendor="aliyun_bailian",
                    account="demo-a", occurred_at="2026-12-03",
                    amount=30.0, currency="CNY",
                    transaction_id="r3", item="qwen-max", fee_type="usage",
                ),
                make_raw(
                    connector="aliyun_bailian", vendor="aliyun_bailian",
                    account="demo-a", occurred_at="2026-12-01",
                    amount=100.0, currency="CNY", granularity="MONTH",
                    transaction_id="m1", item="qwen-max", fee_type="usage",
                ),
            ],
            source="mixed", account="demo-a", archive=False,
        )

        step("analytics：生成 JSON + Markdown 报告（granularity=DAY）")
        from costhub.integrations import create_integration

        integration = create_integration(
            "analytics",
            {
                "path": str(work / "analytics.json"),
                "markdown_path": str(work / "analytics.md"),
                "granularity": "DAY",
            },
        )
        items = hub.records(record_type="detail")
        result = integration.deliver(items)
        report = json.loads((work / "analytics.json").read_text(encoding="utf-8"))
        summary = report["summary"]
        print(f"  report summary: granularity={summary['granularity']} "
              f"count={summary['count']} total={summary['total_amount_base']} "
              f"excluded_other_granularity={summary['excluded_other_granularity']}")
        print(f"  by_vendor: {[(r['vendor'], r['amount_base']) for r in report['by_vendor']]}")
        print(f"  产物: {result['path']} / {result['markdown_path']}")
        expect(summary["granularity"] == "DAY" and summary["count"] == 3
               and abs(summary["total_amount_base"] - 249.5) < 1e-6,
               "DAY 报告合计 = 20×7.10 + 10×7.75 + 30 = 249.5")
        expect(summary["excluded_other_granularity"] == 1,
               "1 条 MONTH 记录被排除在 DAY 报告之外")
        expect(report["by_granularity"] and len(report["by_granularity"]) == 2,
               "by_granularity 列出 DAY 与 MONTH 两套分布")

        step("快照型出口幂等：重复生成结果应一致")
        digest_1 = hashlib.sha256((work / "analytics.json").read_bytes()).hexdigest()
        md_digest_1 = hashlib.sha256((work / "analytics.md").read_bytes()).hexdigest()
        integration.deliver(items)
        digest_2 = hashlib.sha256((work / "analytics.json").read_bytes()).hexdigest()
        md_digest_2 = hashlib.sha256((work / "analytics.md").read_bytes()).hexdigest()
        expect(digest_1 == digest_2 and md_digest_1 == md_digest_2,
               "重复生成 JSON / Markdown 报告内容字节级一致")
        md_text = (work / "analytics.md").read_text(encoding="utf-8")
        print("  Markdown 报告前 8 行:")
        for line in md_text.splitlines()[:8]:
            print(f"    {line}")

        step("导出 CSV / JSONL（粒度严格过滤）")
        from costhub.core.models import (
            BUSINESS_LEDGER_FIELDS,
            expense_to_ledger_row,
            ledger_rows,
        )

        day_items = hub.records(granularity="DAY")
        month_items = hub.records(granularity="MONTH")
        csv_buf = io.StringIO()
        writer = csv.DictWriter(
            csv_buf, fieldnames=BUSINESS_LEDGER_FIELDS, extrasaction="ignore"
        )
        writer.writeheader()
        for row in ledger_rows(day_items):
            writer.writerow(row)
        (work / "cost_day.csv").write_text(csv_buf.getvalue(), encoding="utf-8")
        jsonl_body = "\n".join(
            json.dumps(expense_to_ledger_row(e), ensure_ascii=False, default=str)
            for e in month_items
        )
        (work / "cost_month.jsonl").write_text(jsonl_body + "\n", encoding="utf-8")
        day_lines = (work / "cost_day.csv").read_text(encoding="utf-8").strip().splitlines()
        month_lines = (work / "cost_month.jsonl").read_text(
            encoding="utf-8"
        ).strip().splitlines()
        print(f"  cost_day.csv 行数(含表头)={len(day_lines)}；"
              f"cost_month.jsonl 行数={len(month_lines)}")
        expect(len(day_items) == 3 and len(month_items) == 1,
               "DAY 导出 3 条、MONTH 导出 1 条，两套粒度互不混入")
        expect(len(day_lines) >= 2 and len(month_lines) == 1,
               "CSV / JSONL 文件已写出")
        top = hub.top_items(limit=3, granularity="DAY")
        print(f"  top_items = {[(r['item'], r['amount_base']) for r in top]}")
        expect(top and top[0]["item"] == "gpt-4o"
               and abs(top[0]["amount_base"] - 142.0) < 1e-6
               and abs(sum(r["amount_base"] for r in top) - 249.5) < 1e-6,
               "top_items 同口径：DAY 下 gpt-4o 142 排第一，前三合计 249.5")
    finally:
        hub.close()
    print(f"\n产物目录: {work}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
