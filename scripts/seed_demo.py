#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""生成一份「演示数据」写入成本库，用来在没有真实凭证时预览看板。

    python scripts/seed_demo.py                # 写入 config.json 指定的库
    python scripts/seed_demo.py --db data/demo.db --days 90

演示数据的 source 固定为 demo，看板/接口里可以按 source 过滤掉，
不会和真实采集到的 modelstudio 数据混在一起（账号名也用 demo-* 前缀）。
"""

from __future__ import annotations

import argparse
import os
import random
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bailian_cost.config import Config  # noqa: E402
from bailian_cost.db import connect, count_records, upsert_records  # noqa: E402
from bailian_cost.models import CostRecord  # noqa: E402

SOURCE = "demo"

MAAS_TYPES = [("inference", "模型调用"), ("training", "模型训练"), ("batch", "批量任务")]
MODELS = ["qwen-max", "qwen-plus", "qwen-turbo", "deepseek-v3", "qwen-vl-max"]
REGIONS = ["cn-beijing", "cn-shanghai", "ap-southeast-1"]


def build(days: int, accounts: list[str], seed: int = 7) -> list[CostRecord]:
    rnd = random.Random(seed)
    today = date.today()
    records: list[CostRecord] = []

    for account in accounts:
        for i in range(days):
            d = today - timedelta(days=days - i)
            base = 80 + rnd.random() * 120          # 每天的基础花费
            total = round(base, 2)
            tax = round(total * 0.06, 2)
            pretax = round(total - tax, 2)

            # 周期合计（TOTAL 行）
            records.append(
                CostRecord(
                    source=SOURCE, account=account, date=d.isoformat(),
                    granularity="DAY", dimension="TOTAL", group_key="TOTAL",
                    group_name="合计", amount=total, pretax_amount=pretax,
                    tax_amount=tax, currency="CNY",
                )
            )

            # MAAS_TYPE 拆解
            weights = [rnd.uniform(0.5, 1.0) for _ in MAAS_TYPES]
            s = sum(weights)
            for (key, name), w in zip(MAAS_TYPES, weights):
                amt = round(total * w / s, 2)
                t = round(amt * 0.06, 2)
                records.append(
                    CostRecord(
                        source=SOURCE, account=account, date=d.isoformat(),
                        granularity="DAY", dimension="MAAS_TYPE", group_key=key,
                        group_name=name, amount=amt, pretax_amount=round(amt - t, 2),
                        tax_amount=t, currency="CNY",
                    )
                )

            # BASE_MODEL 拆解
            weights = [rnd.uniform(0.3, 1.5) for _ in MODELS]
            s = sum(weights)
            for m, w in zip(MODELS, weights):
                amt = round(total * w / s, 2)
                t = round(amt * 0.06, 2)
                records.append(
                    CostRecord(
                        source=SOURCE, account=account, date=d.isoformat(),
                        granularity="DAY", dimension="BASE_MODEL", group_key=m,
                        group_name=m, amount=amt, pretax_amount=round(amt - t, 2),
                        tax_amount=t, currency="CNY",
                    )
                )

            # 地域拆解
            weights = [rnd.uniform(0.2, 1.0) for _ in REGIONS]
            s = sum(weights)
            for rg, w in zip(REGIONS, weights):
                amt = round(total * w / s, 2)
                t = round(amt * 0.06, 2)
                records.append(
                    CostRecord(
                        source=SOURCE, account=account, date=d.isoformat(),
                        granularity="DAY", dimension="BUSINESS_REGION", group_key=rg,
                        group_name=rg, amount=amt, pretax_amount=round(amt - t, 2),
                        tax_amount=t, currency="CNY",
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
    recs = build(args.days, args.accounts)

    conn = connect(db_path)
    try:
        n = upsert_records(conn, recs)
        total = count_records(conn)
    finally:
        conn.close()

    print(f"演示数据写入 {db_path}：本次 {n} 条，库中共 {total} 条")
    print(f"source={SOURCE}，账号={', '.join(args.accounts)}，天数={args.days}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
