# -*- coding: utf-8 -*-
"""costhub 四层架构端到端测试。

覆盖：
    L2 标准化 —— 币种 / 时间 / 供应商 / 费用类型 / 交易编号 / 去重键
    L3 费用管理中心 —— 去重、核对、分类、粒度纪律、跨币种汇总、查询过滤
    L4 业务出口 —— personal / enterprise / excel / analytics / api 的幂等投递
    分层导入检查见 test_architecture.py
    HTTP API —— /api/health、/api/meta、/api/summary、/api/records

全部使用临时目录，不写仓库目录、不连真实厂商接口、不需要真实凭证。

运行：
    cd /e/python/costhub && python -m unittest discover -s tests -v
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from costhub.config import DEFAULTS, Config  # noqa: E402
from costhub.core.errors import ConnectorError, IntegrationError  # noqa: E402
from costhub.core.models import (  # noqa: E402
    CATEGORIES,
    LEDGER_FIELDS,
    RECORD_TYPE_DETAIL,
    RECORD_TYPE_TOTAL,
    Expense,
    RawRecord,
    compute_dedup_key,
)
from costhub.hub.classify import classify_all  # noqa: E402
from costhub.hub.reconcile import (  # noqa: E402
    STATUS_MISMATCH,
    STATUS_MISSING,
    STATUS_OK,
)
from costhub.hub.service import ExpenseHub  # noqa: E402
from costhub.normalization.currency import DEFAULT_RATES_TO_CNY  # noqa: E402
from costhub.normalization.pipeline import Normalizer  # noqa: E402
from costhub.normalization.rules import NormalizationRules  # noqa: E402
from costhub.normalization.timeparse import parse_period  # noqa: E402


# --------------------------------------------------------------------------- #
# 公共夹具
# --------------------------------------------------------------------------- #
def make_raw(**kwargs) -> RawRecord:
    """造一条 RawRecord（默认值覆盖大多数用例的需要）。

    ``source=`` 只是 ``connector=`` 的别名：标准化后 ``Expense.source``
    取自 ``RawRecord.connector``。
    """
    base = dict(
        connector="aliyun_bailian",
        vendor="aliyun_bailian",
        account="prod",
        occurred_at="2026-12-01",
        amount=10.0,
        currency="CNY",
        granularity="DAY",
        record_type=RECORD_TYPE_DETAIL,
    )
    base.update(kwargs)
    if "source" in base:
        base["connector"] = base.pop("source")
    return RawRecord(**base)


def make_expense(index: int = 1, amount: float = 10.0, **kwargs) -> Expense:
    """造一条 Expense（用于第四层投递测试）。"""
    base = dict(
        transaction_id=f"txn-{index}",
        source="aliyun_bailian",
        vendor="aliyun_bailian",
        account="prod",
        occurred_at="2026-12-01T00:00:00Z",
        period="2026-12-01",
        granularity="DAY",
        record_type=RECORD_TYPE_DETAIL,
        amount=amount,
        currency="CNY",
        amount_base=amount,
        base_currency="CNY",
        exchange_rate=1.0,
        fee_type="usage",
        category="ai_inference",
        item="qwen-max",
    )
    base.update(kwargs)
    expense = Expense(**base)
    expense.dedup_key = compute_dedup_key(expense)
    return expense


class HubTestCase(unittest.TestCase):
    """带临时数据库的 Hub 基类。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-test-")
        self.db_path = os.path.join(self.tmp, "costhub.db")
        self.archive_dir = os.path.join(self.tmp, "archive")
        self.hub = ExpenseHub(
            db_path=self.db_path,
            config={"archive_dir": self.archive_dir},
        )

    def tearDown(self):
        self.hub.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def import_raw(self, records, source="aliyun_bailian", account="prod"):
        """导入 RawRecord（不归档到仓库目录）。"""
        return self.hub.import_records(
            records, source=source, account=account, archive=False
        )

    def recon_rows(self):
        return self.hub.reconciliations()


# --------------------------------------------------------------------------- #
# L2 标准化
# --------------------------------------------------------------------------- #
class TestNormalization(unittest.TestCase):
    """第二层：RawRecord -> Expense 的统一口径。"""

    def setUp(self):
        self.normalizer = Normalizer(NormalizationRules.from_config(None))

    # ---------------- 币种 ---------------- #
    def test_currency_conversion_to_base(self):
        exp = self.normalizer.normalize(
            make_raw(amount=100.0, currency="USD", transaction_id="usd-1")
        )
        self.assertEqual(exp.currency, "USD")
        self.assertEqual(exp.base_currency, "CNY")
        self.assertAlmostEqual(exp.exchange_rate, DEFAULT_RATES_TO_CNY["USD"], places=6)
        self.assertAlmostEqual(exp.amount_base, 100.0 * DEFAULT_RATES_TO_CNY["USD"], places=6)
        # 原币金额保持不变
        self.assertAlmostEqual(exp.amount, 100.0, places=6)

    def test_cny_is_base_currency_rate_one(self):
        exp = self.normalizer.normalize(
            make_raw(amount=42.0, currency="CNY", transaction_id="cny-1")
        )
        self.assertEqual(exp.exchange_rate, 1.0)
        self.assertAlmostEqual(exp.amount_base, 42.0, places=6)

    def test_fx_rate_can_be_overridden_by_config(self):
        normalizer = Normalizer(
            NormalizationRules.from_config(
                {"normalization": {"fx": {"rates": {"USD": 7.0}}}}
            )
        )
        exp = normalizer.normalize(
            make_raw(amount=10.0, currency="USD", transaction_id="usd-2")
        )
        self.assertAlmostEqual(exp.exchange_rate, 7.0, places=6)
        self.assertAlmostEqual(exp.amount_base, 70.0, places=6)

    def test_missing_currency_falls_back_and_is_flagged(self):
        exp = self.normalizer.normalize(
            make_raw(amount=5.0, currency=None, transaction_id="nocur-1")
        )
        self.assertEqual(exp.currency, "CNY")
        self.assertIn("currency_missing", exp.flags)

    # ---------------- 供应商 / 费用类型 / 分类 ---------------- #
    def test_vendor_normalization(self):
        cases = [
            ("modelstudio", "aliyun_bailian", "aliyun_bailian"),
            ("百炼", "aliyun_bailian", "aliyun_bailian"),
            ("AWS", "aws", "aws"),
            ("深度求索", "deepseek", "deepseek"),
        ]
        for raw_vendor, connector, expected in cases:
            with self.subTest(vendor=raw_vendor):
                exp = self.normalizer.normalize(
                    make_raw(
                        vendor=raw_vendor,
                        connector=connector,
                        transaction_id=f"v-{raw_vendor}",
                    )
                )
                self.assertEqual(exp.vendor, expected)

    def test_fee_type_normalization(self):
        cases = [
            ("按量", "usage"),
            ("usage_fee", "usage"),
            ("订阅", "subscription"),
            ("席位", "seat"),
            ("税", "tax"),
        ]
        for raw_fee, expected in cases:
            with self.subTest(fee=raw_fee):
                exp = self.normalizer.normalize(
                    make_raw(fee_type=raw_fee, transaction_id=f"f-{raw_fee}")
                )
                self.assertEqual(exp.fee_type, expected)

    def test_category_normalization(self):
        exp = self.normalizer.normalize(
            make_raw(category="training", transaction_id="cat-1")
        )
        self.assertEqual(exp.category, "ai_training")

    # ---------------- 交易编号 ---------------- #
    def test_transaction_id_preserved(self):
        exp = self.normalizer.normalize(
            make_raw(transaction_id="bill-2026-001", fee_type="usage")
        )
        self.assertEqual(exp.transaction_id, "bill-2026-001")
        self.assertNotIn("transaction_id_synthesized", exp.flags)

    def test_transaction_id_synthesized_and_stable(self):
        a = self.normalizer.normalize(make_raw(transaction_id=None))
        b = self.normalizer.normalize(make_raw(transaction_id=None))
        self.assertIn("transaction_id_synthesized", a.flags)
        self.assertEqual(a.transaction_id, b.transaction_id)
        self.assertEqual(a.dedup_key, b.dedup_key)

    # ---------------- 时间 / 周期 / 粒度 ---------------- #
    def test_period_derivation_from_timestamp_day(self):
        exp = self.normalizer.normalize(
            make_raw(occurred_at="2026-12-01 08:30:00", transaction_id="t-day")
        )
        self.assertEqual(exp.occurred_at, "2026-12-01T08:30:00Z")
        self.assertEqual(exp.period, "2026-12-01")
        self.assertEqual(exp.granularity, "DAY")

    def test_period_derivation_month_granularity(self):
        exp = self.normalizer.normalize(
            make_raw(
                occurred_at="2026-12-17",
                granularity="MONTH",
                transaction_id="t-month",
            )
        )
        self.assertEqual(exp.period, "2026-12-01")
        self.assertEqual(exp.granularity, "MONTH")

    def test_parse_period_handles_vendor_formats(self):
        cases = [
            ("20261201", "2026-12-01"),
            ("2026/12/01", "2026-12-01"),
            ("2026-12-01T08:30:00Z", "2026-12-01"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                parsed = parse_period(raw, "DAY")
                self.assertIsNotNone(parsed)
                self.assertEqual(parsed[1], expected)

    # ---------------- 去重键 ---------------- #
    def test_dedup_key_same_source_and_transaction_id(self):
        a = compute_dedup_key(make_expense(1))
        b = compute_dedup_key(make_expense(1, amount=999.0))
        self.assertEqual(a, b)

    def test_dedup_key_different_transaction_id(self):
        a = compute_dedup_key(make_expense(1))
        b = compute_dedup_key(make_expense(2))
        self.assertNotEqual(a, b)

    def test_dedup_key_different_source_same_transaction_id(self):
        a = compute_dedup_key(make_expense(1, source="aliyun_bailian"))
        b = compute_dedup_key(make_expense(1, source="openai"))
        self.assertNotEqual(a, b)

    def test_record_type_constants(self):
        self.assertEqual(RECORD_TYPE_DETAIL, "detail")
        self.assertEqual(RECORD_TYPE_TOTAL, "total")


# --------------------------------------------------------------------------- #
# L3 去重
# --------------------------------------------------------------------------- #
class TestDedup(HubTestCase):
    """第三层：重复采集不产生重复计费。"""

    def test_same_transaction_id_across_batches_collapses_to_one_row(self):
        """同一交易编号重复采集：库里始终只有一行（跨批去重）。"""
        first = self.import_raw([make_raw(transaction_id="same-txn", amount=10.0)])
        self.assertEqual(first.inserted, 1)

        second = self.import_raw([make_raw(transaction_id="same-txn", amount=12.0)])
        self.assertEqual(second.inserted, 0)
        self.assertEqual(second.updated, 1)
        self.assertEqual(self.hub.stats()["expense_rows"], 1)
        # 保留最后一条的金额
        self.assertAlmostEqual(self.hub.summary()["total_amount_base"], 12.0, places=6)

    def test_in_batch_duplicate_keeps_last_copy(self):
        """一批数据里出现重复 ``dedup_key``：保留最后一条，其余记为重复。

        老实现命中重复时把 key 从 ``order`` 里删掉却没加回去，
        结果这一批里该 ``dedup_key`` 的**所有**副本都进了 ``dropped``，
        一条都不入库。现在修正为「丢弃先出现的那条，保留后来者」。
        """
        result = self.import_raw(
            [
                make_raw(transaction_id="same-txn", amount=10.0),
                make_raw(transaction_id="same-txn", amount=12.0),
            ]
        )
        self.assertEqual(result.duplicates, 1)
        self.assertEqual(result.inserted, 1)
        self.assertEqual(self.hub.stats()["expense_rows"], 1)
        # 保留的是后来者（厂商后来补的金额更准）
        self.assertAlmostEqual(self.hub.summary()["total_amount_base"], 12.0, places=6)

    def test_recollect_same_batch_is_idempotent(self):
        batch = [
            make_raw(transaction_id="a", amount=10.0),
            make_raw(transaction_id="b", amount=20.0),
        ]
        first = self.import_raw(batch)
        self.assertEqual(first.inserted, 2)
        self.assertEqual(self.hub.stats()["expense_rows"], 2)

        second = self.import_raw(batch)
        self.assertEqual(second.inserted, 0)
        self.assertEqual(second.updated, 2)
        # 行数不变
        self.assertEqual(self.hub.stats()["expense_rows"], 2)
        self.assertAlmostEqual(self.hub.summary()["total_amount_base"], 30.0, places=6)

    def test_recollect_updates_changed_amount(self):
        self.import_raw([make_raw(transaction_id="a", amount=10.0)])
        self.import_raw([make_raw(transaction_id="a", amount=11.0)])
        self.assertEqual(self.hub.stats()["expense_rows"], 1)
        self.assertAlmostEqual(self.hub.summary()["total_amount_base"], 11.0, places=6)

    def test_dedup_key_is_unique_in_db(self):
        self.import_raw(
            [
                make_raw(transaction_id="a", amount=10.0),
                make_raw(transaction_id="b", amount=20.0),
            ]
        )
        rows = self.hub.conn.execute(
            "SELECT dedup_key, COUNT(*) c FROM expenses GROUP BY dedup_key"
        ).fetchall()
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(row["c"], 1)

    def test_summary_never_sums_details_and_together(self):
        """明细 + 合计行同时存在时，汇总只算明细。"""
        self.import_raw(
            [
                make_raw(transaction_id="d1", amount=6.0),
                make_raw(transaction_id="d2", amount=4.0),
                make_raw(transaction_id="t1", amount=10.0, record_type=RECORD_TYPE_TOTAL),
            ]
        )
        summary = self.hub.summary()
        self.assertAlmostEqual(summary["total_amount_base"], 10.0, places=6)
        self.assertEqual(summary["count"], 2)
        # 显式取合计行时才是 10
        total_summary = self.hub.summary(record_type=RECORD_TYPE_TOTAL)
        self.assertAlmostEqual(total_summary["total_amount_base"], 10.0, places=6)
        self.assertEqual(total_summary["count"], 1)


# --------------------------------------------------------------------------- #
# L3 核对（对账）
# --------------------------------------------------------------------------- #
class TestReconciliation(HubTestCase):
    """第三层：明细加总 vs 厂商权威合计行。"""

    def test_matching_details_and_total_is_ok(self):
        result = self.import_raw(
            [
                make_raw(transaction_id="d1", amount=6.0),
                make_raw(transaction_id="d2", amount=4.0),
                make_raw(transaction_id="t1", amount=10.0, record_type=RECORD_TYPE_TOTAL),
            ]
        )
        self.assertEqual(result.reconciliations, 1)
        self.assertEqual(result.reconcile_ok, 1)
        self.assertEqual(result.reconcile_mismatch, 0)

        rows = self.recon_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], STATUS_OK)
        self.assertEqual(rows[0]["granularity"], "DAY")
        self.assertAlmostEqual(rows[0]["total_amount_base"], 10.0, places=6)
        self.assertAlmostEqual(rows[0]["detail_amount_base"], 10.0, places=6)

    def test_details_not_matching_total_is_mismatch(self):
        result = self.import_raw(
            [
                make_raw(transaction_id="d1", amount=6.0),
                make_raw(transaction_id="d2", amount=4.0),
                make_raw(transaction_id="t1", amount=12.0, record_type=RECORD_TYPE_TOTAL),
            ]
        )
        self.assertEqual(result.reconcile_mismatch, 1)
        rows = self.recon_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], STATUS_MISMATCH)
        self.assertAlmostEqual(rows[0]["diff"], 2.0, places=6)

    def test_details_without_total_is_missing_total(self):
        result = self.import_raw(
            [
                make_raw(transaction_id="d1", amount=6.0),
                make_raw(transaction_id="d2", amount=4.0),
            ]
        )
        self.assertEqual(result.reconcile_missing, 1)
        rows = self.recon_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], STATUS_MISSING)

    def test_reconciliation_is_persisted_to_table(self):
        self.import_raw(
            [
                make_raw(transaction_id="d1", amount=6.0),
                make_raw(transaction_id="d2", amount=4.0),
                make_raw(transaction_id="t1", amount=10.0, record_type=RECORD_TYPE_TOTAL),
            ]
        )
        rows = self.hub.conn.execute(
            "SELECT source, account, period, granularity, status FROM reconciliations"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "aliyun_bailian")
        self.assertEqual(rows[0]["account"], "prod")
        self.assertEqual(rows[0]["period"], "2026-12-01")
        self.assertEqual(rows[0]["granularity"], "DAY")
        self.assertEqual(rows[0]["status"], STATUS_OK)

    def test_reconciliation_is_scoped_by_granularity(self):
        """核对只在同一粒度内比较，DAY 的合计不会去核 MONTH 的明细。"""
        self.import_raw(
            [
                make_raw(transaction_id="d1", amount=6.0, granularity="DAY"),
                make_raw(transaction_id="d2", amount=4.0, granularity="DAY"),
                make_raw(
                    transaction_id="t1", amount=10.0, granularity="DAY",
                    record_type=RECORD_TYPE_TOTAL,
                ),
                make_raw(transaction_id="m1", amount=50.0, granularity="MONTH"),
                make_raw(
                    transaction_id="m2", amount=50.0, granularity="MONTH",
                    record_type=RECORD_TYPE_TOTAL,
                ),
            ]
        )
        rows = self.recon_rows()
        self.assertEqual(len(rows), 2)
        by_gran = {r["granularity"]: r for r in rows}
        self.assertEqual(by_gran["DAY"]["status"], STATUS_OK)
        self.assertEqual(by_gran["MONTH"]["status"], STATUS_OK)
        self.assertAlmostEqual(by_gran["DAY"]["detail_amount_base"], 10.0, places=6)
        self.assertAlmostEqual(by_gran["MONTH"]["detail_amount_base"], 50.0, places=6)

    def test_missing_total_anomaly_is_recorded(self):
        self.import_raw([make_raw(transaction_id="d1", amount=6.0)])
        kinds = {a["kind"] for a in self.hub.anomalies()}
        self.assertIn("missing_total", kinds)


