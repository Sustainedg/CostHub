# -*- coding: utf-8 -*-
"""Demo 02 · 幂等重放与去重。

验证三件事：
  1. 同一批数据重复导入，行数/总额都不变（跨批幂等 update）；
  2. 同一批内相同 dedup_key 只保留最后一条；
  3. 跨批再次导入相同交易编号时更新金额而不是新增行。
"""

from __future__ import annotations

from _bootstrap import expect, fresh_dir, make_hub, make_raw, step, title


def _batch() -> list:
    return [
        make_raw(
            connector="aliyun_bailian", vendor="aliyun_bailian",
            account="demo-a", occurred_at="2026-12-01",
            amount=10.0 * i, transaction_id=f"tx-{i}",
            item="qwen-max", fee_type="usage",
        )
        for i in (1, 2, 3, 4)
    ]


def main() -> int:
    work = fresh_dir("demo02")
    hub = make_hub(work)
    try:
        title("Demo 02 · 幂等重放与去重")

        step("第一次导入 4 条明细")
        first = hub.import_records(
            _batch(), source="aliyun_bailian", account="demo-a", archive=False
        )
        rows_1 = hub.stats()["expense_rows"]
        total_1 = hub.summary(granularity="DAY")["total_amount_base"]
        print(f"  inserted={first.inserted} updated={first.updated} "
              f"rows={rows_1} total={total_1:.2f}")
        expect(first.inserted == 4 and rows_1 == 4, "首次导入新增 4 行")

        step("原样重放同一批数据")
        second = hub.import_records(
            _batch(), source="aliyun_bailian", account="demo-a", archive=False
        )
        rows_2 = hub.stats()["expense_rows"]
        total_2 = hub.summary(granularity="DAY")["total_amount_base"]
        print(f"  inserted={second.inserted} updated={second.updated} "
              f"rows={rows_2} total={total_2:.2f}")
        expect(second.inserted == 0 and second.updated == 4,
               "重放命中已有 dedup_key：只 update，不 insert")
        expect(rows_2 == 4, "重放后行数仍为 4")
        expect(abs(total_1 - total_2) < 1e-9, "重放后总金额不变")

        step("批内同 dedup_key：保留最后一条（厂商后补金额更准）")
        dup_batch = [
            make_raw(
                connector="aliyun_bailian", vendor="aliyun_bailian",
                account="demo-a", occurred_at="2026-12-05",
                amount=10.0, transaction_id="dup-1",
                item="qwen-max", fee_type="usage",
            ),
            make_raw(
                connector="aliyun_bailian", vendor="aliyun_bailian",
                account="demo-a", occurred_at="2026-12-05",
                amount=25.0, transaction_id="dup-1",
                item="qwen-max", fee_type="usage",
            ),
        ]
        dup_res = hub.import_records(
            dup_batch, source="aliyun_bailian", account="demo-a", archive=False
        )
        dup_row = next(e for e in hub.records() if e.transaction_id == "dup-1")
        print(f"  duplicates={dup_res.duplicates} inserted={dup_res.inserted} "
              f"落库金额={dup_row.amount:.2f} dedup_key={dup_row.dedup_key[:12]}…")
        expect(dup_res.duplicates == 1 and abs(dup_row.amount - 25.0) < 1e-9,
               "批内重复丢弃先出现的 10，保留后出现的 25")
        expect(hub.stats()["expense_rows"] == 5, "批内去重后总行数为 5")

        step("跨批更新：同交易编号金额变化")
        hub.import_records(
            [make_raw(
                connector="aliyun_bailian", vendor="aliyun_bailian",
                account="demo-a", occurred_at="2026-12-01",
                amount=99.0, transaction_id="tx-1",
                item="qwen-max", fee_type="usage",
            )],
            source="aliyun_bailian", account="demo-a", archive=False,
        )
        updated_row = next(e for e in hub.records() if e.transaction_id == "tx-1")
        expect(abs(updated_row.amount - 99.0) < 1e-9
               and hub.stats()["expense_rows"] == 5,
               "跨批同键更新金额为 99，行数仍为 5")
        expect(abs(hub.summary(granularity="DAY")["total_amount_base"] - 214.0) < 1e-6,
               "合计 = 99 + 20 + 30 + 40 + 25 = 214")
    finally:
        hub.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
