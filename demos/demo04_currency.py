# -*- coding: utf-8 -*-
"""Demo 04 · 多币种统一折算。

展示：
  * USD / EUR / CNY 明细按内置汇率折算到基准币 CNY，原币 amount 保留；
  * 税额 / 税前额按同一汇率折算；
  * 缺失币种打 ``currency_missing`` 标记并用默认币种兜底；
  * 不支持的币种被跳过并留下可定位的 warning，而不是静默当 0。
"""

from __future__ import annotations

from _bootstrap import expect, fresh_dir, make_hub, make_raw, step, title


def main() -> int:
    work = fresh_dir("demo04")
    hub = make_hub(work)
    try:
        title("Demo 04 · 多币种统一折算（基准币 CNY）")
        records = [
            make_raw(
                connector="openai", vendor="openai", account="demo-a",
                occurred_at="2026-12-01", amount=100.0, currency="USD",
                tax_amount=10.0, pretax_amount=90.0,
                transaction_id="usd-1", item="gpt-4o", fee_type="usage",
            ),
            make_raw(
                connector="aws", vendor="aws", account="demo-a",
                occurred_at="2026-12-02", amount=50.0, currency="EUR",
                transaction_id="eur-1", item="EC2", fee_type="usage",
            ),
            make_raw(
                connector="aliyun_bailian", vendor="aliyun_bailian",
                account="demo-a", occurred_at="2026-12-03",
                amount=68.0, currency="CNY",
                transaction_id="cny-1", item="qwen-max", fee_type="usage",
            ),
            make_raw(
                connector="saas", vendor="saas", account="demo-a",
                occurred_at="2026-12-04", amount=20.0, currency=None,
                transaction_id="cny-missing", item="Notion 月费",
                fee_type="subscription",
            ),
            make_raw(
                connector="openai", vendor="openai", account="demo-a",
                occurred_at="2026-12-05", amount=10.0, currency="XYZ",
                transaction_id="bad-currency", item="gpt-4o", fee_type="usage",
            ),
        ]
        result = hub.import_records(
            records, source="openai", account="demo-a", archive=False
        )
        print(
            f"原始 {result.raw_count} 条 -> 标准化 {result.expense_count} 条，"
            f"新增 {result.inserted}，warnings={len(result.warnings)}"
        )
        expect(result.raw_count == 5 and result.expense_count == 4,
               "不支持的币种 XYZ 被跳过（5 条原始 -> 4 条 Expense）")
        expect(any("XYZ" in w for w in result.warnings),
               "warning 定位到不支持的币种 XYZ")

        step("逐条查看原币 / 汇率 / 基准币 / 标记")
        for exp in hub.records():
            print(
                f"  {exp.source:<15} {exp.currency:<4} amount={exp.amount:>7.2f} "
                f"rate={exp.exchange_rate:.2f} amount_base={exp.amount_base:>8.2f} "
                f"flags={exp.flags}"
            )
        missing = next(e for e in hub.records() if e.transaction_id.endswith("cny-missing"))
        expect(missing.currency == "CNY"
               and abs(missing.amount_base - 20.0) < 1e-9
               and "currency_missing" in missing.flags,
               "缺失币种按默认币种 CNY 兜底并打 currency_missing 标记")

        step("汇总（amount_base 统一折算）")
        summary = hub.summary(granularity="DAY")
        print(f"  total_amount_base={summary['total_amount_base']:.2f} "
              f"total_tax_base={summary['total_tax_base']:.2f} "
              f"total_pretax_base={summary['total_pretax_base']:.2f}")
        print("  by_currency =", {r["currency"]: r["amount"] for r in summary["by_currency"]})
        expect(abs(summary["total_amount_base"] - 1185.5) < 1e-6,
               "合计 = 100×7.10 + 50×7.75 + 68 + 20 = 1185.5")
        expect(abs(summary["total_tax_base"] - 71.0) < 1e-6,
               "税额按同一汇率折算：USD 10 × 7.10 = 71.0")
        expect(abs(summary["total_pretax_base"] - 639.0) < 1e-6,
               "税前额按同一汇率折算：USD 90 × 7.10 = 639.0")
        currencies = {r["currency"]: r["amount"] for r in summary["by_currency"]}
        expect(currencies.get("USD") == 100.0 and currencies.get("EUR") == 50.0,
               "by_currency 保留原币金额（USD 100 / EUR 50）")
    finally:
        hub.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