# --------------------------------------------------------------------------- #
# L3 粒度纪律
# --------------------------------------------------------------------------- #
class TestGranularityDiscipline(HubTestCase):
    """DAY 与 MONTH 是两套独立数据。"""

    def test_day_dataset_summary_equals_day_detail_sum(self):
        self.import_raw(
            [
                make_raw(transaction_id="d1", amount=6.0, granularity="DAY"),
                make_raw(transaction_id="d2", amount=4.0, granularity="DAY"),
                make_raw(
                    transaction_id="t1", amount=10.0, granularity="DAY",
                    record_type=RECORD_TYPE_TOTAL,
                ),
            ]
        )
        summary = self.hub.summary(granularity="DAY")
        self.assertEqual(summary["granularity"], "DAY")
        self.assertAlmostEqual(summary["total_amount_base"], 10.0, places=6)
        self.assertEqual(summary["count"], 2)

    def test_month_dataset_summary_equals_month_detail_sum(self):
        self.import_raw(
            [
                make_raw(transaction_id="m1", amount=60.0, granularity="MONTH"),
                make_raw(transaction_id="m2", amount=40.0, granularity="MONTH"),
                make_raw(
                    transaction_id="mt1", amount=100.0, granularity="MONTH",
                    record_type=RECORD_TYPE_TOTAL,
                ),
            ]
        )
        summary = self.hub.summary(granularity="MONTH")
        self.assertEqual(summary["granularity"], "MONTH")
        self.assertAlmostEqual(summary["total_amount_base"], 100.0, places=6)
        self.assertEqual(summary["count"], 2)

    def test_day_and_month_are_not_added_together_by_reconciliation(self):
        """两套数据同时入库时，核对结果按粒度各算各的。"""
        self.import_raw(
            [
                make_raw(transaction_id="d1", amount=6.0, granularity="DAY"),
                make_raw(transaction_id="d2", amount=4.0, granularity="DAY"),
                make_raw(
                    transaction_id="t1", amount=10.0, granularity="DAY",
                    record_type=RECORD_TYPE_TOTAL,
                ),
                make_raw(transaction_id="m1", amount=50.0, granularity="MONTH"),
                make_raw(
                    transaction_id="m2", amount=50.0, granularity="MONTH",
                    record_type=RECORD_TYPE_TOTAL,
                ),
            ]
        )
        rows = self.recon_rows()
        self.assertEqual(len(rows), 2)
        statuses = {(r["granularity"], r["status"]) for r in rows}
        self.assertEqual(statuses, {("DAY", STATUS_OK), ("MONTH", STATUS_OK)})
        # 两个粒度各自的总计互不影响
        self.assertAlmostEqual(
            sum(r["total_amount_base"] for r in rows if r["granularity"] == "DAY"), 10.0
        )
        self.assertAlmostEqual(
            sum(r["total_amount_base"] for r in rows if r["granularity"] == "MONTH"), 50.0
        )

    def test_summary_never_adds_day_and_month_together(self):
        """库里同时有 DAY 与 MONTH 行时，汇总只取一套，绝不相加。

        老实现只在「周期表达式」上按粒度决策，并没有把 ``granularity``
        放进 WHERE，于是 DAY 5 + MONTH 50 = 55。现在粒度过滤会真正落到
        SQL 的 WHERE 上。
        """
        self.import_raw(
            [
                make_raw(transaction_id="d1", amount=5.0, granularity="DAY"),
                make_raw(transaction_id="m1", amount=50.0, granularity="MONTH"),
            ]
        )
        summary = self.hub.summary(granularity="DAY")
        self.assertEqual(summary["granularity"], "DAY")
        self.assertAlmostEqual(summary["total_amount_base"], 5.0, places=6)
        self.assertEqual(summary["count"], 1)

        summary_m = self.hub.summary(granularity="MONTH")
        self.assertEqual(summary_m["granularity"], "MONTH")
        self.assertAlmostEqual(summary_m["total_amount_base"], 50.0, places=6)
        self.assertEqual(summary_m["count"], 1)

    def test_by_period_trend_and_top_items_are_granularity_isolated(self):
        """三张聚合表也不能把 DAY 和 MONTH 加在一起。"""
        self.import_raw(
            [
                make_raw(transaction_id="d1", amount=5.0, granularity="DAY", item="x"),
                make_raw(transaction_id="m1", amount=50.0, granularity="MONTH", item="x"),
            ]
        )
        by_day = self.hub.by_period(granularity="DAY")
        self.assertEqual(len(by_day), 1)
        self.assertAlmostEqual(by_day[0]["amount_base"], 5.0, places=6)

        by_month = self.hub.by_period(granularity="MONTH")
        self.assertEqual(len(by_month), 1)
        self.assertAlmostEqual(by_month[0]["amount_base"], 50.0, places=6)

        trend_day = self.hub.trend(granularity="DAY")
        self.assertEqual(len(trend_day), 1)
        self.assertAlmostEqual(trend_day[0]["amount_base"], 5.0, places=6)

        top_day = self.hub.top_items(granularity="DAY")
        self.assertAlmostEqual(top_day[0]["amount_base"], 5.0, places=6)

    def test_records_granularity_is_a_hard_filter(self):
        """明细列表的粒度是「硬过滤」：留空两套都给，指定就只给那一套。"""
        self.import_raw(
            [
                make_raw(transaction_id="d1", amount=5.0, granularity="DAY"),
                make_raw(transaction_id="m1", amount=50.0, granularity="MONTH"),
            ]
        )
        self.assertEqual(len(self.hub.records()), 2)
        self.assertEqual(len(self.hub.records(granularity="DAY")), 1)
        self.assertEqual(len(self.hub.records(granularity="MONTH")), 1)
        self.assertEqual(self.hub.records(granularity="DAY")[0].granularity, "DAY")

    def test_count_records_matches_records(self):
        """分页 total 必须和 items 同一口径。"""
        self.import_raw(
            [
                make_raw(transaction_id="d1", amount=5.0, granularity="DAY"),
                make_raw(transaction_id="m1", amount=50.0, granularity="MONTH"),
                make_raw(
                    transaction_id="t1", amount=60.0, granularity="DAY",
                    record_type=RECORD_TYPE_TOTAL,
                ),
            ]
        )
        for kwargs in (
            {},
            {"granularity": "DAY"},
            {"granularity": "MONTH"},
            {"record_type": RECORD_TYPE_DETAIL},
            {"record_type": RECORD_TYPE_TOTAL},
        ):
            self.assertEqual(
                self.hub.count_records(**kwargs),
                len(self.hub.records(**kwargs)),
                msg=f"count_records 与 records 不一致: {kwargs}",
            )

    def test_summary_exposes_effective_row_granularity(self):
        """``granularity_rows`` 是实际参与统计的行粒度，看板据此过滤明细。

        标签 ``granularity`` 可能是 ``DAY->MONTH``（要月、库里只有日），
        但行本身仍然是 DAY——看板的明细表必须按 DAY 过滤才和 KPI 对得上。
        """
        self.import_raw(
            [
                make_raw(transaction_id="d1", amount=5.0, granularity="DAY"),
                make_raw(transaction_id="d2", amount=6.0, granularity="DAY"),
            ]
        )
        summary = self.hub.summary(granularity="MONTH")
        self.assertEqual(summary["granularity"], "DAY->MONTH")
        self.assertEqual(summary["granularity_rows"], "DAY")
        # 按这个粒度硬过滤明细，行数与汇总条数一致
        self.assertEqual(
            len(self.hub.records(granularity=summary["granularity_rows"])),
            summary["count"],
        )

    def test_summary_granularity_rows_follows_available_data(self):
        """两套数据都在时，行粒度就是选中的那套。"""
        self.import_raw(
            [
                make_raw(transaction_id="d1", amount=5.0, granularity="DAY"),
                make_raw(transaction_id="m1", amount=50.0, granularity="MONTH"),
            ]
        )
        self.assertEqual(self.hub.summary(granularity="MONTH")["granularity_rows"], "MONTH")
        self.assertEqual(self.hub.summary(granularity="DAY")["granularity_rows"], "DAY")


# --------------------------------------------------------------------------- #
# L3 跨币种汇总
# --------------------------------------------------------------------------- #
class TestCrossCurrencyAggregation(HubTestCase):
    """汇总一律走 amount_base（基准币），绝不跨币种直接相加。"""

    def test_summary_uses_amount_base_not_raw_amount(self):
        self.import_raw(
            [
                make_raw(transaction_id="cny-1", amount=100.0, currency="CNY"),
                make_raw(transaction_id="usd-1", amount=10.0, currency="USD"),
            ]
        )
        summary = self.hub.summary()
        expected = 100.0 + 10.0 * DEFAULT_RATES_TO_CNY["USD"]
        self.assertAlmostEqual(summary["total_amount_base"], expected, places=6)
        # 原币直接相加只有 110，绝不等于基准币金额
        self.assertNotAlmostEqual(summary["total_amount_base"], 110.0, places=6)
        self.assertEqual(summary["base_currency"], "CNY")

    def test_tax_and_pretax_are_converted_too(self):
        self.import_raw(
            [
                make_raw(
                    transaction_id="usd-1", amount=100.0, currency="USD",
                    tax_amount=10.0, pretax_amount=90.0,
                )
            ]
        )
        summary = self.hub.summary()
        rate = DEFAULT_RATES_TO_CNY["USD"]
        self.assertAlmostEqual(summary["total_tax_base"], 10.0 * rate, places=6)
        self.assertAlmostEqual(summary["total_pretax_base"], 90.0 * rate, places=6)
        self.assertAlmostEqual(summary["total_amount_base"], 100.0 * rate, places=6)


# --------------------------------------------------------------------------- #
# L3 分类
# --------------------------------------------------------------------------- #
class TestClassification(unittest.TestCase):
    """第三层：费用分类。"""

    def test_classify_all_assigns_valid_category(self):
        expenses = [
            make_expense(1, item="qwen-max 调用"),
            make_expense(2, item="模型训练", category="other"),
            make_expense(3, item="对象存储 OSS", category="other"),
        ]
        valid = {c["code"] for c in CATEGORIES}
        out = classify_all(expenses, mark=True)
        self.assertEqual(len(out), 3)
        for exp in out:
            self.assertIn(exp.category, valid)

    def test_classify_by_vendor(self):
        exp = make_expense(1, vendor="aliyun_bailian", category="other", item="")
        classify_all([exp], mark=False)
        self.assertEqual(exp.category, "ai_inference")

    def test_classify_vendor_override_by_config(self):
        exp = make_expense(1, vendor="aliyun_bailian", category="other", item="")
        classify_all(
            [exp], mark=False, vendor_categories={"aliyun_bailian": "payment"}
        )
        self.assertEqual(exp.category, "payment")

    def test_classify_by_keyword(self):
        exp = make_expense(1, vendor="unknown_vendor", category="other", item="模型训练")
        classify_all([exp], mark=False)
        self.assertEqual(exp.category, "ai_training")

    def test_classify_keeps_vendor_supplied_category(self):
        exp = make_expense(1, category="cloud_infra", item="任意")
        classify_all([exp], mark=False)
        self.assertEqual(exp.category, "cloud_infra")


