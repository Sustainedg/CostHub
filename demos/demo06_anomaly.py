# -*- coding: utf-8 -*-
"""Demo 06 · 异常检测与对账。

一次导入同时制造三类问题：
  * 对账不一致（total 50 vs detail 10+20=30）；
  * 有明细但没有合计行（missing_total）；
  * 单笔金额尖峰（同供应商 500 超过中位数 10 的 5 倍）与同期混币种。
"""

from __future__ import annotations

from _bootstrap import (
    RECORD_TYPE_TOTAL,
    expect,
    fresh_dir,
    make_hub,
    make_raw,
    step,
    title,
)


def main() -> int:
    work = fresh_dir("demo06")
    hub = make_hub(work)
    try:
        title("Demo 06 · 异常检测与对账")

        records = [
            # 对账不一致：2026-12-01 合计 50，明细 10 + 20 = 30
            make_raw(
                connector="aliyun_bailian", vendor="aliyun_bailian",
                account="recon-acct", occurred_at="2026-12-01",
                amount=10.0, transaction_id="r1", item="qwen-max",
            ),
            make_raw(
                connector="aliyun_bailian", vendor="aliyun_bailian",
                account="recon-acct", occurred_at="2026-12-01",
                amount=20.0, transaction_id="r2", item="qwen-max",
            ),
            make_raw(
                connector="aliyun_bailian", vendor="aliyun_bailian",
                account="recon-acct", occurred_at="2026-12-01",
                amount=50.0, transaction_id="r-total",
                record_type=RECORD_TYPE_TOTAL, item="qwen-max",
            ),
            # 缺合计行
            make_raw(
                connector="aliyun_bailian", vendor="aliyun_bailian",
                account="recon-acct", occurred_at="2026-12-02",
                amount=10.0, transaction_id="r3", item="qwen-max",
            ),
        ]
        # 尖峰：同供应商 5 天 10 + 1 天 500（中位数 10，500 > 10×5）
        for idx, amount in enumerate([10.0, 10.0, 10.0, 10.0, 10.0, 500.0], start=3):
            records.append(
                make_raw(
                    connector="openai", vendor="openai", account="spike-acct",
                    occurred_at=f"2026-12-{idx:02d}", amount=amount,
                    currency="CNY", transaction_id=f"s{idx - 2}", item="gpt-4o",
                )
            )
        # 同期混币种
        records.extend([
            make_raw(
                connector="openai", vendor="openai", account="fx-acct",
                occurred_at="2026-12-09", amount=10.0, currency="CNY",
                transaction_id="f1", item="gpt-4o",
            ),
            make_raw(
                connector="openai", vendor="openai", account="fx-acct",
                occurred_at="2026-12-09", amount=2.0, currency="USD",
                transaction_id="f2", item="gpt-4o",
            ),
        ])

        result = hub.import_records(
            records, source="openai", account="", archive=False
        )
        print(f"  expense_count={result.expense_count} "
              f"reconcile_mismatch={result.reconcile_mismatch} "
              f"reconcile_missing={result.reconcile_missing} "
              f"anomalies={result.anomalies}")

        step("对账结果（recon-acct）")
        own_recons = [r for r in hub.reconciliations() if r["account"] == "recon-acct"]
        for r in sorted(own_recons, key=lambda x: x["period"]):
            print(f"  {r['period']} [{r['status']}] total={r['total_amount_base']:.2f} "
                  f"detail={r['detail_amount_base']:.2f} diff={r['diff']:.2f}")
        expect(any(r["period"] == "2026-12-01" and r["status"] == "mismatch"
                   for r in own_recons),
               "2026-12-01 合计 50 与明细 30 核对不一致（mismatch）")
        expect(any(r["period"] == "2026-12-02" and r["status"] == "missing_total"
                   for r in own_recons),
               "2026-12-02 只有明细没有合计行（missing_total）")

        step("异常检测结果")
        kinds: dict = {}
        for item in hub.anomalies():
            kinds[item["kind"]] = kinds.get(item["kind"], 0) + 1
        print(f"  异常类型统计: {kinds}")
        spikes = hub.anomalies(kind="spike")
        mixed = hub.anomalies(kind="period_mismatch")
        missing = hub.anomalies(kind="missing_total")
        for item in spikes:
            print(f"  [spike] {item['message']}")
        expect(len(spikes) == 1, "检测到 1 条尖峰（500 超过中位数 10 的 5 倍）")
        expect(len(mixed) == 1, "检测到 1 期混币种（fx-acct 同日 CNY + USD）")
        expect(len(missing) >= 1, "检测到缺少合计行的异常")
    finally:
        hub.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
