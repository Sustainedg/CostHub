# -*- coding: utf-8 -*-
"""Demo 01 · 离线 5 分钟跑通全链路（L2 标准化 -> L3 汇总）。

不联网、不需要凭证：直接用手造的 RawRecord 调 ``ExpenseHub.import_records()``，
观察供应商/币种/费用类型/交易编号被统一成 Expense，再出一份汇总。
"""

from __future__ import annotations

from _bootstrap import expect, fresh_dir, make_hub, make_raw, step, title


def main() -> int:
    work = fresh_dir("demo01")
    hub = make_hub(work)
    try:
        title("Demo 01 · 离线 5 分钟跑通全链路")

        raw_records = [
            make_raw(
                connector="aliyun_bailian", vendor="aliyun_bailian",
                account="demo-a", occurred_at="2026-12-01",
                amount=100.0, currency="CNY", transaction_id="bailian-1",
                item="qwen-max", fee_type="usage",
            ),
            make_raw(
                connector="openai", vendor="openai",
                account="demo-a", occurred_at="2026-12-02",
                amount=5.0, currency="USD", transaction_id="openai-1",
                item="gpt-4o", fee_type="usage",
            ),
            make_raw(
                connector="saas", vendor="saas",
                account="demo-b", occurred_at="2026-12-03",
                amount=68.0, currency="CNY", transaction_id="saas-1",
                item="NoteApp 团队版", fee_type="subscription",
            ),
        ]
        result = hub.import_records(
            raw_records, source="aliyun_bailian", account="demo-a", archive=False
        )
        print(
            f"原始 {result.raw_count} 条 -> 标准化 {result.expense_count} 条 -> "
            f"新增 {result.inserted} / 更新 {result.updated}"
        )

        step("标准化结果（RawRecord -> Expense）")
        for exp in hub.records():
            print(
                f"  {exp.source:<15} {exp.vendor:<15} {exp.period} {exp.granularity:<5} "
                f"{exp.amount:>8.2f} {exp.currency} x{exp.exchange_rate:.2f} "
                f"= {exp.amount_base:>8.2f} {exp.fee_type:<12} "
                f"{exp.category:<16} {exp.item}"
            )

        step("第三层汇总（默认只统计 DAY 的 detail 行，按基准币 CNY 合计）")
        summary = hub.summary(granularity="DAY")
        print(
            f"  total_amount_base={summary['total_amount_base']:.2f} "
            f"count={summary['count']} base_currency={summary['base_currency']}"
        )
        print("  by_vendor  =", {r["key"]: r["amount_base"] for r in summary["by_vendor"]})
        currencies = {r["currency"]: r["amount"] for r in summary["by_currency"]}
        print("  by_currency=", currencies)

        expect(abs(summary["total_amount_base"] - 203.5) < 1e-6,
               "合计 = 100 CNY + 5 USD×7.10 + 68 CNY = 203.5")
        expect(summary["count"] == 3, "3 条明细全部入库")
        expect(abs(currencies.get("USD", 0.0) - 5.0) < 1e-6,
               "by_currency 保留原币金额（USD 5.0）")
        expect(len(hub.records()) == 3, "records() 默认只返回 detail 明细")
    finally:
        hub.close()

    print(f"\n演示库: {work / 'costhub.db'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