# --------------------------------------------------------------------------- #
# L3 查询层
# --------------------------------------------------------------------------- #
class TestHubQueryLayer(HubTestCase):
    """summary / by_period / trend / records / export_rows 的过滤能力。"""

    def setUp(self):
        super().setUp()
        self.import_raw(
            [
                # aliyun / prod / ai_inference / 10 CNY / 2026-12-01
                make_raw(
                    transaction_id="e1", source="aliyun_bailian", vendor="aliyun_bailian",
                    account="prod", occurred_at="2026-12-01", amount=10.0, currency="CNY",
                    item="qwen-max",
                ),
                # aliyun / sub / ai_training / 4 CNY / 2026-12-01
                make_raw(
                    transaction_id="e2", source="aliyun_bailian", vendor="aliyun_bailian",
                    account="sub", occurred_at="2026-12-01", amount=4.0, currency="CNY",
                    item="模型训练",
                ),
                # openai / prod / ai_inference / 5 USD / 2026-12-02
                make_raw(
                    transaction_id="e3", source="openai", vendor="openai",
                    account="prod", occurred_at="2026-12-02", amount=5.0, currency="USD",
                    item="gpt-4o",
                ),
                # 周期合计行（默认不参与汇总）
                make_raw(
                    transaction_id="e4", source="aliyun_bailian", vendor="aliyun_bailian",
                    account="prod", occurred_at="2026-12-01", amount=14.0, currency="CNY",
                    record_type=RECORD_TYPE_TOTAL,
                ),
            ]
        )
        self.expected_total = 10.0 + 4.0 + 5.0 * DEFAULT_RATES_TO_CNY["USD"]

    # ---------------- summary ---------------- #
    def test_summary_default_excludes_total_rows(self):
        summary = self.hub.summary()
        self.assertAlmostEqual(summary["total_amount_base"], self.expected_total, places=6)
        self.assertEqual(summary["count"], 3)

    def test_summary_filter_by_source(self):
        summary = self.hub.summary(source="openai")
        self.assertAlmostEqual(
            summary["total_amount_base"], 5.0 * DEFAULT_RATES_TO_CNY["USD"], places=6
        )
        self.assertEqual(summary["count"], 1)

    def test_summary_filter_by_account(self):
        summary = self.hub.summary(account="prod")
        self.assertAlmostEqual(
            summary["total_amount_base"],
            10.0 + 5.0 * DEFAULT_RATES_TO_CNY["USD"],
            places=6,
        )
        self.assertEqual(summary["count"], 2)

    def test_summary_filter_by_vendor(self):
        summary = self.hub.summary(vendor="aliyun_bailian")
        self.assertAlmostEqual(summary["total_amount_base"], 14.0, places=6)
        self.assertEqual(summary["count"], 2)

    def test_summary_filter_by_category(self):
        summary = self.hub.summary(category="ai_inference")
        self.assertAlmostEqual(
            summary["total_amount_base"],
            10.0 + 5.0 * DEFAULT_RATES_TO_CNY["USD"],
            places=6,
        )

    def test_summary_filter_by_date_range(self):
        summary = self.hub.summary(start="2026-12-02", end="2026-12-02")
        self.assertAlmostEqual(
            summary["total_amount_base"], 5.0 * DEFAULT_RATES_TO_CNY["USD"], places=6
        )
        self.assertEqual(summary["period_min"], "2026-12-02")
        self.assertEqual(summary["period_max"], "2026-12-02")

    def test_summary_filter_by_record_type(self):
        summary = self.hub.summary(record_type=RECORD_TYPE_TOTAL)
        self.assertAlmostEqual(summary["total_amount_base"], 14.0, places=6)
        self.assertEqual(summary["count"], 1)

    # ---------------- by_period ---------------- #
    def test_by_period_groups_by_period(self):
        rows = self.hub.by_period(granularity="DAY")
        by_period = {r["period"]: r["amount_base"] for r in rows}
        self.assertAlmostEqual(by_period["2026-12-01"], 14.0, places=6)
        self.assertAlmostEqual(
            by_period["2026-12-02"], 5.0 * DEFAULT_RATES_TO_CNY["USD"], places=6
        )

    def test_by_period_respects_filters(self):
        rows = self.hub.by_period(source="openai")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["period"], "2026-12-02")

    def test_by_period_respects_account_and_category(self):
        rows = self.hub.by_period(account="sub")
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["amount_base"], 4.0, places=6)

        rows = self.hub.by_period(category="ai_inference")
        self.assertEqual(len(rows), 2)
        self.assertAlmostEqual(
            sum(r["amount_base"] for r in rows),
            10.0 + 5.0 * DEFAULT_RATES_TO_CNY["USD"],
            places=6,
        )

    def test_by_period_respects_date_range(self):
        rows = self.hub.by_period(start="2026-12-02", end="2026-12-02")
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(
            rows[0]["amount_base"], 5.0 * DEFAULT_RATES_TO_CNY["USD"], places=6
        )

    # ---------------- trend ---------------- #
    def test_trend_is_monthly(self):
        rows = self.hub.trend()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["month"], "2026-12")
        self.assertAlmostEqual(rows[0]["amount_base"], self.expected_total, places=6)
        self.assertEqual(rows[0]["count"], 3)

    def test_trend_respects_filters(self):
        rows = self.hub.trend(source="openai")
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(
            rows[0]["amount_base"], 5.0 * DEFAULT_RATES_TO_CNY["USD"], places=6
        )

    def test_trend_respects_category_and_account(self):
        rows = self.hub.trend(category="ai_inference")
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(
            rows[0]["amount_base"],
            10.0 + 5.0 * DEFAULT_RATES_TO_CNY["USD"],
            places=6,
        )
        rows = self.hub.trend(account="sub")
        self.assertAlmostEqual(rows[0]["amount_base"], 4.0, places=6)

    # ---------------- records ---------------- #
    def test_records_respect_filters(self):
        # F10：默认只返回 detail 行（与汇总同口径）；total 行需显式指定
        self.assertEqual(len(self.hub.records()), 3)
        self.assertEqual(len(self.hub.records(source="openai")), 1)
        self.assertEqual(len(self.hub.records(account="prod")), 2)
        self.assertEqual(len(self.hub.records(vendor="aliyun_bailian")), 2)
        self.assertEqual(len(self.hub.records(category="ai_inference")), 2)
        self.assertEqual(
            len(self.hub.records(category="ai_inference", record_type=RECORD_TYPE_DETAIL)),
            2,
        )
        self.assertEqual(
            len(self.hub.records(start="2026-12-02", end="2026-12-02")), 1
        )
        self.assertEqual(
            len(self.hub.records(record_type=RECORD_TYPE_TOTAL)), 1
        )
        # 显式传空串表示不过滤 record_type（detail / total 都返回）
        self.assertEqual(len(self.hub.records(record_type="")), 4)
        self.assertEqual(len(self.hub.records(account="prod", record_type="")), 3)
        self.assertEqual(
            len(self.hub.records(category="ai_inference", record_type="")), 3
        )
        # count_records 与 records 共享同一组过滤条件
        self.assertEqual(self.hub.count_records(), 3)
        self.assertEqual(self.hub.count_records(record_type=""), 4)
        self.assertEqual(len(self.hub.export_rows(record_type="")), 4)

    def test_records_returns_expense_objects(self):
        items = self.hub.records(source="openai")
        self.assertEqual(len(items), 1)
        self.assertIsInstance(items[0], Expense)
        self.assertEqual(items[0].source, "openai")
        self.assertEqual(items[0].currency, "USD")

    # ---------------- export_rows ---------------- #
    def test_export_rows_respect_filters_and_use_ledger_fields(self):
        rows = self.hub.export_rows(source="openai")
        self.assertEqual(len(rows), 1)
        for field in LEDGER_FIELDS:
            self.assertIn(field, rows[0])
        self.assertEqual(rows[0]["source"], "openai")
        self.assertEqual(rows[0]["currency"], "USD")

        self.assertEqual(len(self.hub.export_rows(account="sub")), 1)
        self.assertEqual(len(self.hub.export_rows(record_type=RECORD_TYPE_TOTAL)), 1)

    # ---------------- 其它 ---------------- #
    def test_top_items(self):
        rows = self.hub.top_items(limit=10)
        self.assertTrue(rows)
        self.assertIn("item", rows[0])
        self.assertIn("amount_base", rows[0])

    def test_stats_counts_detail_and_total_separately(self):
        stats = self.hub.stats()
        self.assertEqual(stats["expense_rows"], 4)
        self.assertEqual(stats["detail_rows"], 3)
        self.assertEqual(stats["total_rows"], 1)

    def test_archives_go_to_configured_dir(self):
        result = self.hub.import_records(
            [make_raw(transaction_id="arch-1", amount=1.0)],
            source="aliyun_bailian",
            account="prod",
            archive=True,
        )
        self.assertEqual(result.archives, 1)
        self.assertEqual(len(result.errors), 0)
        archives = self.hub.archives()
        self.assertEqual(len(archives), 2)
        by_kind = {row["kind"]: row for row in archives}
        self.assertEqual(set(by_kind), {"raw", "normalized"})
        for kind in ("raw", "normalized"):
            row = by_kind[kind]
            expected = os.path.abspath(
                os.path.join(
                    self.archive_dir,
                    "aliyun_bailian",
                    "prod",
                    f"2026-12-01.DAY.{kind}.json",
                )
            )
            self.assertEqual(row["file_path"], expected)
            self.assertTrue(os.path.exists(row["file_path"]))
            with open(row["file_path"], encoding="utf-8") as fh:
                payload = json.load(fh)
            for key in (
                "source",
                "account",
                "period",
                "granularity",
                "kind",
                "generated_at",
                "record_count",
                "records",
            ):
                self.assertIn(key, payload)
            self.assertEqual(payload["source"], "aliyun_bailian")
            self.assertEqual(payload["account"], "prod")
            self.assertEqual(payload["period"], "2026-12-01")
            self.assertEqual(payload["granularity"], "DAY")
            self.assertEqual(payload["kind"], kind)
            self.assertEqual(payload["record_count"], 1)
            self.assertEqual(len(payload["records"]), 1)


