#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""生成一份「演示数据」写入费用库，用来在没有真实凭证时预览看板。

    python scripts/seed_demo.py                # 写入 config.json 指定的库
    python scripts/seed_demo.py --db data/demo.db --days 90

演示数据覆盖多个供应商与多种币种（CNY / USD），因此会真正跑一遍
「第二层标准化（换算 + 统一口径）」和「第三层费用管理中心（去重 / 核对 / 分类）」。

数据来源固定为 ``demo``，账号名用 ``demo-*`` 前缀，
看板 / 接口里可以按 source 或 account 过滤掉，不会和真实采集的数据混在一起。
"""

from __future__ import annotations

import argparse
import os
import random
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from costhub.config import Config  # noqa: E402
from costhub.core.models import RECORD_TYPE_DETAIL, RECORD_TYPE_TOTAL, RawRecord  # noqa: E402
from costhub.hub import ExpenseHub  # noqa: E402

SOURCE = "demo"

# (vendor, connector, currency, 单日基准金额, 费用类型, 商品项前缀)
VENDORS = [
    ("aliyun_bailian", "aliyun_bailian", "CNY", 180.0, "usage", "qwen"),
    ("deepseek", "deepseek", "CNY", 60.0, "usage", "deepseek-chat"),
    ("openai", "openai", "USD", 25.0, "usage", "gpt-4o"),
    ("aws", "aws", "USD", 40.0, "postpaid", "ec2"),
    ("stripe", "stripe", "USD", 15.0, "subscription", "stripe-fee"),
    ("saas", "saas", "USD", 30.0, "subscription", "saas-seat"),
]

# 每个供应商下的商品项
ITEMS = {
    "aliyun_bailian": ["qwen-max", "qwen-plus", "qwen-turbo", "qwen-vl-max"],
    "deepseek": ["deepseek-chat", "deepseek-reasoner"],
    "openai": ["gpt-4o", "gpt-4o-mini", "text-embedding-3-large"],
    "aws": ["ec2", "s3", "cloudfront"],
    "stripe": ["stripe-fee", "stripe-charge"],
    "saas": ["saas-seat", "saas-usage"],
}

DIMENSIONS = ["MAAS_TYPE", "BASE_MODEL", "API_KEY_ID", "BUSINESS_REGION"]


def build(days: int, accounts: list[str], seed: int = 7) -> list[RawRecord]:
    """生成跨供应商、跨币种的原始记录（含每周期合计行）。"""
    rnd = random.Random(seed)
    today = date.today()
    records: list[RawRecord] = []

    for account in accounts:
        for vendor, connector, currency, base_daily, fee_type, _prefix in VENDORS:
            for i in range(days):
                d = today - timedelta(days=days - i)
                total = round(base_daily * (0.6 + rnd.random() * 0.9), 2)
                tax = round(total * 0.06, 2)
                pretax = round(total - tax, 2)

                # 周期合计行（record_type=total），第三层用它做「核对」
                records.append(
                    RawRecord(
                        connector=connector,
                        vendor=vendor,
                        account=account,
                        occurred_at=d.isoformat(),
                        amount=total,
                        currency=currency,
                        tax_amount=tax,
                        pretax_amount=pretax,
                        transaction_id=f"{connector}-{account}-{d.isoformat()}-TOTAL",
                        fee_type=fee_type,
                        item="合计",
                        granularity="DAY",
                        record_type=RECORD_TYPE_TOTAL,
                        dimensions={"MAAS_TYPE": "total"},
                        raw={"demo": True},
                    )
                )

                # 明细行：把合计拆到若干商品项
                items = ITEMS.get(vendor, ["item"])
                weights = [rnd.uniform(0.3, 1.6) for _ in items]
                total_w = sum(weights)
                for item, w in zip(items, weights):
                    amt = round(total * w / total_w, 2)
                    t = round(amt * 0.06, 2)
                    records.append(
                        RawRecord(
                            connector=connector,
                            vendor=vendor,
                            account=account,
                            occurred_at=d.isoformat(),
                            amount=amt,
                            currency=currency,
                            tax_amount=t,
                            pretax_amount=round(amt - t, 2),
                            transaction_id=f"{connector}-{account}-{d.isoformat()}-{item}",
                            fee_type=fee_type,
                            item=item,
                            quantity=rnd.randint(100, 9999),
                            unit="次",
                            granularity="DAY",
                            record_type=RECORD_TYPE_DETAIL,
                            dimensions={
                                "BASE_MODEL": item,
                                "BUSINESS_REGION": rnd.choice(
                                    ["cn-beijing", "cn-shanghai", "ap-southeast-1"]
                                ),
                            },
                            raw={"demo": True},
                        )
                    )
    return records


def main() -> int:
    p = argparse.ArgumentParser(description="生成看板演示数据")
    p.add_argument("--db", help="目标 SQLite 路径，默认取 config.json")
    p.add_argument("--config", help="配置文件路径，默认 ./config.json")
    p.add_argument("--days", type=int, default=90, help="生成多少天数据，默认 90")
    p.add_argument(
        "--accounts", nargs="*", default=["demo-prod", "demo-sub"],
        help="演示账号名列表",
    )
    args = p.parse_args()

    cfg = Config.load(args.config)
    db_path = args.db or cfg.db_path
    records = build(args.days, args.accounts)

    hub = ExpenseHub(db_path=db_path, config=cfg.data)
    try:
        result = hub.import_records(records, source=SOURCE, account=",".join(args.accounts))
    finally:
        hub.close()

    print(f"演示数据写入 {db_path}")
    print(f"  原始记录 {result.raw_count} 条 -> 标准化 {result.expense_count} 条")
    print(f"  新增 {result.inserted} / 更新 {result.updated} / 去重丢弃 {result.duplicates}")
    print(f"  金额合计 {result.amount_base:.2f} {result.base_currency}（仅明细口径）")
    print(f"  核对 {result.reconciliations} 次（不一致 {result.reconcile_mismatch}）"
          f"，异常 {result.anomalies} 条")
    print(f"  source={SOURCE}，账号={', '.join(args.accounts)}，天数={args.days}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
