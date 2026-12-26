# -*- coding: utf-8 -*-
"""Demo 03 · 口径演示（规范里的验收样例）。

同一账号同一周期：两条 DAY 明细 30、70，一条 DAY 合计 100，另有 MONTH 明细 100。
验收：按日和按月各查一次消费都是 100；重放后行数不变；指定 DAY 推送不混入 MONTH。
"""

from __future__ import annotations

import json

from _bootstrap import (
    RECORD_TYPE_DETAIL,
    RECORD_TYPE_TOTAL,
    expect,
    fresh_dir,
    make_hub,
    make_raw,
    step,
    title,
)


def _acceptance_records() -> list:
    common = dict(
        connector="aliyun_bailian",
        vendor="aliyun_bailian",
        account="demo-a",
        occurred_at="2026-12-01",
        currency="CNY",
        item="qwen-max",
        fee_type="usage",
    )
    return [
        make_raw(**common, amount=30.0, granularity="DAY",
                 record_type=RECORD_TYPE_DETAIL, transaction_id="day-30"),
        make_raw(**common, amount=70.0, granularity="DAY",
                 record_type=RECORD_TYPE_DETAIL, transaction_id="day-70"),
        make_raw(**common, amount=100.0, granularity="DAY",
                 record_type=RECORD_TYPE_TOTAL, transaction_id="day-total"),
        make_raw(**common, amount=100.0, granularity="MONTH",
                 record_type=RECORD_TYPE_DETAIL, transaction_id="month-100"),
    ]


def main() -> int:
    work = fresh_dir("demo03")
    hub = make_hub(work)
    try:
        title("Demo 03 · 口径演示：DAY/MONTH 隔离 + detail/total + 重放")
        records = _acceptance_records()
        hub.import_records(
            records, source="aliyun_bailian", account="demo-a", archive=False
        )
        expect(hub.stats()["expense_rows"] == 4, "4 条原始记录落库（2 DAY明细 + 1 DAY合计 + 1 MONTH明细）")

        step("按日查询（默认只统计 detail，total 行只用于对账）")
        day = hub.summary(granularity="DAY")
        print(f"  granularity={day['granularity']} total_amount_base={day['total_amount_base']}")
        expect(abs(day["total_amount_base"] - 100.0) < 1e-9 and day["granularity"] == "DAY",
               "summary(DAY) = 30 + 70 = 100")

        step("按月查询")
        month = hub.summary(granularity="MONTH")
        print(
            f"  granularity={month['granularity']} "
            f"total_amount_base={month['total_amount_base']}"
        )
        expect(abs(month["total_amount_base"] - 100.0) < 1e-9
               and month["granularity"] == "MONTH",
               "summary(MONTH) = 100（MONTH 明细）")

        step("明细粒度硬过滤（records 的 --granularity 语义）")
        day_rows = hub.records(granularity="DAY")
        month_rows = hub.records(granularity="MONTH")
        print(f"  DAY 明细条数={len(day_rows)} MONTH 明细条数={len(month_rows)}")
        expect(len(day_rows) == 2 and all(r.granularity == "DAY" for r in day_rows),
               "records(granularity='DAY') 只返回 2 条 DAY 明细")
        expect(len(month_rows) == 1 and month_rows[0].granularity == "MONTH",
               "records(granularity='MONTH') 只返回 1 条 MONTH 明细")
        total_rows = hub.records(record_type="total")
        expect(len(total_rows) == 1 and abs(total_rows[0].amount_base - 100.0) < 1e-9,
               "records(record_type='total') 可单独查到合计行 100")

        step("重放同一批数据")
        hub.import_records(
            _acceptance_records(), source="aliyun_bailian", account="demo-a", archive=False
        )
        expect(hub.stats()["expense_rows"] == 4, "重放后行数仍为 4")
        expect(abs(hub.summary(granularity="DAY")["total_amount_base"] - 100.0) < 1e-9,
               "重放后 DAY 汇总仍为 100")

        step("指定 DAY 推送：不混入 MONTH（复现 push --granularity DAY）")
        from costhub.integrations import create_integration

        day_items = hub.records(granularity="DAY")
        expect(len(day_items) == 2 and all(r.granularity == "DAY" for r in day_items),
               "推送候选只包含 DAY 明细")
        integration = create_integration(
            "analytics",
            {
                "path": str(work / "day_report.json"),
                "markdown_path": str(work / "day_report.md"),
                "granularity": "DAY",
            },
        )
        integration.deliver(day_items)
        report = json.loads((work / "day_report.json").read_text(encoding="utf-8"))
        summary = report["summary"]
        print(f"  报告 summary: granularity={summary['granularity']} "
              f"count={summary['count']} total={summary['total_amount_base']} "
              f"excluded_other_granularity={summary['excluded_other_granularity']}")
        expect(summary["granularity"] == "DAY" and summary["count"] == 2
               and abs(summary["total_amount_base"] - 100.0) < 1e-9
               and summary["excluded_other_granularity"] == 0,
               "DAY 推送报告只含 DAY 明细（2 条 / 100 元）")

        step("回退语义：库中只有 MONTH 数据时按 DAY 查询")
        fallback_dir = work / "only_month"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        fb_hub = make_hub(fallback_dir)
        try:
            fb_hub.import_records(
                [make_raw(
                    connector="aliyun_bailian", vendor="aliyun_bailian",
                    account="demo-a", occurred_at="2026-12-01",
                    amount=100.0, granularity="MONTH",
                    transaction_id="month-only",
                )],
                source="aliyun_bailian", account="demo-a", archive=False,
            )
            fb = fb_hub.summary(granularity="DAY")
            expect(fb["granularity"] == "MONTH->DAY"
                   and abs(fb["total_amount_base"] - 100.0) < 1e-9,
                   "只有 MONTH 数据时按 DAY 查询：回退标签 MONTH->DAY，合计仍为 100")
        finally:
            fb_hub.close()
    finally:
        hub.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