# --------------------------------------------------------------------------- #
# L4 业务出口
# --------------------------------------------------------------------------- #
class IntegrationTestCase(unittest.TestCase):
    """业务出口测试基类：临时目录 + 一组小费用。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-int-")
        self.expenses = [make_expense(1, 10.0), make_expense(2, 5.0)]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def path(self, name: str) -> str:
        return os.path.join(self.tmp, name)

    def assert_non_empty_file(self, path: str) -> None:
        self.assertTrue(os.path.exists(path), f"文件不存在: {path}")
        self.assertGreater(os.path.getsize(path), 0, f"文件为空: {path}")


class TestPersonalIntegration(IntegrationTestCase):
    """个人记账：CSV 账本 + 流水账 + sidecar 状态。"""

    def test_personal_deliver_is_idempotent(self):
        from costhub.integrations import create_integration

        integration = create_integration(
            "personal",
            {"path": self.path("personal.csv"), "journal_path": self.path("personal.txt")},
        )
        first = integration.deliver(self.expenses)
        self.assertTrue(first["ok"])
        self.assertEqual(first["count"], 2)
        self.assertEqual(first["skipped"], 0)
        self.assert_non_empty_file(first["path"])
        self.assert_non_empty_file(first["journal_path"])

        second = integration.deliver(self.expenses)
        self.assertEqual(second["count"], 0)
        self.assertEqual(second["skipped"], 2)
        # 文件是整体重写的，行数不会翻倍
        with open(first["path"], encoding="utf-8-sig") as fh:
            lines = [line for line in fh.read().splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)   # 表头 + 2 行

    def test_personal_state_sidecar_is_written(self):
        from costhub.integrations import create_integration

        csv_path = self.path("personal.csv")
        integration = create_integration(
            "personal",
            {"path": csv_path, "journal_path": self.path("personal.txt")},
        )
        integration.deliver(self.expenses)
        state_path = csv_path + ".state.json"
        self.assert_non_empty_file(state_path)
        with open(state_path, encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(len(state["delivered"]), 2)


class TestEnterpriseIntegration(IntegrationTestCase):
    """企业财务：总账 CSV + 凭证 JSON 台账。"""

    def test_enterprise_deliver_is_idempotent(self):
        from costhub.integrations import create_integration

        integration = create_integration(
            "enterprise",
            {"path": self.path("gl.csv"), "journal_path": self.path("journal.json")},
        )
        first = integration.deliver(self.expenses)
        self.assertTrue(first["ok"])
        self.assertEqual(first["count"], 2)
        self.assertEqual(first["skipped"], 0)
        self.assert_non_empty_file(first["path"])
        self.assert_non_empty_file(first["journal_path"])

        second = integration.deliver(self.expenses)
        self.assertEqual(second["count"], 0)
        self.assertEqual(second["skipped"], 2)

        with open(first["journal_path"], encoding="utf-8") as fh:
            entries = json.load(fh)
        self.assertEqual(len(entries), 2)

    def test_enterprise_csv_has_one_row_per_expense(self):
        from costhub.integrations import create_integration

        csv_path = self.path("gl.csv")
        integration = create_integration(
            "enterprise",
            {"path": csv_path, "journal_path": self.path("journal.json")},
        )
        integration.deliver(self.expenses)
        integration.deliver(self.expenses)
        with open(csv_path, encoding="utf-8-sig") as fh:
            lines = [line for line in fh.read().splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)   # 表头 + 2 行


class TestExcelIntegration(IntegrationTestCase):
    """Excel 导出：有 openpyxl 出 xlsx，没有就降级出 csv。"""

    def test_excel_deliver_is_idempotent(self):
        from costhub.integrations import create_integration
        from costhub.integrations.excel import has_openpyxl

        target = self.path("expenses.xlsx")
        integration = create_integration("excel", {"path": target})
        first = integration.deliver(self.expenses)
        self.assertTrue(first["ok"])
        self.assertEqual(first["count"], 2)
        self.assertEqual(first["skipped"], 0)
        self.assert_non_empty_file(first["path"])

        if has_openpyxl():
            self.assertEqual(first["format"], "xlsx")
            self.assertTrue(first["path"].endswith(".xlsx"))
        else:
            # 没有 openpyxl 时降级为同 stem 的 csv
            self.assertEqual(first["format"], "csv")
            self.assertTrue(first["path"].endswith(".csv"))
            self.assert_non_empty_file(first["path"])

        second = integration.deliver(self.expenses)
        self.assertEqual(second["count"], 0)
        self.assertEqual(second["skipped"], 2)

    def test_excel_csv_fallback_content(self):
        """强制关掉 openpyxl，验证 csv 降级产物包含表头与明细行。"""
        from unittest import mock

        from costhub.integrations import create_integration

        target = self.path("expenses.xlsx")
        integration = create_integration("excel", {"path": target})
        with mock.patch(
            "costhub.integrations.excel.has_openpyxl", return_value=False
        ):
            result = integration.deliver(self.expenses)

        self.assertEqual(result["format"], "csv")
        self.assertTrue(result["path"].endswith(".csv"))
        self.assert_non_empty_file(result["path"])
        with open(result["path"], encoding="utf-8-sig") as fh:
            lines = [line for line in fh.read().splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)   # 表头 + 2 行
        self.assertIn("amount_base", lines[0])

        # 降级路径同样幂等
        with mock.patch(
            "costhub.integrations.excel.has_openpyxl", return_value=False
        ):
            again = integration.deliver(self.expenses)
        self.assertEqual(again["count"], 0)
        self.assertEqual(again["skipped"], 2)


class TestAnalyticsIntegration(IntegrationTestCase):
    """数据分析：JSON 报告 + Markdown 报告。

    注意：analytics 是五个出口里**唯一没有 sidecar 状态文件**的，
    它每次都整体重写报告，因此 ``count`` 不会变成 0、也没有 ``skipped``。
    幂等性体现在「产物内容不变」上。
    """

    def test_analytics_deliver_writes_report(self):
        from costhub.integrations import create_integration

        integration = create_integration(
            "analytics",
            {"path": self.path("report.json"), "markdown_path": self.path("report.md")},
        )
        result = integration.deliver(self.expenses)
        self.assertTrue(result["ok"])
        self.assert_non_empty_file(result["path"])
        self.assert_non_empty_file(result["markdown_path"])

        with open(result["path"], encoding="utf-8") as fh:
            report = json.load(fh)
        self.assertTrue(report["summary"]["detail_only"])
        self.assertEqual(report["summary"]["count"], 2)
        self.assertAlmostEqual(report["summary"]["total_amount_base"], 15.0, places=6)

    def test_analytics_redelivery_produces_identical_file(self):
        from costhub.integrations import create_integration

        integration = create_integration(
            "analytics",
            {"path": self.path("report.json"), "markdown_path": self.path("report.md")},
        )
        integration.deliver(self.expenses)
        with open(self.path("report.json"), encoding="utf-8") as fh:
            first = fh.read()

        second = integration.deliver(self.expenses)
        with open(self.path("report.json"), encoding="utf-8") as fh:
            again = fh.read()
        self.assertEqual(first, again)
        # 没有 sidecar，因此 count 不为 0，也没有 skipped
        self.assertEqual(second["count"], 2)
        self.assertNotIn("skipped", second)

    def test_analytics_excludes_total_rows_from_totals(self):
        from costhub.integrations import create_integration

        expenses = self.expenses + [
            make_expense(3, 15.0, record_type=RECORD_TYPE_TOTAL)
        ]
        integration = create_integration(
            "analytics",
            {"path": self.path("report.json"), "markdown_path": self.path("report.md")},
        )
        integration.deliver(expenses)
        with open(self.path("report.json"), encoding="utf-8") as fh:
            report = json.load(fh)
        self.assertEqual(report["summary"]["total_records"], 3)
        self.assertEqual(report["summary"]["count"], 2)
        self.assertEqual(report["summary"]["excluded_total_records"], 1)
        self.assertAlmostEqual(report["summary"]["total_amount_base"], 15.0, places=6)


class TestApiIntegration(unittest.TestCase):
    """API 推送：只验证参数校验，绝不发起网络请求。"""

    def test_missing_url_raises_integration_error(self):
        from costhub.integrations import create_integration

        integration = create_integration("api", {})
        # 构造本身不报错；真正抛错是在 deliver() 的参数校验阶段，
        # 因此这里直接调用 deliver()（在发起任何 HTTP 之前就失败）。
        with self.assertRaises(IntegrationError):
            integration.deliver([make_expense(1)])

    def test_api_declares_url_as_required_option(self):
        from costhub.integrations import get_integration_class

        cls = get_integration_class("api")
        self.assertEqual(list(cls.required_options), ["url"])

    def test_api_unsupported_method_rejected(self):
        """非法 method 在发起 HTTP 之前就被拒绝（不会产生任何网络请求）。"""
        from costhub.integrations import create_integration

        integration = create_integration(
            "api", {"url": "https://example.invalid/x", "method": "DELETE"}
        )
        with self.assertRaises(IntegrationError):
            integration.deliver([make_expense(1)])


class TestLayer4Granularity(IntegrationTestCase):
    """第四层的粒度隔离。

    架构 §3.2：DAY 与 MONTH 是两套独立数据。第四层做任何聚合之前
    必须先决定用哪一套，绝不能把两者加在一起（否则金额翻倍）。

    本类覆盖五个出口：
      * analytics —— 合计只算一套，另一套在 ``excluded_other_granularity`` 里报告；
      * excel     —— 合计行按粒度各出一行；
      * personal  —— 行里带「粒度」列，DAY / MONTH 可区分；
      * enterprise—— 行里带「粒度」列；
      * api       —— 按粒度拆批，每个报文只含一种粒度。
    """

    def mixed_expenses(self):
        """一组 DAY + MONTH 混合的费用（金额刻意不同，便于看出是否被加在一起）。"""
        day = make_expense(1, 10.0, granularity="DAY")
        month = make_expense(
            2,
            100.0,
            granularity="MONTH",
            period="2026-12-01",
            occurred_at="2026-12-01T00:00:00Z",
        )
        return [day, month]

    # ------------------------------------------------------------------ #
    def test_analytics_never_merges_day_and_month(self):
        from costhub.integrations import create_integration

        integration = create_integration(
            "analytics",
            {"path": self.path("report.json"), "markdown_path": self.path("report.md")},
        )
        integration.deliver(self.mixed_expenses())
        with open(self.path("report.json"), encoding="utf-8") as fh:
            report = json.load(fh)

        summary = report["summary"]
        # 默认有 DAY 用 DAY：合计是 10，不是 110
        self.assertEqual(summary["granularity"], "DAY")
        self.assertAlmostEqual(summary["total_amount_base"], 10.0, places=6)
        self.assertEqual(summary["count"], 1)
        self.assertEqual(summary["total_records"], 1)
        self.assertEqual(summary["excluded_other_granularity"], 1)

    def test_analytics_can_be_forced_to_month(self):
        from costhub.integrations import create_integration

        integration = create_integration(
            "analytics",
            {
                "path": self.path("report.json"),
                "markdown_path": self.path("report.md"),
                "granularity": "MONTH",
            },
        )
        integration.deliver(self.mixed_expenses())
        with open(self.path("report.json"), encoding="utf-8") as fh:
            report = json.load(fh)

        summary = report["summary"]
        self.assertEqual(summary["granularity"], "MONTH")
        self.assertAlmostEqual(summary["total_amount_base"], 100.0, places=6)
        self.assertEqual(summary["excluded_other_granularity"], 1)

    def test_analytics_reports_each_granularity_separately(self):
        from costhub.integrations import create_integration

        integration = create_integration(
            "analytics",
            {"path": self.path("report.json"), "markdown_path": self.path("report.md")},
        )
        integration.deliver(self.mixed_expenses())
        with open(self.path("report.json"), encoding="utf-8") as fh:
            report = json.load(fh)

        breakdown = {row["granularity"]: row for row in report["by_granularity"]}
        self.assertIn("DAY", breakdown)
        self.assertIn("MONTH", breakdown)
        self.assertAlmostEqual(breakdown["DAY"]["amount_base"], 10.0, places=6)
        self.assertAlmostEqual(breakdown["MONTH"]["amount_base"], 100.0, places=6)

    # ------------------------------------------------------------------ #
    def test_excel_emits_one_total_row_per_granularity(self):
        from costhub.integrations.excel import _aggregate

        rows = [
            {
                "granularity": "DAY",
                "period": "2026-12-01",
                "vendor": "aliyun_bailian",
                "category": "ai_inference",
                "record_type": RECORD_TYPE_DETAIL,
                "amount": 10.0,
                "amount_base": 10.0,
                "currency": "CNY",
                "base_currency": "CNY",
            },
            {
                "granularity": "MONTH",
                "period": "2026-12-01",
                "vendor": "aliyun_bailian",
                "category": "ai_inference",
                "record_type": RECORD_TYPE_DETAIL,
                "amount": 100.0,
                "amount_base": 100.0,
                "currency": "CNY",
                "base_currency": "CNY",
            },
        ]
        summary_rows, total_rows = _aggregate(rows)

        self.assertEqual(len(summary_rows), 2)
        # 合计行按粒度各出一行，绝不合成一行 110
        self.assertEqual(len(total_rows), 2)
        totals = {row["粒度"]: row for row in total_rows}
        self.assertAlmostEqual(totals["DAY"]["本位币金额合计"], 10.0, places=6)
        self.assertAlmostEqual(totals["MONTH"]["本位币金额合计"], 100.0, places=6)

    # ------------------------------------------------------------------ #
    def test_personal_rows_carry_granularity_column(self):
        from costhub.integrations import create_integration

        csv_path = self.path("personal.csv")
        integration = create_integration(
            "personal",
            {"path": csv_path, "journal_path": self.path("personal.txt")},
        )
        integration.deliver(self.mixed_expenses())

        with open(csv_path, encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            self.assertIn("粒度", reader.fieldnames or [])
            rows = list(reader)
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["粒度"] for r in rows}, {"DAY", "MONTH"})

    # ------------------------------------------------------------------ #
    def test_enterprise_rows_carry_granularity_column(self):
        from costhub.integrations import create_integration

        csv_path = self.path("gl.csv")
        integration = create_integration(
            "enterprise",
            {"path": csv_path, "journal_path": self.path("journal.json")},
        )
        integration.deliver(self.mixed_expenses())

        with open(csv_path, encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            self.assertIn("粒度", reader.fieldnames or [])
            rows = list(reader)
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["粒度"] for r in rows}, {"DAY", "MONTH"})

    # ------------------------------------------------------------------ #
    def test_api_splits_batches_by_granularity(self):
        """API 出口按粒度拆批：每个报文只含一种粒度。"""
        from unittest import mock

        from costhub.integrations import create_integration

        integration = create_integration(
            "api", {"url": "https://example.invalid/x", "batch_size": 10}
        )
        captured = []

        def fake_post(url, payload, **kwargs):
            captured.append(payload)
            return 200, "ok"

        with mock.patch(
            "costhub.integrations.api.http_post_json", side_effect=fake_post
        ):
            result = integration.deliver(self.mixed_expenses())

        self.assertTrue(result["ok"])
        self.assertEqual(result["batches"], 2)   # DAY 一批、MONTH 一批
        self.assertEqual(result["count"], 2)
        self.assertEqual(len(captured), 2)

        by_gran = {p["granularity"]: p for p in captured}
        self.assertEqual(set(by_gran), {"DAY", "MONTH"})
        self.assertEqual(by_gran["DAY"]["count"], 1)
        self.assertEqual(by_gran["MONTH"]["count"], 1)
        # 每个报文里只有一种粒度
        for payload in captured:
            grans = {e.get("granularity") for e in payload["items"]}
            self.assertEqual(len(grans), 1)


# --------------------------------------------------------------------------- #
# HTTP API
# --------------------------------------------------------------------------- #
class TestApiLayer(unittest.TestCase):
    """FastAPI 接口层。"""

    @classmethod
    def setUpClass(cls):
        try:
            from fastapi.testclient import TestClient  # noqa: F401
        except ImportError:  # pragma: no cover
            raise unittest.SkipTest("需要 fastapi / httpx")

    def setUp(self):
        from fastapi.testclient import TestClient

        from costhub.api import app as app_module
        from costhub.api.app import create_app

        self.tmp = tempfile.mkdtemp(prefix="costhub-api-")
        self.db_path = os.path.join(self.tmp, "api.db")

        cfg_path = os.path.join(self.tmp, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "db_path": self.db_path,
                    "archive_dir": os.path.join(self.tmp, "archive"),
                    "accounts_file": os.path.join(self.tmp, "accounts.json"),
                },
                fh,
            )
        cfg = Config.load(cfg_path)
        self.config = cfg

        app = create_app(cfg)
        self.client = TestClient(app)
        with app_module._LOGIN_LOCK:
            app_module._LOGIN_FAILS.clear()
        setup = self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "SyntheticPass123!"},
        )
        self.assertEqual(setup.status_code, 200)

        hub = ExpenseHub(db_path=self.db_path, config=cfg.data)
        try:
            hub.import_records(
                [
                    make_raw(
                        transaction_id="a1", source="aliyun_bailian",
                        vendor="aliyun_bailian", account="prod",
                        occurred_at="2026-12-01", amount=10.0, currency="CNY",
                        item="qwen-max",
                    ),
                    make_raw(
                        transaction_id="a2", source="openai", vendor="openai",
                        account="prod", occurred_at="2026-12-02", amount=5.0,
                        currency="USD", item="gpt-4o",
                    ),
                ],
                source="aliyun_bailian",
                account="prod",
                archive=False,
            )
        finally:
            hub.close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_health(self):
        resp = self.client.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["records"], 2)
        self.assertEqual(body["base_currency"], "CNY")

    def test_meta(self):
        resp = self.client.get("/api/meta")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        for key in ("accounts", "connectors", "integrations", "vendors",
                    "fee_types", "categories", "dimensions", "granularities"):
            self.assertIn(key, body)
        self.assertIn("aliyun_bailian", {c["name"] for c in body["connectors"]})
        by_name = {c["name"]: c for c in body["connectors"]}
        self.assertTrue(by_name["aliyun_bailian"]["capabilities"]["emits_total"])
        self.assertEqual(
            by_name["aliyun_bailian"]["capabilities"]["data_start_date"],
            "2026-04-01",
        )
        self.assertEqual(by_name["aws"]["default_options"]["region"], "us-east-1")
        self.assertIn("capabilities", by_name["openai"])
        self.assertIn("dimensions", by_name["aliyun_bailian"])
        self.assertIn(
            "MAAS_TYPE",
            {d["code"] for d in by_name["aliyun_bailian"]["dimensions"]},
        )
        names = {i["name"] for i in body["integrations"]}
        for expected in ("personal", "enterprise", "excel", "analytics", "api"):
            self.assertIn(expected, names)

    def test_summary_shape_and_legacy_aliases(self):
        resp = self.client.get("/api/summary", params={"granularity": "DAY"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        expected = 10.0 + 5.0 * DEFAULT_RATES_TO_CNY["USD"]
        self.assertAlmostEqual(body["total_amount_base"], expected, places=6)
        self.assertEqual(body["count"], 2)
        # 旧看板字段名兼容
        for key in ("series", "total", "currency", "by_dimension"):
            self.assertIn(key, body)
        self.assertEqual(body["currency"], "CNY")
        self.assertAlmostEqual(body["total"]["amount"], expected, places=6)
        self.assertIsInstance(body["series"], list)
        self.assertEqual(len(body["series"]), 2)
        self.assertIsInstance(body["by_dimension"], list)

    def test_summary_respects_filters(self):
        resp = self.client.get("/api/summary", params={"source": "openai"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertAlmostEqual(
            body["total_amount_base"], 5.0 * DEFAULT_RATES_TO_CNY["USD"], places=6
        )
        self.assertEqual(body["count"], 1)

    def test_records_shape(self):
        resp = self.client.get("/api/records", params={"limit": 10})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["total"], 2)
        self.assertEqual(len(body["items"]), 2)
        first = body["items"][0]
        for key in ("date", "source", "vendor", "amount", "currency",
                    "amount_base", "record_type", "granularity"):
            self.assertIn(key, first)

    def test_records_respects_filters(self):
        resp = self.client.get("/api/records", params={"source": "openai"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["total"], 1)
        self.assertEqual(len(body["items"]), 1)
        self.assertEqual(body["items"][0]["source"], "openai")

    def test_summary_exposes_granularity_rows_for_dashboard(self):
        """看板要靠 ``granularity_rows`` 给明细表做硬过滤，KPI 与明细才同口径。"""
        resp = self.client.get("/api/summary", params={"granularity": "MONTH"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn("granularity_rows", body)
        # 本用例只导入了 DAY 明细，所以回退成 DAY
        self.assertEqual(body["granularity"], "DAY->MONTH")
        self.assertEqual(body["granularity_rows"], "DAY")

        # 用它做硬过滤，明细条数应与汇总条数一致
        rec = self.client.get(
            "/api/records", params={"granularity": body["granularity_rows"]}
        )
        self.assertEqual(rec.status_code, 200)
        self.assertEqual(rec.json()["total"], body["count"])

    def test_summary_series_uses_same_filters_as_total(self):
        """F2：series 必须和 total 用同一套过滤条件，否则看板自相矛盾。"""
        resp = self.client.get("/api/summary", params={"source": "openai"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(len(body["series"]), 1)
        for point in body["series"]:
            self.assertEqual(set(point.keys()), {"date", "amount", "count"})
        self.assertAlmostEqual(
            sum(p["amount"] for p in body["series"]),
            body["total_amount_base"],
            places=6,
        )
        self.assertEqual(sum(p["count"] for p in body["series"]), body["count"])

    def test_records_record_type_filter(self):
        """F10：默认只统计 detail；record_type= 才是全量；total 单独可取。"""
        hub = ExpenseHub(db_path=self.db_path, config=self.config.data)
        try:
            hub.import_records(
                [
                    make_raw(
                        transaction_id="a3-total", source="aliyun_bailian",
                        vendor="aliyun_bailian", account="prod",
                        occurred_at="2026-12-01", amount=15.0, currency="CNY",
                        item="合计", record_type=RECORD_TYPE_TOTAL,
                    ),
                ],
                source="aliyun_bailian",
                account="prod",
                archive=False,
            )
        finally:
            hub.close()

        default = self.client.get("/api/records").json()
        self.assertEqual(default["total"], 2)
        every = self.client.get("/api/records", params={"record_type": ""}).json()
        self.assertEqual(every["total"], 3)
        totals = self.client.get("/api/records", params={"record_type": "total"}).json()
        self.assertEqual(totals["total"], 1)

        # 汇总默认仍只算 detail，不受明细列表的全量口径影响
        summary = self.client.get("/api/summary").json()
        expected = 10.0 + 5.0 * DEFAULT_RATES_TO_CNY["USD"]
        self.assertAlmostEqual(summary["total_amount_base"], expected, places=6)
        self.assertEqual(summary["count"], 2)

    def test_push_error_message_is_redacted(self):
        """F14：投递失败信息里不能带凭证。"""
        from unittest import mock

        class FakeIntegration:
            def deliver(self, expenses, context=None):
                raise IntegrationError("Authorization: Bearer sk-fake-secret-123456")

        with mock.patch(
            "costhub.integrations.create_integration", return_value=FakeIntegration()
        ):
            resp = self.client.post("/api/push", json={"integration": "api"})

        self.assertEqual(resp.status_code, 502)
        body = resp.json()
        self.assertEqual(body["integration"], "api")
        self.assertFalse(body["ok"])
        self.assertNotIn("sk-fake-secret-123456", body["message"])
        self.assertIn("***", body["message"])

    def test_meta_no_demo_account_and_default_granularity(self):
        body = self.client.get("/api/meta").json()
        self.assertEqual(body["accounts"], [])
        self.assertEqual(body["default_granularity"], "DAY")
        r = self.client.post("/api/collect", json={})
        self.assertEqual(r.status_code, 400)
        self.assertIn("账号", r.json()["detail"])

    def test_records_business_fields_and_zero_filter(self):
        hub = ExpenseHub(db_path=self.db_path, config=self.config.data)
        try:
            hub.import_records(
                [
                    make_raw(
                        transaction_id="z1", source="aliyun_bailian",
                        vendor="aliyun_bailian", account="prod",
                        occurred_at="2026-12-03", amount=0.0, currency="CNY",
                        item="zero-row",
                    )
                ],
                source="aliyun_bailian",
                account="prod",
                archive=False,
            )
        finally:
            hub.close()
        body = self.client.get("/api/records", params={"limit": 100}).json()
        self.assertEqual(body["total"], 2)
        self.assertTrue(all(i["amount"] not in (0, 0.0, None) for i in body["items"]))
        first = body["items"][0]
        for key in ("channel", "api_key", "maas_type", "name",
                    "granularity_name", "period_label"):
            self.assertIn(key, first)
        self.assertIn("当天数据", first["period_label"])
        visible = self.client.get(
            "/api/records", params={"exclude_zero": False}
        ).json()
        self.assertEqual(visible["total"], 3)

    def test_export_business_csv_and_jsonl(self):
        from costhub.core.models import BUSINESS_LEDGER_FIELDS

        resp = self.client.get("/api/export", params={"format": "csv"})
        self.assertEqual(resp.status_code, 200)
        lines = resp.text.strip().splitlines()
        self.assertEqual(
            lines[0].lstrip("\ufeff").split(","), BUSINESS_LEDGER_FIELDS
        )
        self.assertEqual(len(lines), 3)  # 表头 + 2 条 detail 费用

        j = self.client.get("/api/export", params={"format": "jsonl"})
        self.assertEqual(j.status_code, 200)
        items = [json.loads(line) for line in j.text.strip().splitlines() if line]
        self.assertEqual(len(items), 2)
        self.assertIn("channel", items[0])
        self.assertIn("period_label", items[0])


class TestAuthAndSettings(unittest.TestCase):
    """登录认证 + 可视化系统设置（全流程走 API）。"""

    def setUp(self):
        try:
            from fastapi.testclient import TestClient
        except ImportError:  # pragma: no cover
            self.skipTest("需要 fastapi / httpx")
        from costhub.api import app as app_module
        from costhub.api.app import create_app

        with app_module._LOGIN_LOCK:
            app_module._LOGIN_FAILS.clear()
        self.tmp = tempfile.mkdtemp(prefix="costhub-auth-")
        self.db_path = os.path.join(self.tmp, "api.db")
        self.accounts_file = os.path.join(self.tmp, "accounts.json")
        self.config_file = os.path.join(self.tmp, "config.json")
        with open(self.config_file, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "db_path": self.db_path,
                    "accounts_file": self.accounts_file,
                    "archive_dir": os.path.join(self.tmp, "archive"),
                },
                fh,
            )
        self.cfg = Config.load(self.config_file)
        self.app = create_app(self.cfg)
        self.client = TestClient(self.app)
        r = self.client.post(
            "/api/auth/setup",
            json={
                "username": "admin",
                "password": "SyntheticPass123!",
            },
        )
        self.assertEqual(r.status_code, 200)
        self.app_module = app_module

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_auth_gate_and_login(self):
        from fastapi.testclient import TestClient

        c = TestClient(self.app)
        self.assertEqual(c.get("/api/summary").status_code, 401)
        st = c.get("/api/auth/status").json()
        self.assertFalse(st["setup_required"])
        self.assertFalse(st["authenticated"])
        self.assertEqual(
            c.post(
                "/api/auth/setup",
                json={"username": "x2", "password": "SyntheticPass999!"},
            ).status_code,
            403,
        )
        self.assertEqual(
            c.post(
                "/api/auth/login",
                json={"username": "admin", "password": "BadPass999"},
            ).status_code,
            401,
        )
        ok = c.post(
            "/api/auth/login",
            json={"username": "admin", "password": "SyntheticPass123!"},
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(c.get("/api/summary").status_code, 200)
        self.assertEqual(c.post("/api/auth/logout").status_code, 200)
        self.assertEqual(c.get("/api/summary").status_code, 401)

    def test_login_rate_limit(self):
        from fastapi.testclient import TestClient

        c = TestClient(self.app)
        for _ in range(5):
            r = c.post(
                "/api/auth/login",
                json={"username": "admin", "password": "BadPass999"},
            )
            self.assertEqual(r.status_code, 401)
        r = c.post(
            "/api/auth/login",
            json={"username": "admin", "password": "BadPass999"},
        )
        self.assertEqual(r.status_code, 429)
        self.assertIn("登录失败次数过多", r.json()["detail"])

    def test_settings_config_update_and_dimension_merge(self):
        r = self.client.put(
            "/api/settings",
            json={"config": {"top_num": 5, "region": "cn-hangzhou", "dimensions": ["MAAS_TYPE"]}},
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["config"]["top_num"], 5)
        self.assertEqual(body["config"]["region"], "cn-hangzhou")
        self.assertEqual(body["config"]["dimensions"], ["MAAS_TYPE"])
        bad = self.client.put("/api/settings", json={"config": {"top_num": 99}})
        self.assertEqual(bad.status_code, 400)
        merged = self.client.put(
            "/api/settings",
            json={"config": {"dimensions": ["MAAS_TYPE", "BASE_MODEL", "API_KEY_ID"]}},
        ).json()
        self.assertEqual(merged["config"]["dimensions"], ["API_KEY_DETAIL"])

    def test_settings_account_masking_and_default(self):
        r = self.client.post(
            "/api/settings/accounts",
            json={
                "name": "prod",
                "connector": "aliyun_bailian",
                "description": "生产",
                "credential_mode": "ak",
                "access_key_id": "synthetic-ak-id",
                "access_key_secret": "synthetic-ak-secret",
            },
        )
        self.assertEqual(r.status_code, 200)
        account = r.json()["accounts"][0]
        self.assertEqual(account["access_key_secret"], "••••••")
        self.assertTrue(account["default"])
        # 回传掩码 = 保持原值不变
        r = self.client.post(
            "/api/settings/accounts",
            json={
                "name": "prod",
                "connector": "aliyun_bailian",
                "credential_mode": "ak",
                "access_key_id": "••••••",
                "access_key_secret": "••••••",
            },
        )
        self.assertEqual(r.status_code, 200)
        with open(self.accounts_file, encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data["accounts"]["prod"]["access_key_secret"], "synthetic-ak-secret")
        # 编辑其它字段时保住手工写入的 endpoint
        data["accounts"]["prod"]["endpoint"] = "https://modelstudio.cn-beijing.aliyuncs.com"
        with open(self.accounts_file, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        r = self.client.post(
            "/api/settings/accounts",
            json={
                "name": "prod",
                "connector": "aliyun_bailian",
                "credential_mode": "ak",
                "description": "改名了",
            },
        )
        self.assertEqual(r.status_code, 200)
        with open(self.accounts_file, encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(
            data["accounts"]["prod"]["endpoint"],
            "https://modelstudio.cn-beijing.aliyuncs.com",
        )
        self.assertEqual(data["accounts"]["prod"]["description"], "改名了")
        deleted = self.client.delete("/api/settings/accounts/prod")
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json()["accounts"], [])

    def test_settings_integration_masking_and_disable(self):
        r = self.client.post(
            "/api/settings/integrations",
            json={
                "name": "api",
                "enabled": True,
                "url": "https://example.invalid/hook",
                "token_env": "MY_API_TOKEN",
                "token": "synthetic-webhook-token",
                "timeout": 15,
            },
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json()["config"]["integrations"]["api"]["token"], "••••••"
        )
        # 掩码回传保持原值
        r = self.client.post(
            "/api/settings/integrations",
            json={
                "name": "api",
                "enabled": True,
                "url": "https://example.invalid/hook",
                "token": "••••••",
            },
        )
        self.assertEqual(r.status_code, 200)
        with open(self.config_file, encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(
            data["integrations"]["api"]["token"], "synthetic-webhook-token"
        )
        deleted = self.client.delete("/api/settings/integrations/api")
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(
            deleted.json()["config"]["integrations"]["api"].get("enabled")
        )

    def test_collect_uses_config_granularity_when_omitted(self):
        from unittest import mock

        with open(self.accounts_file, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "default": "prod",
                    "accounts": {
                        "prod": {
                            "connector": "aliyun_bailian",
                            "access_key_id": "synthetic-ak",
                            "access_key_secret": "synthetic-ak-secret",
                        }
                    },
                },
                fh,
            )
        seen = {}

        class FakeResult:
            def to_dict(self):
                return {
                    "expense_count": 0,
                    "inserted": 0,
                    "updated": 0,
                    "duplicates": 0,
                    "cleaned": 0,
                    "amount_base": 0.0,
                    "base_currency": "CNY",
                    "anomalies": 0,
                    "reconcile_mismatch": 0,
                    "warnings": [],
                }

        def fake_collect(self_hub, **kwargs):
            seen["granularity"] = kwargs.get("granularity")
            return FakeResult()

        with mock.patch("costhub.hub.ExpenseHub.collect", fake_collect):
            self.client.put("/api/settings", json={"config": {"granularity": "MONTH"}})
            r = self.client.post("/api/collect", json={})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(seen["granularity"], "MONTH")
            self.assertEqual(r.json()["granularity"], "MONTH")
            r = self.client.post("/api/collect", json={"granularity": "DAY"})
            self.assertEqual(seen["granularity"], "DAY")
            bad = self.client.post("/api/collect", json={"granularity": "WEEK"})
            self.assertEqual(bad.status_code, 400)

    def test_change_password(self):
        from fastapi.testclient import TestClient

        r = self.client.post(
            "/api/auth/password",
            json={
                "old_password": "SyntheticPass123!",
                "new_password": "{{SECRET_abc99999}}",
            },
        )
        self.assertEqual(r.status_code, 200)
        c = TestClient(self.app)
        self.assertEqual(
            c.post(
                "/api/auth/login",
                json={"username": "admin", "password": "SyntheticPass123!"},
            ).status_code,
            401,
        )
        self.assertEqual(
            c.post(
                "/api/auth/login",
                json={"username": "admin", "password": "{{SECRET_abc99999}}"},
            ).status_code,
            200,
        )


class TestKeyDetailDimension(unittest.TestCase):
    """复合维度 API_KEY_DETAIL：Key × 业务类型 × 基础模型。"""

    def test_normalize_dimensions_merges_legacy_triple(self):
        from costhub.core.models import KEY_DETAIL_DIMENSION, normalize_dimensions

        out = normalize_dimensions(["MAAS_TYPE", "BASE_MODEL", "API_KEY_ID"])
        self.assertIn(KEY_DETAIL_DIMENSION, out)
        self.assertNotIn("MAAS_TYPE", out)
        self.assertNotIn("BASE_MODEL", out)
        self.assertNotIn("API_KEY_ID", out)
        self.assertEqual(normalize_dimensions(["MAAS_TYPE"]), ["MAAS_TYPE"])
        self.assertEqual(normalize_dimensions(None), [])

    def test_key_detail_drill_down(self):
        from costhub.connectors.aliyun_bailian import AliyunBailianConnector

        def fake_fetch(start, end, granularity, group_by, filters=None, **kw):
            if group_by == "API_KEY_ID":
                return {"resultByTime": [{
                    "date": "2026-12-01", "amount": 12.0, "currency": "CNY",
                    "details": [{"key": "sk-1", "name": "Key One", "amount": 12.0,
                                 "pretaxAmount": 10.0, "taxAmount": 2.0}],
                }]}
            if group_by == "MAAS_TYPE":
                return {"resultByTime": [{
                    "date": "2026-12-01", "amount": 12.0, "currency": "CNY",
                    "details": [{"key": "inference", "name": "模型调用", "amount": 12.0,
                                 "pretaxAmount": 10.0, "taxAmount": 2.0}],
                }]}
            return {"resultByTime": [{
                "date": "2026-12-01", "amount": 12.0, "currency": "CNY",
                "details": [
                    {"key": "qwen-max", "name": "Qwen Max", "amount": 7.0},
                    {"key": "qwen-plus", "name": "Qwen Plus", "amount": 5.0},
                ],
            }]}

        c = AliyunBailianConnector("prod", {})
        c._fetch_trend = fake_fetch
        recs = c.collect("2026-12-01", "2026-12-01", "DAY", ["API_KEY_DETAIL"])
        totals = [r for r in recs if r.record_type == RECORD_TYPE_TOTAL]
        self.assertEqual(len(totals), 1)
        self.assertAlmostEqual(totals[0].amount, 12.0)
        details = [r for r in recs if r.record_type == RECORD_TYPE_DETAIL]
        self.assertEqual(len(details), 2)
        keys = sorted(r.dimensions["API_KEY_DETAIL"] for r in details)
        self.assertEqual(keys, ["sk-1|inference|qwen-max", "sk-1|inference|qwen-plus"])
        self.assertAlmostEqual(sum(r.amount for r in details), 12.0)
        self.assertIn("Key One", details[0].item)

    def test_key_detail_budget_and_truncation(self):
        from costhub.connectors.aliyun_bailian import AliyunBailianConnector

        calls = {"n": 0}
        def fake_fetch_budget(start, end, granularity, group_by, filters=None, **kw):
            calls["n"] += 1
            return {"resultByTime": [{
                "date": "2026-12-01", "amount": 5.0, "currency": "CNY",
                "details": [{"key": "sk-9", "name": "Key Nine", "amount": 5.0}],
            }]}

        c = AliyunBailianConnector("prod", {"max_drill_calls": 1})
        c._fetch_trend = fake_fetch_budget
        recs = c.collect("2026-12-01", "2026-12-01", "DAY", ["API_KEY_DETAIL"])
        details = [r for r in recs if r.record_type == RECORD_TYPE_DETAIL]
        self.assertEqual(len(details), 1)
        self.assertEqual(details[0].dimensions["API_KEY_DETAIL"], "sk-9||")
        self.assertEqual(calls["n"], 1)

        def fake_fetch_gap(start, end, granularity, group_by, filters=None, **kw):
            if group_by == "API_KEY_ID":
                return {"resultByTime": [{
                    "date": "2026-12-01", "amount": 10.0, "currency": "CNY",
                    "details": [{"key": "sk-1", "name": "Key One", "amount": 8.0}],
                }]}
            if group_by == "MAAS_TYPE":
                return {"resultByTime": [{
                    "date": "2026-12-01", "amount": 8.0, "currency": "CNY",
                    "details": [{"key": "inference", "name": "模型调用", "amount": 8.0}],
                }]}
            return {"resultByTime": [{
                "date": "2026-12-01", "amount": 8.0, "currency": "CNY",
                "details": [{"key": "qwen-max", "name": "Qwen Max", "amount": 8.0}],
            }]}

        c2 = AliyunBailianConnector("prod", {})
        c2._fetch_trend = fake_fetch_gap
        recs2 = c2.collect("2026-12-01", "2026-12-01", "DAY", ["API_KEY_DETAIL"])
        details2 = [r for r in recs2 if r.record_type == RECORD_TYPE_DETAIL]
        self.assertAlmostEqual(sum(r.amount for r in details2), 10.0, places=6)
        gap = [r for r in details2 if r.dimensions["API_KEY_DETAIL"] == "||"]
        self.assertEqual(len(gap), 1)
        self.assertAlmostEqual(gap[0].amount, 2.0, places=6)

    def test_key_detail_multiple_maas_types_same_key_same_day(self):
        from costhub.connectors.aliyun_bailian import AliyunBailianConnector

        def fake_fetch(start, end, granularity, group_by, filters=None, **kw):
            if group_by == "API_KEY_ID":
                return {"resultByTime": [{
                    "date": "2026-12-01", "amount": 10.0, "currency": "CNY",
                    "details": [{"key": "sk-1", "name": "Key One", "amount": 10.0}],
                }]}
            if group_by == "MAAS_TYPE":
                return {"resultByTime": [{
                    "date": "2026-12-01", "amount": 10.0, "currency": "CNY",
                    "details": [
                        {"key": "inference", "name": "模型调用", "amount": 7.0},
                        {"key": "training", "name": "模型训练", "amount": 3.0},
                    ],
                }]}
            maas = ""
            for code, values in (filters or []):
                if code == "MAAS_TYPE":
                    maas = values[0]
            model = "qwen-max" if maas == "inference" else "qwen-train"
            amount = 7.0 if maas == "inference" else 3.0
            return {"resultByTime": [{
                "date": "2026-12-01", "amount": amount, "currency": "CNY",
                "details": [{"key": model, "name": model, "amount": amount}],
            }]}

        c = AliyunBailianConnector("prod", {})
        c._fetch_trend = fake_fetch
        recs = c.collect("2026-12-01", "2026-12-01", "DAY", ["API_KEY_DETAIL"])
        details = [r for r in recs if r.record_type == RECORD_TYPE_DETAIL]
        self.assertEqual(len(details), 2)
        keys = sorted(r.dimensions["API_KEY_DETAIL"] for r in details)
        self.assertEqual(
            keys, ["sk-1|inference|qwen-max", "sk-1|training|qwen-train"]
        )
        self.assertAlmostEqual(sum(r.amount for r in details), 10.0, places=6)

    def test_collect_cleans_legacy_split_rows(self):
        from costhub.hub.service import ExpenseHub

        tmp = tempfile.mkdtemp(prefix="costhub-clean-")
        try:
            hub = ExpenseHub(
                db_path=os.path.join(tmp, "c.db"),
                config={"archive_dir": os.path.join(tmp, "archive")},
            )
            try:
                legacy = [
                    make_raw(transaction_id="l1", dimensions={"API_KEY_ID": "k1"}, amount=1.0),
                    make_raw(transaction_id="l2", dimensions={"BASE_MODEL": "m1"}, amount=1.0),
                    make_raw(transaction_id="l3", dimensions={"MAAS_TYPE": "inference"}, amount=1.0),
                ]
                hub.import_records(legacy, source="aliyun_bailian", account="prod", archive=False)

                class FakeConnector:
                    name = "aliyun_bailian"
                    account = "prod"
                    warnings = []
                    full_snapshot = True

                    def requested_dimensions(self, dims=None):
                        return ["API_KEY_DETAIL"]

                    def collect(self, start, end, granularity="DAY", dimensions=None):
                        return [make_raw(
                            transaction_id="new1",
                            dimensions={
                                "API_KEY_DETAIL": "k1|inference|m1",
                                "API_KEY_ID": "k1",
                                "MAAS_TYPE": "inference",
                                "BASE_MODEL": "m1",
                            },
                            amount=1.0,
                        )]

                res = hub.collect(
                    FakeConnector(), account="prod",
                    start="2026-12-01", end="2026-12-01", archive=False,
                )
                self.assertEqual(res.cleaned, 3)
                rows = hub.records(source="aliyun_bailian", record_type="")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0].dimensions.get("API_KEY_DETAIL"), "k1|inference|m1")
            finally:
                hub.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestCredentialGuard(unittest.TestCase):
    """凭证必须来自账号显式配置，不静默回落环境变量默认凭证链。"""

    def test_accounts_template_is_empty(self):
        from costhub.accounts import accounts_template

        tpl = accounts_template()
        self.assertEqual(tpl["accounts"], {})
        self.assertIsNone(tpl["default"])

    def test_env_credentials_require_explicit_names(self):
        from costhub.accounts import AccountError, resolve_credentials

        env = {
            "ALIBABA_CLOUD_ACCESS_KEY_ID": "synthetic-env-ak",
            "ALIBABA_CLOUD_ACCESS_KEY_SECRET": "synthetic-env-sk",
            "OPENAI_API_KEY": "synthetic-openai-key",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            with self.assertRaises(AccountError):
                resolve_credentials({"connector": "aliyun_bailian"}, "prod")
            cred = resolve_credentials(
                {
                    "connector": "aliyun_bailian",
                    "ak_env": "ALIBABA_CLOUD_ACCESS_KEY_ID",
                    "sk_env": "ALIBABA_CLOUD_ACCESS_KEY_SECRET",
                },
                "prod",
            )
            self.assertEqual(cred["access_key_id"], "synthetic-env-ak")
            with self.assertRaises(AccountError):
                resolve_credentials({"connector": "openai"}, "oa")
            cred2 = resolve_credentials(
                {"connector": "openai", "api_key_env": "OPENAI_API_KEY"}, "oa"
            )
            self.assertEqual(cred2["api_key"], "synthetic-openai-key")


class TestBusinessLedger(unittest.TestCase):
    """业务视角账本行：渠道 / Key / 业务类型 / 名称 / 数据口径 / 日期。"""

    def _expense(self, day, amount, **kwargs):
        gran = kwargs.pop("granularity", "DAY")
        period = kwargs.pop("period", day)
        return make_expense(
            1, amount=amount, period=period, granularity=gran,
            source="aliyun_bailian", vendor="aliyun_bailian", account="prod",
            item="Key One · 模型调用 · Qwen Max",
            dimensions={
                "API_KEY_DETAIL": "sk-1|inference|qwen-max",
                "API_KEY_ID": "sk-1",
                "MAAS_TYPE": "inference",
                "BASE_MODEL": "qwen-max",
            },
            raw={
                "api_key_name": "Key One",
                "maas_type_name": "模型调用",
                "base_model_name": "Qwen Max",
            },
            **kwargs,
        )

    def test_business_columns_and_labels(self):
        from costhub.core.models import (
            BUSINESS_LEDGER_FIELDS,
            LEDGER_FIELDS,
            ledger_rows,
        )

        for field in BUSINESS_LEDGER_FIELDS:
            self.assertIn(field, LEDGER_FIELDS)
        recs = [
            self._expense("2026-12-01", 6.0, tax_amount=1.0),
            self._expense("2026-12-02", 12.0, tax_amount=2.0),
            make_expense(9, amount=100.0, period="2026-12-01", record_type=RECORD_TYPE_TOTAL,
                         item="合计", source="aliyun_bailian", vendor="aliyun_bailian"),
        ]
        rows = ledger_rows(recs)
        self.assertEqual(len(rows), 2)
        self.assertEqual(set(rows[0]), set(BUSINESS_LEDGER_FIELDS))
        self.assertEqual(rows[0]["channel"], "阿里云")
        self.assertEqual(rows[0]["api_key"], "sk-1")
        self.assertEqual(rows[0]["maas_type"], "模型调用")
        self.assertEqual(rows[0]["name"], "Qwen Max")
        self.assertEqual(rows[0]["granularity_name"], "日数据")
        self.assertIn("当天数据", rows[0]["period_label"])
        self.assertTrue(all(r["name"] != "合计" for r in rows))
        self.assertEqual(sorted(r["amount"] for r in rows), [6.0, 12.0])

        month_rows = ledger_rows([
            self._expense("2026-12-01", 10.0, granularity="MONTH", period="2026-12-01")
        ])
        self.assertEqual(month_rows[0]["granularity_name"], "月数据")
        self.assertIn("整月汇总", month_rows[0]["period_label"])
        self.assertIn("2026-12-31", month_rows[0]["period_label"])

        totals_only = ledger_rows([
            make_expense(9, amount=30.0, period="2026-12-01", record_type=RECORD_TYPE_TOTAL,
                         item="合计", source="aliyun_bailian", vendor="aliyun_bailian")
        ])
        self.assertEqual(len(totals_only), 1)
        self.assertAlmostEqual(totals_only[0]["amount"], 30.0)


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
class TestConfig(unittest.TestCase):
    """配置加载与属性。"""

    def test_defaults(self):
        cfg = Config.load("__no_such_config__.json")
        self.assertEqual(cfg.db_path, DEFAULTS["db_path"])
        self.assertEqual(cfg.archive_dir, DEFAULTS["archive_dir"])
        self.assertEqual(cfg.granularity, "DAY")
        # 连接器默认参数归连接器自己声明，不再放在全局配置里
        self.assertEqual(cfg.data_start_date, "")
        self.assertEqual(cfg.section("connector"), {})
        self.assertEqual(cfg.section("connectors"), {})
        self.assertNotIn("dimensions", DEFAULTS)
        self.assertNotIn("region", DEFAULTS)
        # normalization / hub / integrations 是四个分节
        self.assertEqual(cfg.normalization["base_currency"], "CNY")
        self.assertEqual(cfg.normalization["fx"]["rates"]["USD"], 7.10)
        self.assertIn("reconcile_tolerance", cfg.hub)
        self.assertIn("excel", cfg.integrations)
        self.assertIn("personal", cfg.integrations)

    def test_env_override(self):
        os.environ["COSTHUB_DB_PATH"] = os.path.join("data", "from-env.db")
        try:
            cfg = Config.load("__no_such_config__.json")
            self.assertEqual(cfg.db_path, os.path.join("data", "from-env.db"))
        finally:
            del os.environ["COSTHUB_DB_PATH"]


class TestConnectorPluginization(unittest.TestCase):
    """连接器默认参数 / 能力 / 凭证 / 词典必须由插件自己声明。"""

    def _cleanup_demo(self):
        from costhub.connectors import CONNECTORS
        from costhub.core import models

        CONNECTORS._items.pop("_demo_platform", None)
        models.CONNECTOR_METADATA.pop("_demo_platform", None)
        models.CONNECTOR_VENDOR_ALIASES.pop("_demo_platform", None)
        models.CONNECTOR_DEFAULT_VENDORS.pop("_demo_platform", None)
        models.CONNECTOR_VENDOR_CATEGORIES.pop("_demo_vendor", None)
        models.VENDORS[:] = [
            v for v in models.VENDORS if v.get("code") != "_demo_vendor"
        ]
        models.VENDOR_NAMES.pop("_demo_vendor", None)
        models.DIMENSIONS[:] = [
            d for d in models.DIMENSIONS if d.get("code") != "_DEMO_DIM"
        ]
        models.DIMENSION_NAMES.pop("_DEMO_DIM", None)

    def test_builtin_connectors_declare_capabilities(self):
        from costhub.connectors import CONNECTORS, list_connectors

        for name in list_connectors():
            meta = CONNECTORS.get(name).metadata()
            self.assertIn("capabilities", meta)
            self.assertIn("default_options", meta)
            self.assertIn("credential_fields", meta)
            for key in meta["default_options"]:
                low = key.lower()
                self.assertNotIn("secret", low)
                self.assertNotIn("token", low)
        aliyun = CONNECTORS.get("aliyun_bailian").metadata()
        self.assertEqual(aliyun["default_dimensions"], ["API_KEY_DETAIL"])
        self.assertTrue(aliyun["capabilities"]["emits_total"])
        aws = CONNECTORS.get("aws").metadata()
        self.assertEqual(aws["default_options"]["region"], "us-east-1")
        self.assertNotIn("dimensions", aws["default_options"])
        self.assertFalse(CONNECTORS.get("saas").metadata()["requires_credentials"])

    def test_new_connector_registers_vendor_dimension_and_category(self):
        from costhub.connectors.base import BaseConnector, register
        from costhub.core import models
        from costhub.hub.classify import classify
        from costhub.normalization.taxonomy import normalize_vendor

        class DemoConnector(BaseConnector):
            name = "_demo_platform"
            vendor = "_demo_vendor"
            label = "演示平台"
            supports_dimensions = True
            default_options = {"timeout": 7}
            default_dimensions = ["_DEMO_DIM"]
            capabilities = {
                "granularities": ["DAY"],
                "emits_total": False,
                "record_kinds": ["cost"],
                "data_start_date": None,
            }
            vendor_aliases = {"演示平台": "_demo_vendor", "demo": "_demo_vendor"}
            dimension_catalog = [{"code": "_DEMO_DIM", "name": "演示维度"}]
            default_category = "cloud_infra"
            credential_fields = ["api_key"]

            @classmethod
            def resolve_credentials(cls, spec, name=""):
                return {"api_key": spec.get("api_key", ""), "source": "demo"}

        try:
            register("_demo_platform", DemoConnector)
            self.assertIn("_demo_vendor", models.VENDOR_NAMES)
            self.assertEqual(models.VENDOR_NAMES["_demo_vendor"], "演示平台")
            self.assertEqual(models.DIMENSION_NAMES["_DEMO_DIM"], "演示维度")
            self.assertEqual(
                normalize_vendor("演示平台", "_demo_platform"), "_demo_vendor"
            )

            exp = make_expense(1, vendor="_demo_vendor", category="other", item="")
            self.assertEqual(classify(exp), "cloud_infra")

            inst = DemoConnector(account="acc")
            self.assertEqual(inst.opt("timeout"), 7)
            self.assertEqual(inst.requested_dimensions(), ["_DEMO_DIM"])
        finally:
            self._cleanup_demo()

    def test_accounts_credentials_delegate_to_connector(self):
        from costhub.accounts import resolve_credentials
        from costhub.connectors.base import BaseConnector, register

        class DemoConnector(BaseConnector):
            name = "_demo_platform"
            vendor = "_demo_vendor"
            label = "演示平台"
            credential_fields = ["custom_credential"]

            @classmethod
            def resolve_credentials(cls, spec, name=""):
                return {"custom_credential": "resolved", "source": "demo-source"}

        try:
            register("_demo_platform", DemoConnector)
            cred = resolve_credentials({"connector": "_demo_platform"}, "acc")
            self.assertEqual(cred["custom_credential"], "resolved")
            self.assertEqual(cred["source"], "demo-source")
        finally:
            self._cleanup_demo()

    def test_connector_options_do_not_inject_bailian_globals(self):
        from costhub.accounts import connector_options

        cfg = {
            "connector": {"region": "cn-beijing", "dimensions": ["MAAS_TYPE"]},
            "connectors": {"aws": {"timeout": 99}},
        }
        opts = connector_options(
            {
                "connector": "aws",
                "region": "us-west-2",
                "access_key_id": "synthetic-ak",
                "access_key_secret": "synthetic-sk",
            },
            "aws",
            config=cfg,
        )
        self.assertEqual(opts["region"], "us-west-2")
        self.assertEqual(opts["timeout"], 99)
        self.assertNotIn("dimensions", opts)
        self.assertNotIn("access_key_id", opts)
        self.assertEqual(opts["credentials"]["access_key_id"], "synthetic-ak")
        self.assertEqual(opts["credentials"]["source"], "access_key_id/access_key_secret")

    def test_aliyun_legacy_config_still_works(self):
        from costhub.accounts import connector_options

        opts = connector_options(
            {
                "connector": "aliyun_bailian",
                "access_key_id": "synthetic-ak",
                "access_key_secret": "synthetic-sk",
            },
            "prod",
            config={
                "connector": {
                    "region": "cn-hangzhou",
                    "dimensions": ["BASE_MODEL"],
                }
            },
        )
        self.assertEqual(opts["region"], "cn-hangzhou")
        self.assertEqual(opts["dimensions"], ["BASE_MODEL"])
        self.assertEqual(opts["max_span_days"], 31)

    def test_connector_specific_options_pass_through(self):
        from costhub.accounts import connector_options

        opts = connector_options(
            {
                "connector": "openai",
                "api_key": "synthetic-key",
                "source": "usage",
                "timeout": 12,
                "organization_id": "org-demo",
            },
            "oa",
            config={},
        )
        self.assertEqual(opts["source"], "usage")
        self.assertEqual(opts["timeout"], 12)
        self.assertEqual(opts["organization_id"], "org-demo")
        self.assertEqual(opts["bucket_width"], "1d")
        self.assertNotIn("api_key", opts)
        self.assertEqual(opts["credentials"]["api_key"], "synthetic-key")

    def test_account_secret_like_fields_never_pass_through(self):
        from costhub.accounts import connector_options

        opts = connector_options(
            {
                "connector": "saas",
                "statement_file": "statements/demo.csv",
                "custom_api_key": "synthetic-api-key",
                "custom_secret": "synthetic-secret",
                "refresh_token": "synthetic-token",
            },
            "saas",
            config={},
        )
        self.assertEqual(opts["statement_file"], "statements/demo.csv")
        for key in ("custom_api_key", "custom_secret", "refresh_token"):
            self.assertNotIn(key, opts)

    def test_api_collect_does_not_inject_legacy_dimensions(self):
        from unittest import mock

        from costhub.api.app import _collect_one

        tmp = tempfile.mkdtemp(prefix="costhub-collect-")
        try:
            accounts_path = os.path.join(tmp, "accounts.json")
            with open(accounts_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "accounts": {
                            "aws": {
                                "connector": "aws",
                                "access_key_id": "synthetic-ak",
                                "access_key_secret": "synthetic-aws-sk-value",
                            }
                        }
                    },
                    fh,
                )
            cfg = Config.load("__no_such_config__.json")
            cfg.data["db_path"] = os.path.join(tmp, "c.db")
            cfg.data["archive_dir"] = os.path.join(tmp, "archive")
            cfg.data["accounts_file"] = accounts_path
            cfg.data["dimensions"] = ["MAAS_TYPE"]

            captured = {}

            class FakeResult:
                def to_dict(self):
                    return {
                        "expense_count": 0,
                        "inserted": 0,
                        "updated": 0,
                        "duplicates": 0,
                        "amount_base": 0.0,
                        "base_currency": "CNY",
                        "anomalies": 0,
                        "reconcile_mismatch": 0,
                        "warnings": [],
                    }

            def fake_collect(self, **kwargs):
                captured.update(kwargs)
                return FakeResult()

            with mock.patch("costhub.hub.ExpenseHub.collect", fake_collect):
                body = _collect_one(
                    cfg,
                    "aws",
                    None,
                    "2026-01-01",
                    "2026-01-31",
                    "DAY",
                    None,
                )
            self.assertEqual(body["status"], "ok")
            self.assertIsNone(captured["dimensions"])
            self.assertEqual(captured["connector"], "aws")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
# 连接器 / 业务出口注册表
# --------------------------------------------------------------------------- #
class TestRegistries(unittest.TestCase):
    """注册表：连接器与业务出口都是插件式的。"""

    def test_connectors_registered(self):
        from costhub.connectors import list_connectors

        names = list_connectors()
        for expected in ("aliyun_bailian", "deepseek", "openai", "aws", "stripe", "saas"):
            self.assertIn(expected, names)

    def test_integrations_registered(self):
        from costhub.integrations import list_integrations

        names = list_integrations()
        for expected in ("personal", "enterprise", "excel", "api", "analytics"):
            self.assertIn(expected, names)

    def test_unknown_connector_raises(self):
        from costhub.core.errors import ConnectorError
        from costhub.connectors import create_connector

        with self.assertRaises(ConnectorError):
            create_connector("__nope__", account="prod")


# --------------------------------------------------------------------------- #
# 粒度回退：库里只有 MONTH 行时按天查询
# --------------------------------------------------------------------------- #
class TestMonthOnlyFallback(HubTestCase):
    """F3：只有月粒度数据时按天查，必须显式回退并说明实际行粒度。"""

    def setUp(self):
        super().setUp()
        self.import_raw(
            [
                make_raw(
                    transaction_id="m-1", occurred_at="2026-01-01",
                    granularity="MONTH", amount=10.0,
                ),
                make_raw(
                    transaction_id="m-2", occurred_at="2026-02-01",
                    granularity="MONTH", amount=20.0,
                ),
            ]
        )

    def test_summary_falls_back_to_month_rows(self):
        summary = self.hub.summary(granularity="DAY")
        self.assertEqual(summary["granularity"], "MONTH->DAY")
        self.assertEqual(summary["granularity_rows"], "MONTH")
        self.assertEqual(summary["count"], 2)
        self.assertAlmostEqual(summary["total_amount_base"], 30.0, places=6)

    def test_series_matches_total(self):
        summary = self.hub.summary(granularity="DAY")
        series = self.hub.by_period(granularity="DAY")
        self.assertAlmostEqual(
            sum(s["amount_base"] for s in series),
            summary["total_amount_base"],
            places=6,
        )
        self.assertEqual(sum(s["count"] for s in series), summary["count"])

    def test_records_follow_the_same_granularity(self):
        summary = self.hub.summary(granularity="DAY")
        self.assertEqual(
            self.hub.count_records(granularity="MONTH"), summary["count"]
        )
        self.assertEqual(len(self.hub.records()), 2)

# --------------------------------------------------------------------------- #
# 数据库初始化：空库建表
# --------------------------------------------------------------------------- #
class TestSchemaInit(unittest.TestCase):
    """空库直接建出完整表结构；旧库打开时按 ``COLUMN_UPGRADES`` 补齐新增列。"""

    def setUp(self):
        from costhub.hub import db as hub_db

        self.hub_db = hub_db
        self.tmp = tempfile.mkdtemp(prefix="costhub-schema-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_empty_database_has_expected_tables(self):
        conn = self.hub_db.open_db(os.path.join(self.tmp, "empty.db"))
        try:
            names = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        finally:
            conn.close()
        for table in (
            "expenses",
            "collect_runs",
            "bill_archives",
            "anomalies",
            "reconciliations",
        ):
            self.assertIn(table, names)

    def test_reopening_existing_database_is_idempotent(self):
        path = os.path.join(self.tmp, "twice.db")
        self.hub_db.open_db(path).close()
        conn = self.hub_db.open_db(path)
        try:
            count = conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_old_database_gets_archive_granularity_column_and_index(self):
        """旧库（bill_archives 无 granularity、旧唯一索引）必须能直接打开。"""
        path = os.path.join(self.tmp, "old.db")
        conn = self.hub_db.connect(path)
        try:
            conn.executescript(
                "CREATE TABLE bill_archives ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " source TEXT NOT NULL, account TEXT NOT NULL DEFAULT '',"
                " period TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'raw',"
                " file_path TEXT NOT NULL, sha256 TEXT NOT NULL DEFAULT '',"
                " record_count INTEGER NOT NULL DEFAULT 0, amount_base REAL,"
                " currency TEXT NOT NULL DEFAULT '',"
                " created_at TEXT NOT NULL DEFAULT '');"
                "CREATE UNIQUE INDEX idx_archive_key"
                " ON bill_archives(source, account, period, kind);"
                "INSERT INTO bill_archives (source, account, period, kind, file_path)"
                " VALUES ('aliyun_bailian', 'prod', '2026-12-01', 'raw', '/tmp/x.json');"
            )
            conn.commit()
        finally:
            conn.close()

        for _ in range(2):  # 重复迁移必须幂等
            conn = self.hub_db.open_db(path)
            try:
                columns = {
                    str(row[1])
                    for row in conn.execute("PRAGMA table_info(bill_archives)")
                }
                index_sql = conn.execute(
                    "SELECT sql FROM sqlite_master"
                    " WHERE type='index' AND name='idx_archive_key'"
                ).fetchone()[0]
                kept = conn.execute("SELECT COUNT(*) FROM bill_archives").fetchone()[0]
            finally:
                conn.close()
            self.assertIn("granularity", columns)
            self.assertIn("granularity", index_sql)
            self.assertEqual(kept, 1)


# --------------------------------------------------------------------------- #
# 旧表迁移：bailian_cost 时代的 cost_records -> expenses
# --------------------------------------------------------------------------- #
class TestLegacyTableMigration(unittest.TestCase):
    """``migrate`` 命令把老 ``cost_records`` 表搬进 ``expenses``。"""

    LEGACY_DDL = """
        CREATE TABLE cost_records (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            source        TEXT,
            account       TEXT,
            date          TEXT,
            granularity   TEXT,
            dimension     TEXT,
            group_key     TEXT,
            group_name    TEXT,
            amount        REAL,
            pretax_amount REAL,
            tax_amount    REAL,
            currency      TEXT
        )
    """

    def setUp(self):
        from costhub.hub import db as hub_db

        self.hub_db = hub_db
        self.tmp = tempfile.mkdtemp(prefix="costhub-legacy-")
        self.path = os.path.join(self.tmp, "legacy.db")
        self.conn = self.hub_db.connect(self.path)
        self.conn.execute(self.LEGACY_DDL)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _insert(self, **kwargs):
        cols = (
            "source", "account", "date", "granularity", "dimension",
            "group_key", "group_name", "amount", "pretax_amount",
            "tax_amount", "currency",
        )
        values = [kwargs.get(c) for c in cols]
        placeholders = ",".join("?" for _ in cols)
        self.conn.execute(
            "INSERT INTO cost_records ({}) VALUES ({})".format(
                ",".join(cols), placeholders
            ),
            values,
        )
        self.conn.commit()

    def test_total_dimension_maps_to_total_record_type(self):
        self._insert(
            source="modelstudio", account="acc-1", date="2026-03-05",
            granularity="DAY", dimension="TOTAL", group_key="k1",
            group_name="qwen-max 调用", amount=12.5, pretax_amount=12.5,
            tax_amount=0.0, currency="CNY",
        )
        stats = self.hub_db.migrate_legacy(self.conn)
        self.assertEqual(stats["migrated"], 1)
        row = self.conn.execute(
            "SELECT record_type, source, amount, amount_base, base_currency,"
            " exchange_rate, flags FROM expenses"
        ).fetchone()
        self.assertEqual(row["record_type"], "total")
        # 老连接器名归一成现行名
        self.assertEqual(row["source"], "aliyun_bailian")
        self.assertAlmostEqual(row["amount"], 12.5)
        self.assertAlmostEqual(row["amount_base"], 12.5)
        self.assertEqual(row["base_currency"], "CNY")
        self.assertAlmostEqual(row["exchange_rate"], 1.0)

    def test_detail_dimension_maps_to_detail_record_type(self):
        self._insert(
            source="aliyun_bailian", account="acc-1", date="2026-03-05",
            granularity="DAY", dimension="model", group_key="k2",
            group_name="qwen-max 调用", amount=3.0, pretax_amount=3.0,
            tax_amount=0.0, currency="CNY",
        )
        self.hub_db.migrate_legacy(self.conn)
        row = self.conn.execute(
            "SELECT record_type FROM expenses"
        ).fetchone()
        self.assertEqual(row["record_type"], "detail")

    def test_foreign_currency_is_converted_to_base_currency(self):
        self._insert(
            source="modelstudio", account="acc-2", date="2026-03-06",
            granularity="DAY", dimension="model", group_key="k3",
            group_name="gpt-4o 调用", amount=2.0, pretax_amount=2.0,
            tax_amount=0.0, currency="USD",
        )
        self.hub_db.migrate_legacy(self.conn, base_currency="CNY")
        row = self.conn.execute(
            "SELECT amount, amount_base, base_currency, exchange_rate FROM expenses"
        ).fetchone()
        self.assertAlmostEqual(row["amount"], 2.0)
        self.assertAlmostEqual(row["amount_base"], 2.0 * DEFAULT_RATES_TO_CNY["USD"])
        self.assertEqual(row["base_currency"], "CNY")
        self.assertAlmostEqual(row["exchange_rate"], DEFAULT_RATES_TO_CNY["USD"])

    def test_migration_is_idempotent(self):
        self._insert(
            source="modelstudio", account="acc-3", date="2026-03-07",
            granularity="DAY", dimension="model", group_key="k4",
            group_name="qwen-plus 调用", amount=1.0, pretax_amount=1.0,
            tax_amount=0.0, currency="CNY",
        )
        first = self.hub_db.migrate_legacy(self.conn)
        second = self.hub_db.migrate_legacy(self.conn)
        self.assertEqual(first["migrated"], 1)
        self.assertEqual(second["migrated"], 1)
        self.assertEqual(second["inserted"], 0)
        self.assertEqual(second["updated"], 1)
        count = self.conn.execute("SELECT COUNT(*) FROM expenses").fetchone()[0]
        self.assertEqual(count, 1)

    def test_no_legacy_table_is_a_noop(self):
        empty = self.hub_db.open_db(os.path.join(self.tmp, "fresh.db"))
        try:
            stats = self.hub_db.migrate_legacy(empty)
        finally:
            empty.close()
        self.assertEqual(stats["migrated"], 0)


# --------------------------------------------------------------------------- #
# 身份：合成交易号必须由业务字段稳定推导
# --------------------------------------------------------------------------- #
class TestIdentityRules(unittest.TestCase):
    """F6：合成交易号不得依赖随机数 / 时间 / 集合顺序。"""

    def setUp(self):
        self.normalizer = Normalizer()

    def test_synthesized_id_depends_on_currency_account_and_dimensions(self):
        cny = self.normalizer.normalize(make_raw(transaction_id=None, currency="CNY"))
        usd = self.normalizer.normalize(make_raw(transaction_id=None, currency="USD"))
        self.assertNotEqual(cny.transaction_id, usd.transaction_id)
        self.assertNotEqual(cny.dedup_key, usd.dedup_key)

        other_account = self.normalizer.normalize(
            make_raw(transaction_id=None, account="sub")
        )
        self.assertNotEqual(cny.transaction_id, other_account.transaction_id)

        other_dims = self.normalizer.normalize(
            make_raw(transaction_id=None, dimensions={"MAAS_TYPE": "k1"})
        )
        self.assertNotEqual(cny.transaction_id, other_dims.transaction_id)

    def test_synthesized_id_is_stable_and_ignores_dimension_order(self):
        first = self.normalizer.normalize(
            make_raw(transaction_id=None, dimensions={"A": "1", "B": "2"})
        )
        reordered = self.normalizer.normalize(
            make_raw(transaction_id=None, dimensions={"B": "2", "A": "1"})
        )
        again = self.normalizer.normalize(
            make_raw(transaction_id=None, dimensions={"A": "1", "B": "2"})
        )
        self.assertEqual(first.transaction_id, reordered.transaction_id)
        self.assertEqual(first.dedup_key, reordered.dedup_key)
        self.assertEqual(first.transaction_id, again.transaction_id)

    def test_synthesized_id_is_flagged(self):
        expense = self.normalizer.normalize(make_raw(transaction_id=None))
        self.assertIn("transaction_id_synthesized", expense.flags)
        self.assertTrue(expense.transaction_id.startswith("aliyun_bailian-"))


class TestBailianRawRecords(unittest.TestCase):
    """F7：百炼趋势的合计行 / 明细行，以及缺日期的可定位告警。"""

    @staticmethod
    def _records(percentage=None, period=None):
        from costhub.connectors.aliyun_bailian import AliyunBailianConnector

        period_data = {"date": "2026-12-01", "period": "20261201",
                        "amount": 10.0, "currency": "CNY"}
        if period is not None:
            period_data = period
        detail = {"key": "k1", "name": "N", "amount": 10.0}
        if percentage is not None:
            detail["percentage"] = percentage
        if "date" in period_data:
            period_data["details"] = [detail]
        return AliyunBailianConnector.to_raw_records(
            {"resultByTime": [period_data]}, "MAAS_TYPE", "DAY"
        )

    def test_total_and_detail_rows(self):
        raws = self._records(percentage=0.5)
        self.assertEqual(len(raws), 2)
        total, detail = raws
        self.assertEqual(total.record_type, RECORD_TYPE_TOTAL)
        self.assertEqual(total.item, "合计")
        self.assertEqual(total.dimensions, {"PERIOD_TOTAL": "TOTAL"})
        self.assertEqual(detail.record_type, RECORD_TYPE_DETAIL)
        self.assertEqual(detail.dimensions, {"MAAS_TYPE": "k1"})
        self.assertEqual(detail.raw.get("percentage"), 0.5)
        self.assertEqual(detail.raw.get("source"), "trend")

    def test_percentage_is_not_part_of_identity(self):
        normalizer = Normalizer()
        first = normalizer.normalize(self._records(percentage=0.3)[1])
        second = normalizer.normalize(self._records(percentage=0.7)[1])
        self.assertEqual(first.dedup_key, second.dedup_key)
        self.assertNotIn("percentage", first.dimensions)
        self.assertNotIn("percentage", second.dimensions)

    def test_missing_date_is_skipped_with_warning(self):
        from costhub.connectors.aliyun_bailian import AliyunBailianConnector

        warnings = []
        raws = AliyunBailianConnector.to_raw_records(
            {"resultByTime": [{"period": "20261201"}]}, "MAAS_TYPE", "DAY",
            warnings=warnings,
        )
        self.assertEqual(raws, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("百炼趋势第 1 个周期缺少日期", warnings[0])
        self.assertIn("已跳过", warnings[0])


class TestSaaSConnectorUnits(unittest.TestCase):
    """F5 / F12：SaaS 固定订阅与坏行告警。"""

    def test_fixed_cost_transaction_id_contains_account(self):
        from costhub.connectors.saas import parse_fixed_cost

        records = parse_fixed_cost(
            "2026-12-01", "2026-12-31", 10.0, "Notion", account="prod"
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].transaction_id, "saas-notion-prod-fixed-2026-12")

        default = parse_fixed_cost("2026-12-01", "2026-12-31", 10.0, "Notion")
        self.assertEqual(
            default[0].transaction_id, "saas-notion-default-fixed-2026-12"
        )

    def test_fixed_cost_bad_range_is_reported(self):
        from costhub.connectors.saas import parse_fixed_cost

        warnings = []
        records = parse_fixed_cost(
            "bad", "2026-12-31", 10.0, "Notion", warnings=warnings
        )
        self.assertEqual(records, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("SaaS 固定订阅区间无法解析", warnings[0])
        self.assertIn("未生成记录", warnings[0])

    def test_statement_bad_rows_are_locatable(self):
        from costhub.connectors.saas import parse_statement_rows

        records, warnings = parse_statement_rows(
            [{"日期": "bad", "金额": "1"}, {"日期": "2026-12-01", "金额": "abc"}],
            source_name="bill.csv",
        )
        self.assertEqual(records, [])
        self.assertEqual(
            warnings,
            [
                "bill.csv 第 1 行: 缺少或无法解析日期，已跳过",
                "bill.csv 第 2 行: 缺少或无法解析金额（'abc'），已跳过",
            ],
        )


# --------------------------------------------------------------------------- #
# 投递：webhook 幂等 + 去重键别名
# --------------------------------------------------------------------------- #
class TestWebhookDelivery(unittest.TestCase):
    """F8：webhook 先投递再落文件，重试复用同一幂等键。"""

    def setUp(self):
        from unittest import mock

        self.mock = mock
        self.tmp = tempfile.mkdtemp(prefix="costhub-webhook-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.tmp, name)

    def _integration(self):
        from costhub.integrations import create_integration

        return create_integration(
            "enterprise",
            {
                "mode": "webhook",
                "url": "https://example.invalid/hook?token=fake-token-value",
                "path": self.path("gl.csv"),
                "journal_path": self.path("journal.json"),
                "state_path": self.path("state.json"),
            },
        )

    def test_webhook_posts_before_writing_files_with_idempotency_key(self):
        from costhub.integrations.enterprise import journal_idempotency_key

        integration = self._integration()
        expenses = [make_expense(1), make_expense(2)]
        with self.mock.patch(
            "costhub.integrations.enterprise.http_post_json", return_value=(200, "ok")
        ) as post:
            result = integration.deliver(expenses)

        self.assertTrue(result["posted"])
        self.assertEqual(result["status"], 200)
        self.assertEqual(result["url"], "https://example.invalid/hook")
        with open(result["journal_path"], encoding="utf-8") as fh:
            journal = json.load(fh)
        headers = post.call_args.kwargs["headers"]
        self.assertEqual(
            headers["Idempotency-Key"], journal_idempotency_key(journal)
        )
        self.assertTrue(os.path.exists(result["path"]))
        self.assertTrue(os.path.exists(result["state_path"]))

    def test_webhook_retry_reuses_same_idempotency_key(self):
        integration = self._integration()
        expenses = [make_expense(1), make_expense(2)]
        with self.mock.patch(
            "costhub.integrations.enterprise.http_post_json", return_value=(200, "ok")
        ) as post:
            first = integration.deliver(expenses)
            second = integration.deliver(expenses)

        self.assertEqual(first["count"], 2)
        self.assertEqual(second["count"], 0)
        self.assertEqual(second["skipped"], 2)
        self.assertEqual(second["total"], 2)
        keys = [
            call.kwargs["headers"]["Idempotency-Key"]
            for call in post.call_args_list
        ]
        self.assertEqual(keys[0], keys[1])

    def test_failed_webhook_leaves_no_local_state(self):
        integration = self._integration()
        with self.mock.patch(
            "costhub.integrations.enterprise.http_post_json",
            side_effect=IntegrationError("boom"),
        ):
            with self.assertRaises(IntegrationError):
                integration.deliver([make_expense(1)])
        self.assertFalse(os.path.exists(self.path("gl.csv")))
        self.assertFalse(os.path.exists(self.path("journal.json")))
        self.assertFalse(os.path.exists(self.path("state.json")))

    def test_journal_idempotency_key_ignores_key_order(self):
        from costhub.integrations.enterprise import journal_idempotency_key

        self.assertEqual(
            journal_idempotency_key([{"a": 1, "b": 2}]),
            journal_idempotency_key([{"b": 2, "a": 1}]),
        )



# --------------------------------------------------------------------------- #
# 告警与失败：坏行要可定位，失败不能当成「零成本」
# --------------------------------------------------------------------------- #
class TestWarningsAndFailures(unittest.TestCase):
    """F4 / F12：跳过、告警、归档失败都要落到结果里。"""

    def test_normalizer_skips_bad_row_with_locator(self):
        warnings = []
        expenses = Normalizer().normalize_many(
            [make_raw(transaction_id="ok-1"), make_raw(currency="ZZZ")],
            warnings=warnings,
        )
        self.assertEqual(len(expenses), 1)
        self.assertEqual(len(warnings), 1)
        self.assertIn("标准化第 2 条记录", warnings[0])
        self.assertIn("connector=aliyun_bailian", warnings[0])
        self.assertIn("account=prod", warnings[0])
        self.assertIn("occurred_at=2026-12-01", warnings[0])
        self.assertIn("不支持的币种 ZZZ", warnings[0])

    def test_hub_surfaces_connector_warnings(self):
        class FakeConnector:
            name = "aliyun_bailian"
            account = "prod"

            @property
            def warnings(self):
                return ["第 3 行: 字段缺失，已跳过"]

            def collect(self, start, end, granularity="DAY", dimensions=None):
                return [make_raw(transaction_id="c-1")]

        tmp = tempfile.mkdtemp(prefix="costhub-warn-")
        try:
            hub = ExpenseHub(
                db_path=os.path.join(tmp, "c.db"),
                config={"archive_dir": os.path.join(tmp, "archive")},
            )
            try:
                result = hub.collect(
                    FakeConnector(),
                    account="prod",
                    start="2026-12-01",
                    end="2026-12-01",
                    archive=False,
                )
            finally:
                hub.close()
            self.assertTrue(any("第 3 行" in w for w in result.warnings))
            self.assertEqual(result.inserted, 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_bad_row_becomes_warning_not_silent_drop(self):
        class FakeConnector:
            name = "aliyun_bailian"
            account = "prod"
            warnings = []

            def collect(self, start, end, granularity="DAY", dimensions=None):
                return [make_raw(currency="ZZZ")]

        tmp = tempfile.mkdtemp(prefix="costhub-warn-")
        try:
            hub = ExpenseHub(
                db_path=os.path.join(tmp, "c.db"),
                config={"archive_dir": os.path.join(tmp, "archive")},
            )
            try:
                result = hub.collect(
                    FakeConnector(),
                    account="prod",
                    start="2026-12-01",
                    end="2026-12-01",
                    archive=False,
                )
            finally:
                hub.close()
            self.assertTrue(
                any("标准化第 1 条记录" in w for w in result.warnings)
            )
            self.assertEqual(result.inserted, 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_archive_failure_is_reported_as_error(self):
        tmp = tempfile.mkdtemp(prefix="costhub-arch-")
        try:
            not_a_dir = os.path.join(tmp, "not_a_dir")
            with open(not_a_dir, "w", encoding="utf-8") as fh:
                fh.write("x")
            hub = ExpenseHub(
                db_path=os.path.join(tmp, "c.db"),
                config={"archive_dir": not_a_dir},
            )
            try:
                result = hub.import_records(
                    [make_raw(transaction_id="arch-fail", amount=1.0)],
                    source="aliyun_bailian",
                    account="prod",
                    archive=True,
                )
            finally:
                hub.close()
            self.assertEqual(result.inserted, 1)
            self.assertEqual(result.archives, 0)
            self.assertTrue(any("归档失败" in e for e in result.errors))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
# 异常链：失败必须能追到根因
# --------------------------------------------------------------------------- #
class TestExceptionCauses(unittest.TestCase):
    """F13：异常要么带 __cause__，要么明确是「没有底层原因」。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-cause-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, name, text):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def test_accounts_file_parse_error_keeps_cause(self):
        from costhub.accounts import AccountError, load_accounts_file

        path = self._write("accounts.json", "{not json")
        with self.assertRaises(AccountError) as ctx:
            load_accounts_file(path)
        self.assertIsInstance(ctx.exception.__cause__, json.JSONDecodeError)

    def test_config_parse_error_keeps_cause(self):
        path = self._write("config.json", "{not json")
        with self.assertRaises(ValueError) as ctx:
            Config.load(path)
        self.assertIsInstance(ctx.exception.__cause__, json.JSONDecodeError)

    def test_unknown_connector_keeps_cause(self):
        from costhub.connectors import get_connector_class
        from costhub.core.errors import ConnectorError

        with self.assertRaises(ConnectorError) as ctx:
            get_connector_class("__nope__")
        self.assertIsInstance(ctx.exception.__cause__, KeyError)

    def test_unknown_integration_keeps_cause(self):
        from costhub.integrations import get_integration_class

        with self.assertRaises(IntegrationError) as ctx:
            get_integration_class("__nope__")
        self.assertIsInstance(ctx.exception.__cause__, KeyError)

    def test_saas_json_parse_error_keeps_cause(self):
        from costhub.connectors.saas import parse_statement_file
        from costhub.core.errors import ConnectorError

        path = self._write("bill.json", "{not json")
        with self.assertRaises(ConnectorError) as ctx:
            parse_statement_file(path)
        self.assertIsInstance(ctx.exception.__cause__, json.JSONDecodeError)

    def test_missing_saas_file_has_no_cause(self):
        from costhub.connectors.saas import parse_statement_file
        from costhub.core.errors import ConnectorError

        with self.assertRaises(ConnectorError) as ctx:
            parse_statement_file(os.path.join(self.tmp, "__missing__.csv"))
        self.assertIsNone(ctx.exception.__cause__)

    def test_http_error_keeps_cause(self):
        from unittest import mock

        from costhub.integrations.base import http_post_json

        error = urllib.error.HTTPError(
            "https://api.example.com/v1/cost?api_key=secret-value",
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"api_key":"fake-secret-value"}'),
        )
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(IntegrationError) as ctx:
                http_post_json(
                    "https://api.example.com/v1/cost?api_key=secret-value", {"a": 1}
                )
        self.assertIsInstance(ctx.exception.__cause__, urllib.error.HTTPError)

    def test_url_error_keeps_cause(self):
        from unittest import mock

        from costhub.integrations.base import http_post_json

        with mock.patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.URLError("boom"),
        ):
            with self.assertRaises(IntegrationError) as ctx:
                http_post_json(
                    "https://api.example.com/v1/cost?api_key=secret-value", {"a": 1}
                )
        self.assertIsInstance(ctx.exception.__cause__, urllib.error.URLError)


# --------------------------------------------------------------------------- #
# 脱敏
# --------------------------------------------------------------------------- #
class TestRedaction(unittest.TestCase):
    """F14：日志 / 异常 / 接口报文里不得出现凭证。"""

    def test_redact_url_removes_userinfo_query_and_fragment(self):
        from costhub.core.redact import redact_url

        url = (
            "https://" + "fakeuser:" + "synthetic-pass"
            + "@api.example.com/v1/cost?api_key=secret-value#frag"
        )
        self.assertEqual(redact_url(url), "https://api.example.com/v1/cost")

    def test_redact_text_masks_credentials(self):
        from costhub.core.redact import redact_text

        masked = redact_text("Authorization: Bearer sk-fake-token-123456")
        self.assertIn("***", masked)
        self.assertNotIn("sk-fake-token-123456", masked)
        self.assertNotIn("123456", masked)

        self.assertEqual(redact_text("api_key=ABC"), "api_key=***")
        self.assertEqual(redact_text("Bearer sk-fake-token-123456"), "Bearer ***")
        self.assertEqual(redact_text("sk-fake123456"), "***")

        payload = redact_text('{"api_key":"fake-secret-value"}')
        self.assertIn("***", payload)
        self.assertNotIn("fake-secret-value", payload)

        self.assertEqual(
            redact_text("GET https://api.example.com/v1/cost?token=fake-secret-value"),
            "GET https://api.example.com/v1/cost",
        )

    def test_http_error_message_is_redacted(self):
        from unittest import mock

        from costhub.integrations.base import http_post_json

        error = urllib.error.HTTPError(
            "https://api.example.com/v1/cost?api_key=secret-value",
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"api_key":"fake-secret-value"}'),
        )
        with mock.patch("urllib.request.urlopen", side_effect=error):
            with self.assertRaises(IntegrationError) as ctx:
                http_post_json(
                    "https://api.example.com/v1/cost?api_key=secret-value", {"a": 1}
                )
        message = str(ctx.exception)
        self.assertIn("HTTP 400", message)
        self.assertIn("api_key", message)
        self.assertIn("***", message)
        self.assertIn("https://api.example.com/v1/cost", message)
        self.assertNotIn("fake-secret-value", message)
        self.assertNotIn("secret-value", message)


# --------------------------------------------------------------------------- #
# 账号：只报「配没配」，不回显凭证
# --------------------------------------------------------------------------- #
class TestAccountsMasking(unittest.TestCase):
    """F15：账号清单与检查结果不得包含密钥片段。"""

    def setUp(self):
        self.cfg = {
            "accounts": {
                "prod": {
                    "description": "测试账号",
                    "connector": "aliyun_bailian",
                    "access_key_id": "synthetic-ak-value",
                    "access_key_secret": "synthetic-sk-value",
                }
            }
        }

    def test_check_credentials_does_not_leak_key(self):
        from costhub.accounts import check_credentials

        rows = check_credentials(self.cfg, ["prod"])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(row["ok"])
        self.assertTrue(row["ak_configured"])
        self.assertNotIn("ak_prefix", row)
        text = str(row)
        self.assertNotIn("synthetic-ak-value", text)
        self.assertNotIn("synthetic-sk-value", text)

    def test_describe_account_masks_key(self):
        from costhub.accounts import describe_account, get_account_spec

        spec = get_account_spec(self.cfg, "prod")
        text = describe_account(spec)
        self.assertIn("AK=已配置", text)
        self.assertNotIn("synthetic-ak-value", text)
        self.assertNotIn("synthetic-sk-value", text)

    def test_print_accounts_masks_key(self):
        from costhub.accounts import print_accounts

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            print_accounts(self.cfg, "accounts.json")
        text = buffer.getvalue()
        self.assertNotIn("synthetic-ak-value", text)
        self.assertNotIn("synthetic-sk-value", text)
        self.assertIn("AK: (已配置)", text)
        self.assertIn("[OK  ] prod:", text)


# --------------------------------------------------------------------------- #
# 仓库卫生 / 连接器别名 / 金额精度 / record_type 口径
# --------------------------------------------------------------------------- #
class TestRepoHygiene(unittest.TestCase):
    """F16：sidecar 投递状态不能进版本库。"""

    def test_sidecar_state_files_are_ignored(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, ".gitignore"), encoding="utf-8") as fh:
            lines = [line.strip() for line in fh]
        self.assertIn("*.state.json", lines)
        self.assertIn("*.state.json.tmp", lines)


class TestConnectorAliases(unittest.TestCase):
    """F18：旧连接器名仍要能解析。"""

    def test_modelstudio_alias_resolves(self):
        from costhub.connectors import (
            CONNECTOR_ALIASES,
            create_connector,
            get_connector_class,
            list_connectors,
        )

        self.assertEqual(CONNECTOR_ALIASES["modelstudio"], "aliyun_bailian")
        self.assertIs(
            get_connector_class("modelstudio"),
            get_connector_class("aliyun_bailian"),
        )
        self.assertEqual(
            create_connector("modelstudio", account="prod").name, "aliyun_bailian"
        )
        names = list_connectors()
        self.assertIn("aliyun_bailian", names)
        self.assertNotIn("modelstudio", names)


class TestCurrencyPrecision(unittest.TestCase):
    """F9：金额精度与币种错误提示要明确。"""

    def test_convert_honors_precision(self):
        from costhub.normalization.currency import convert

        amount, rate = convert(
            10.1234, "USD", base="CNY", rates={"USD": 7.1}, precision=2
        )
        self.assertEqual(amount, 71.88)
        self.assertEqual(rate, 7.1)

    def test_rules_use_configured_precision(self):
        rules = NormalizationRules.from_config(
            {"normalization": {"amount_precision": 2, "fx": {"rates": {"USD": 7.1}}}}
        )
        amount, rate = rules.convert(10.1234, "USD")
        self.assertEqual(amount, 71.88)
        self.assertEqual(rate, 7.1)

    def test_unknown_currency_raises_with_hint(self):
        from costhub.core.errors import NormalizationError
        from costhub.normalization.currency import get_rate

        with self.assertRaises(NormalizationError) as ctx:
            get_rate("ZZZ")
        self.assertIn("不支持的币种 ZZZ", str(ctx.exception))

    def test_missing_base_rate_raises(self):
        from costhub.core.errors import NormalizationError
        from costhub.normalization.currency import get_rate

        with self.assertRaises(NormalizationError) as ctx:
            get_rate("USD", base="ZZZ")
        self.assertIn("缺少基准币 ZZZ 的汇率", str(ctx.exception))


class TestRecordTypeArgument(unittest.TestCase):
    """F10：CLI 的 record_type=all 表示「不过滤」。"""

    def test_all_means_no_filter(self):
        from costhub.cli import _record_type_arg

        self.assertEqual(_record_type_arg(argparse.Namespace(record_type="all")), "")
        self.assertEqual(
            _record_type_arg(argparse.Namespace(record_type="detail")), "detail"
        )
        self.assertEqual(
            _record_type_arg(argparse.Namespace(record_type="total")), "total"
        )
        self.assertEqual(_record_type_arg(argparse.Namespace()), "")
        self.assertEqual(_record_type_arg(argparse.Namespace(record_type=None)), "")


class TestPhase0Fixes(unittest.TestCase):
    """Phase 0：核对配置透传、采集失败留痕、归档粒度隔离、翻页截断告警。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-phase0-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _hub(self, hub_cfg=None, name="c.db"):
        config = {"archive_dir": os.path.join(self.tmp, "archive")}
        if hub_cfg:
            config["hub"] = hub_cfg
        return ExpenseHub(db_path=os.path.join(self.tmp, name), config=config)

    def test_hub_config_drives_reconcile_tolerance(self):
        records = [
            make_raw(
                transaction_id="p0-total",
                amount=100.0,
                record_type=RECORD_TYPE_TOTAL,
            ),
            make_raw(transaction_id="p0-d1", amount=40.0),
            make_raw(transaction_id="p0-d2", amount=50.0),
        ]
        hub = self._hub(name="default.db")
        try:
            result = hub.import_records(
                records, source="aliyun_bailian", account="prod", archive=False
            )
        finally:
            hub.close()
        # 默认容差 0.01：合计 100 与明细 90 相差 10，必须判为 mismatch
        self.assertEqual(result.reconcile_mismatch, 1)

        hub = self._hub({"reconcile_tolerance": 20.0}, name="loose.db")
        try:
            result = hub.import_records(
                records, source="aliyun_bailian", account="prod", archive=False
            )
        finally:
            hub.close()
        self.assertEqual(result.reconcile_mismatch, 0)
        self.assertEqual(result.reconcile_ok, 1)

    def test_hub_config_drives_spike_detection(self):
        records = [
            make_raw(transaction_id=f"p0-spike-{i}", amount=amount)
            for i, amount in enumerate([1.0, 1.0, 1.0, 1.0, 100.0])
        ]
        hub = self._hub(
            {"spike_multiplier": 5.0, "spike_min_samples": 5}, name="spike.db"
        )
        try:
            hub.import_records(
                records, source="aliyun_bailian", account="prod", archive=False
            )
            self.assertEqual(len(hub.anomalies(kind="spike")), 1)
        finally:
            hub.close()

        # 样本数门槛调高后不再判定尖峰，说明配置真的传到了 detect()
        hub = self._hub(
            {"spike_multiplier": 5.0, "spike_min_samples": 10}, name="nosample.db"
        )
        try:
            hub.import_records(
                records, source="aliyun_bailian", account="prod", archive=False
            )
            self.assertEqual(hub.anomalies(kind="spike"), [])
        finally:
            hub.close()

    def test_collect_failure_writes_error_run_without_secrets(self):
        secret = "sk-phase0-should-not-leak"

        class BrokenConnector:
            name = "aliyun_bailian"
            account = "prod"
            warnings = []

            def collect(self, start, end, granularity="DAY", dimensions=None):
                raise ConnectorError(
                    f"HTTP 500 https://api.example.com/v1/cost?api_key={secret}"
                )

        hub = self._hub()
        try:
            with self.assertRaises(ConnectorError):
                hub.collect(
                    BrokenConnector(),
                    account="prod",
                    start="2026-12-01",
                    end="2026-12-01",
                    archive=False,
                )
            rows = hub.conn.execute(
                "SELECT status, message, error, source_id FROM collect_runs"
                " WHERE status='failed'"
            ).fetchall()
        finally:
            hub.close()
        self.assertEqual(len(rows), 1)
        message = rows[0]["message"]
        self.assertEqual(rows[0]["status"], "failed")
        self.assertEqual(rows[0]["source_id"], "aliyun_bailian:prod")
        self.assertNotIn(secret, rows[0]["error"])
        # 查询串被整段丢弃（redact_url），密钥不得出现在日志里
        self.assertNotIn(secret, message)
        self.assertNotIn("api_key=", message)
        self.assertIn("https://api.example.com/v1/cost", message)

    def test_day_and_month_archives_use_separate_files(self):
        hub = self._hub()
        try:
            result = hub.import_records(
                [
                    make_raw(transaction_id="p0-day", amount=1.0, granularity="DAY"),
                    make_raw(
                        transaction_id="p0-month", amount=1.0, granularity="MONTH"
                    ),
                ],
                source="aliyun_bailian",
                account="prod",
                archive=True,
            )
            archives = hub.archives()
        finally:
            hub.close()
        self.assertEqual(result.archives, 1)
        # DAY 与 MONTH 各归档 raw + normalized，共 4 条记录、4 个文件
        self.assertEqual(len(archives), 4)
        paths = {row["file_path"] for row in archives}
        self.assertEqual(len(paths), 4)
        folder = os.path.join(self.tmp, "archive", "aliyun_bailian", "prod")
        for granularity in ("DAY", "MONTH"):
            for kind in ("raw", "normalized"):
                path = os.path.abspath(
                    os.path.join(
                        folder, f"2026-12-01.{granularity}.{kind}.json"
                    )
                )
                self.assertIn(path, paths)
                self.assertTrue(os.path.exists(path))

    def test_openai_pagination_truncation_is_warned(self):
        from costhub.connectors.openai import MAX_PAGES, OpenAIConnector

        credentials = {"credentials": {"api_key": "synthetic-openai-key"}}
        payload = {
            "data": [],
            "next_page": "https://api.openai.com/v1/organization/costs?page=next",
        }

        costs = OpenAIConnector("prod", dict(credentials, source="costs"))
        with mock.patch(
            "costhub.connectors.openai.http_get_json", return_value=payload
        ) as get:
            costs.collect("2026-12-01", "2026-12-02", "DAY")
        self.assertEqual(get.call_count, MAX_PAGES)
        self.assertTrue(any("翻页达到上限" in w for w in costs.warnings))

        usage = OpenAIConnector("prod", dict(credentials, source="usage"))
        with mock.patch(
            "costhub.connectors.openai.http_get_json", return_value=payload
        ):
            usage.collect("2026-12-01", "2026-12-02", "DAY")
        self.assertTrue(any("翻页达到上限" in w for w in usage.warnings))


if __name__ == "__main__":
    unittest.main(verbosity=2)
