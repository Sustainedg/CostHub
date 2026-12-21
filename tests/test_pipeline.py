# -*- coding: utf-8 -*-
"""端到端测试：入库幂等 -> 聚合 -> 导出 -> 记账输出端 -> HTTP API。

运行：
    python -m unittest discover -s tests -v
或：
    python -m pytest tests -q
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bailian_cost.accounting import create_sink  # noqa: E402
from bailian_cost.collectors.modelstudio import ModelStudioCollector, split_span  # noqa: E402
from bailian_cost.config import Config  # noqa: E402
from bailian_cost.db import connect, count_records, upsert_records  # noqa: E402
from bailian_cost.models import CostRecord  # noqa: E402
from bailian_cost.services import query as query_service  # noqa: E402


def _parse(s: str):
    from datetime import datetime

    return datetime.strptime(s, "%Y-%m-%d").date()


def make_records(account="prod", granularity="DAY"):
    """造一份典型的两账号、两维度、两天数据。"""
    recs = []
    for day, total in (("2026-12-01", 10.0), ("2026-12-02", 20.0)):
        recs.append(
            CostRecord(
                source="modelstudio", account=account, date=day,
                granularity=granularity, dimension="TOTAL", group_key="TOTAL",
                group_name="合计", amount=total, pretax_amount=total - 1,
                tax_amount=1.0, currency="CNY",
            )
        )
        # MAAS_TYPE 拆解：inference 60% / training 40%
        recs.append(
            CostRecord(
                source="modelstudio", account=account, date=day,
                granularity=granularity, dimension="MAAS_TYPE", group_key="inference",
                group_name="模型调用", amount=total * 0.6, pretax_amount=total * 0.6 - 0.6,
                tax_amount=0.6, currency="CNY",
            )
        )
        recs.append(
            CostRecord(
                source="modelstudio", account=account, date=day,
                granularity=granularity, dimension="MAAS_TYPE", group_key="training",
                group_name="模型训练", amount=total * 0.4, pretax_amount=total * 0.4 - 0.4,
                tax_amount=0.4, currency="CNY",
            )
        )
    return recs


class TestStorage(unittest.TestCase):
    def test_upsert_is_idempotent(self):
        conn = connect(":memory:")
        recs = make_records()
        n1 = upsert_records(conn, recs)
        n2 = upsert_records(conn, recs)   # 重跑同一批
        self.assertEqual(count_records(conn), n1)
        self.assertEqual(n1, n2)
        conn.close()

    def test_upsert_updates_amount(self):
        """出账延迟导致的金额修正应该覆盖而不是新增。"""
        conn = connect(":memory:")
        upsert_records(conn, make_records())
        fixed = make_records()
        for r in fixed:
            if r.dimension == "TOTAL" and r.date == "2026-12-01":
                r.amount = 11.0
        upsert_records(conn, fixed)
        data = query_service.records(conn, dimension="TOTAL")
        amounts = sorted(i["amount"] for i in data["items"])
        self.assertEqual(amounts, [11.0, 20.0])
        conn.close()


class TestSummary(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        upsert_records(self.conn, make_records("prod"))
        upsert_records(self.conn, make_records("sub"))

    def tearDown(self):
        self.conn.close()

    def test_day_summary_total(self):
        s = query_service.summary(self.conn, granularity="DAY")
        # 两账号 × 两天 × 10/20 = 60
        self.assertAlmostEqual(s["total"]["amount"], 60.0, places=6)
        self.assertEqual(s["currency"], "CNY")

    def test_by_account(self):
        s = query_service.summary(self.conn, granularity="DAY")
        accounts = {a["account"]: a["amount"] for a in s["by_account"]}
        self.assertEqual(accounts, {"prod": 30.0, "sub": 30.0})

    def test_by_dimension_not_double_counted(self):
        s = query_service.summary(self.conn, granularity="DAY")
        dims = {d["dimension"] for d in s["by_dimension"]}
        self.assertIn("MAAS_TYPE", dims)
        # TOTAL 不应该和维度明细重复出现（总额只算一次）
        maas = [d for d in s["by_dimension"] if d["dimension"] == "MAAS_TYPE"]
        self.assertAlmostEqual(sum(d["amount"] for d in maas), 60.0, places=6)

    def test_account_filter(self):
        s = query_service.summary(self.conn, granularity="DAY", account="prod")
        self.assertAlmostEqual(s["total"]["amount"], 30.0, places=6)

    def test_month_rollup_prefers_day_rows(self):
        s = query_service.summary(self.conn, granularity="MONTH")
        self.assertEqual(len(s["series"]), 1)
        self.assertEqual(s["series"][0]["date"], "2026-12-01")
        self.assertAlmostEqual(s["series"][0]["amount"], 60.0, places=6)

    def test_month_fallback_to_month_rows(self):
        """没有 DAY 记录时，用 MONTH 记录。"""
        conn = connect(":memory:")
        upsert_records(conn, make_records("prod", granularity="MONTH"))
        s = query_service.summary(conn, granularity="MONTH")
        self.assertEqual(len(s["series"]), 2)   # 两天各自是 DAY 粒度… 见下
        conn.close()

    def test_series_dates(self):
        s = query_service.summary(self.conn, granularity="DAY")
        self.assertEqual([x["date"] for x in s["series"]], ["2026-12-01", "2026-12-02"])


class TestNormalize(unittest.TestCase):
    def test_normalize_emits_total_and_details(self):
        data = {
            "resultByTime": [
                {
                    "period": "20261201",
                    "date": "2026-12-01",
                    "amount": 12.0,
                    "pretaxAmount": 10.0,
                    "taxAmount": 2.0,
                    "currency": "CNY",
                    "details": [
                        {"key": "inference", "name": "模型调用", "amount": 7.0,
                         "pretaxAmount": 6.0, "taxAmount": 1.0, "percentage": 58.33},
                        {"key": "training", "name": "模型训练", "amount": 5.0,
                         "pretaxAmount": 4.0, "taxAmount": 1.0, "percentage": 41.67},
                    ],
                }
            ]
        }
        recs = ModelStudioCollector._normalize(data, "MAAS_TYPE", "DAY")
        self.assertEqual(len(recs), 3)
        total = [r for r in recs if r.dimension == "TOTAL"]
        self.assertEqual(len(total), 1)
        self.assertAlmostEqual(total[0].amount, 12.0)
        details = [r for r in recs if r.dimension == "MAAS_TYPE"]
        self.assertEqual(len(details), 2)
        self.assertAlmostEqual(sum(r.amount for r in details), 12.0)

    def test_split_span_days(self):
        chunks = split_span("2026-12-01", "2026-12-19", "DAY", max_days=7)
        self.assertEqual(chunks[0], ("2026-12-01", "2026-12-07"))
        self.assertEqual(chunks[1], ("2026-12-08", "2026-12-14"))
        self.assertEqual(chunks[-1], ("2026-12-15", "2026-12-19"))
        # 单段不超过 max_days
        for a, b in chunks:
            d = (_parse(b) - _parse(a)).days + 1
            self.assertLessEqual(d, 7)

    def test_split_span_months(self):
        chunks = split_span("2026-01-01", "2026-12-31", "MONTH", max_months=6)
        self.assertEqual(chunks[0], ("2026-01-01", "2026-06-30"))
        self.assertEqual(chunks[1], ("2026-07-01", "2026-12-31"))

    def test_period_bound_format(self):
        """MONTH 粒度必须发 yyyy-MM，DAY 粒度必须发 yyyy-MM-dd。

        线上曾因月粒度传 '2026-12-01' 报 Telemetry.InvalidParams。
        """
        from bailian_cost.collectors.modelstudio import _to_period_bound

        self.assertEqual(_to_period_bound("2026-12-01", "MONTH", False), "2026-12")
        self.assertEqual(_to_period_bound("2026-12-31", "MONTH", True), "2026-12")
        # 半月区间也按整月对齐
        self.assertEqual(_to_period_bound("2026-02-10", "MONTH", False), "2026-02")
        self.assertEqual(_to_period_bound("2026-02-11", "MONTH", True), "2026-02")
        self.assertEqual(_to_period_bound("2026-12-01", "DAY", False), "2026-12-01")
        self.assertEqual(_to_period_bound("2026-12-31", "DAY", True), "2026-12-31")

    def test_get_reads_sdk_snake_case(self):
        """SDK 模型属性是 snake_case，取值要兼容 camelCase 写法。

        线上曾因按 resultByTime 取不到 result_by_time，导致全部读成 None。
        """
        from bailian_cost.collectors.modelstudio import _get

        class FakeSdkBody:
            cost_totals = {"amount": "1.50"}
            result_by_time = [{"period": "202612"}]

        body = FakeSdkBody()
        self.assertEqual(_get(body, "costTotals"), {"amount": "1.50"})
        self.assertEqual(_get(body, "resultByTime"), [{"period": "202612"}])
        self.assertEqual(_get(body, "cost_totals"), {"amount": "1.50"})
        # dict 形态与缺失字段
        self.assertEqual(_get({"resultByTime": [1]}, "resultByTime"), [1])
        self.assertEqual(_get({"result_by_time": [2]}, "resultByTime"), [2])
        self.assertIsNone(_get(body, "nope"))

    def test_snake_conversion_handles_acronyms(self):
        """camelCase -> snake_case 要能正确拆开连续大写缩写。"""
        from bailian_cost.collectors.modelstudio import _snake

        self.assertEqual(_snake("costTotals"), "cost_totals")
        self.assertEqual(_snake("resultByTime"), "result_by_time")
        self.assertEqual(_snake("APIKeyID"), "api_key_id")
        self.assertEqual(_snake("usage"), "usage")


class TestKeyDetailDimension(unittest.TestCase):
    """复合维度 API_KEY_DETAIL：Key × 业务类型 × 基础模型（明细维度，不动口径）。"""

    def test_normalize_dimensions_merges_legacy_triple(self):
        """旧配置的三维度同时出现时合并成复合维度，避免明细对不上。"""
        from bailian_cost.models import KEY_DETAIL_DIMENSION, normalize_dimensions

        out = normalize_dimensions(["MAAS_TYPE", "BASE_MODEL", "API_KEY_ID"])
        self.assertIn(KEY_DETAIL_DIMENSION, out)
        self.assertNotIn("MAAS_TYPE", out)
        self.assertNotIn("BASE_MODEL", out)
        self.assertNotIn("API_KEY_ID", out)

    def test_normalize_dimensions_keeps_single_dimensions(self):
        """单维度 / 其它维度组合不动。"""
        from bailian_cost.models import normalize_dimensions

        self.assertEqual(normalize_dimensions(["MAAS_TYPE"]), ["MAAS_TYPE"])
        self.assertEqual(
            normalize_dimensions(["MAAS_TYPE", "FEE_TYPE"]),
            ["MAAS_TYPE", "FEE_TYPE"],
        )
        self.assertEqual(normalize_dimensions(None), [])

    def test_key_detail_drill_down(self):
        """下钻产出 TOTAL 行 + Key|业务类型|基础模型 明细行。"""
        from bailian_cost.collectors.modelstudio import ModelStudioCollector

        def fake_fetch(start, end, granularity, group_by, filters=None, **kw):
            filters = filters or []
            if group_by == "API_KEY_ID":
                return {
                    "resultByTime": [{
                        "date": "2026-12-01",
                        "amount": 12.0,
                        "currency": "CNY",
                        "details": [
                            {"key": "sk-1", "name": "Key One", "amount": 12.0,
                             "pretaxAmount": 10.0, "taxAmount": 2.0},
                        ],
                    }]
                }
            if group_by == "MAAS_TYPE":
                return {
                    "resultByTime": [{
                        "date": "2026-12-01",
                        "amount": 12.0,
                        "currency": "CNY",
                        "details": [
                            {"key": "inference", "name": "模型调用", "amount": 12.0,
                             "pretaxAmount": 10.0, "taxAmount": 2.0},
                        ],
                    }]
                }
            # BASE_MODEL
            return {
                "resultByTime": [{
                    "date": "2026-12-01",
                    "amount": 12.0,
                    "currency": "CNY",
                    "details": [
                        {"key": "qwen-max", "name": "Qwen Max", "amount": 7.0,
                         "pretaxAmount": 6.0, "taxAmount": 1.0},
                        {"key": "qwen-plus", "name": "Qwen Plus", "amount": 5.0,
                         "pretaxAmount": 4.0, "taxAmount": 1.0},
                    ],
                }]
            }

        c = ModelStudioCollector("prod", {"dimension": "API_KEY_DETAIL"})
        c._fetch_trend = fake_fetch
        recs = c.collect("2026-12-01", "2026-12-01", "DAY", "API_KEY_DETAIL")

        total = [r for r in recs if r.dimension == "TOTAL"]
        self.assertEqual(len(total), 1)
        self.assertAlmostEqual(total[0].amount, 12.0)

        details = [r for r in recs if r.dimension == "API_KEY_DETAIL"]
        self.assertEqual(len(details), 2)
        keys = sorted(r.group_key for r in details)
        self.assertEqual(keys, ["sk-1|inference|qwen-max", "sk-1|inference|qwen-plus"])
        # 明细金额合计 = 总额（不重不漏）
        self.assertAlmostEqual(sum(r.amount for r in details), 12.0)
        # 展示名带上「Key · 业务类型 · 基础模型」
        self.assertIn("Key One", details[0].group_name)

    def test_key_detail_drill_budget_fallback(self):
        """请求预算用尽时停在 Key 层级落库，金额不能丢。"""
        from bailian_cost.collectors.modelstudio import ModelStudioCollector

        calls = {"n": 0}

        def fake_fetch(start, end, granularity, group_by, filters=None, **kw):
            calls["n"] += 1
            return {
                "resultByTime": [{
                    "date": "2026-12-01",
                    "amount": 5.0,
                    "currency": "CNY",
                    "details": [
                        {"key": "sk-9", "name": "Key Nine", "amount": 5.0,
                         "pretaxAmount": 4.0, "taxAmount": 1.0},
                    ],
                }]
            }

        c = ModelStudioCollector("prod", {"dimension": "API_KEY_DETAIL", "max_drill_calls": 1})
        c._fetch_trend = fake_fetch
        recs = c.collect("2026-12-01", "2026-12-01", "DAY", "API_KEY_DETAIL")

        details = [r for r in recs if r.dimension == "API_KEY_DETAIL"]
        self.assertEqual(len(details), 1)
        self.assertAlmostEqual(details[0].amount, 5.0)
        # 只停在 Key 层级：后两层留空
        self.assertEqual(details[0].group_key, "sk-9||")
        self.assertEqual(calls["n"], 1)

    def test_key_detail_reconciles_topn_truncation(self):
        """TopN 截断导致明细之和 < 顶层合计时，补一条「未拆分金额」，不丢钱。

        线上背景：topNum 最多 20，超出合并成 DIMENSION_GROUP_OTHERS_VALUE；
        若下钻某层只返回部分分组，明细求和会比合计少。
        """
        from bailian_cost.collectors.modelstudio import ModelStudioCollector

        def fake_fetch(start, end, granularity, group_by, filters=None, **kw):
            if group_by == "API_KEY_ID":
                # 顶层合计 10，但 Key 明细只给了 8（模拟截断）
                return {
                    "resultByTime": [{
                        "date": "2026-12-01",
                        "amount": 10.0,
                        "currency": "CNY",
                        "details": [
                            {"key": "sk-1", "name": "Key One", "amount": 8.0},
                        ],
                    }]
                }
            if group_by == "MAAS_TYPE":
                return {
                    "resultByTime": [{
                        "date": "2026-12-01", "amount": 8.0, "currency": "CNY",
                        "details": [{"key": "inference", "name": "模型调用",
                                     "amount": 8.0}],
                    }]
                }
            return {
                "resultByTime": [{
                    "date": "2026-12-01", "amount": 8.0, "currency": "CNY",
                    "details": [{"key": "qwen-max", "name": "Qwen Max", "amount": 8.0}],
                }]
            }

        c = ModelStudioCollector("prod", {"dimension": "API_KEY_DETAIL"})
        c._fetch_trend = fake_fetch
        recs = c.collect("2026-12-01", "2026-12-01", "DAY", "API_KEY_DETAIL")

        details = [r for r in recs if r.dimension == "API_KEY_DETAIL"]
        self.assertAlmostEqual(sum(r.amount for r in details), 10.0, places=6)
        gap = [r for r in details if r.group_key == "||"]
        self.assertEqual(len(gap), 1)
        self.assertAlmostEqual(gap[0].amount, 2.0, places=6)

    def test_key_detail_multiple_maas_types_same_key_same_day(self):
        """同一个 Key 同一天拆出多个业务类型，任何一条都不能被覆盖丢掉。"""
        from bailian_cost.collectors.modelstudio import ModelStudioCollector

        def fake_fetch(start, end, granularity, group_by, filters=None, **kw):
            if group_by == "API_KEY_ID":
                return {
                    "resultByTime": [{
                        "date": "2026-12-01", "amount": 10.0, "currency": "CNY",
                        "details": [{"key": "sk-1", "name": "Key One", "amount": 10.0}],
                    }]
                }
            if group_by == "MAAS_TYPE":
                return {
                    "resultByTime": [{
                        "date": "2026-12-01", "amount": 10.0, "currency": "CNY",
                        "details": [
                            {"key": "inference", "name": "模型调用", "amount": 7.0},
                            {"key": "training", "name": "模型训练", "amount": 3.0},
                        ],
                    }]
                }
            # BASE_MODEL：按业务类型给不同模型
            maas = ""
            for code, values in (filters or []):
                if code == "MAAS_TYPE":
                    maas = values[0]
            model = "qwen-max" if maas == "inference" else "qwen-train"
            amount = 7.0 if maas == "inference" else 3.0
            return {
                "resultByTime": [{
                    "date": "2026-12-01", "amount": amount, "currency": "CNY",
                    "details": [{"key": model, "name": model, "amount": amount}],
                }]
            }

        c = ModelStudioCollector("prod", {"dimension": "API_KEY_DETAIL"})
        c._fetch_trend = fake_fetch
        recs = c.collect("2026-12-01", "2026-12-01", "DAY", "API_KEY_DETAIL")

        details = [r for r in recs if r.dimension == "API_KEY_DETAIL"]
        self.assertEqual(len(details), 2)
        self.assertAlmostEqual(sum(r.amount for r in details), 10.0, places=6)
        keys = sorted(r.group_key for r in details)
        self.assertEqual(
            keys, ["sk-1|inference|qwen-max", "sk-1|training|qwen-train"]
        )

    def test_collect_cleans_legacy_split_rows(self):
        """复合维度采集成功后，旧版三维度散落明细要被清掉（同 source+account）。"""
        from bailian_cost.db import connect, upsert_records
        from bailian_cost.models import CostRecord
        from bailian_cost.services import collect as collect_service

        conn = connect(":memory:")
        legacy = [
            CostRecord(source="modelstudio", account="prod", date="2026-12-01",
                       granularity="MONTH", dimension="API_KEY_ID", group_key="k1",
                       amount=1.0),
            CostRecord(source="modelstudio", account="prod", date="2026-12-01",
                       granularity="MONTH", dimension="BASE_MODEL", group_key="m1",
                       amount=1.0),
            CostRecord(source="modelstudio", account="prod", date="2026-12-01",
                       granularity="MONTH", dimension="MAAS_TYPE", group_key="inference",
                       amount=1.0),
        ]
        upsert_records(conn, legacy)

        class FakeCollector:
            def collect(self, start, end, granularity, dimension):
                return [CostRecord(source="modelstudio", account="", date="2026-12-01",
                                   granularity="MONTH", dimension="API_KEY_DETAIL",
                                   group_key="k1|inference|m1", amount=1.0)]

        orig = collect_service.create_collector
        collect_service.create_collector = lambda *a, **kw: FakeCollector()
        try:
            res = collect_service.collect_for_account(
                "prod", {"access_key_id": "x", "access_key_secret": "y"},
                conn, "2026-12-01", "2026-12-31", "MONTH", ["API_KEY_DETAIL"],
            )
        finally:
            collect_service.create_collector = orig

        self.assertEqual(res["cleaned"], 3)
        rows = conn.execute(
            "SELECT dimension FROM cost_records ORDER BY dimension"
        ).fetchall()
        self.assertEqual([r["dimension"] for r in rows], ["API_KEY_DETAIL"])
        conn.close()


class TestCredentialGuard(unittest.TestCase):
    """凭证必须来自账号配置，不允许静默回落到默认凭证链（铁律 §1.1）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.accounts_file = os.path.join(self.tmp, "accounts.json")

    def test_no_account_config_raises(self):
        """accounts.json 不存在时必须显式报错，而不是退回默认凭证链。"""
        from bailian_cost.services.collect import CollectError, resolve_targets

        with self.assertRaises(CollectError):
            resolve_targets(self.accounts_file)

    def test_empty_account_spec_raises(self):
        """账号存在但没配任何凭证方式时必须报错（不能蹭环境变量）。"""
        from bailian_cost.services.collect import CollectError, resolve_targets

        with open(self.accounts_file, "w", encoding="utf-8") as f:
            json.dump({"default": "prod", "accounts": {"prod": {}}}, f)

        # 账号本身能被解析出来
        targets = resolve_targets(self.accounts_file)
        self.assertEqual(targets[0]["name"], "prod")

        # 但采集时必须因为没凭证而失败
        from bailian_cost.db import connect
        from bailian_cost.services.collect import collect_for_account

        conn = connect(":memory:")
        try:
            with self.assertRaises(CollectError):
                collect_for_account(
                    "prod", targets[0]["spec"], conn,
                    "2026-12-01", "2026-12-02", "DAY", ["MAAS_TYPE"],
                )
        finally:
            conn.close()

    def test_env_credential_requires_explicit_ak_env(self):
        """没有显式写 ak_env 时，不得回落到 ALIBABA_CLOUD_ACCESS_KEY_ID。"""
        import bailian_accounts as accounts_mod

        env_backup = {
            k: os.environ.get(k)
            for k in ("ALIBABA_CLOUD_ACCESS_KEY_ID", "ALIBABA_CLOUD_ACCESS_KEY_SECRET")
        }
        os.environ["ALIBABA_CLOUD_ACCESS_KEY_ID"] = "{{SECRET_akid_env}}"
        os.environ["ALIBABA_CLOUD_ACCESS_KEY_SECRET"] = "{{SECRET_aksecret_env}}"
        try:
            # 账号没写 ak_env -> 不得命中环境变量
            with self.assertRaises(accounts_mod.AccountError):
                accounts_mod.resolve_credentials({"description": "无凭证方式"}, "prod")
            # 显式写了 ak_env -> 才允许读环境变量
            cred = accounts_mod.resolve_credentials(
                {"ak_env": "ALIBABA_CLOUD_ACCESS_KEY_ID",
                 "sk_env": "ALIBABA_CLOUD_ACCESS_KEY_SECRET"},
                "prod",
            )
            self.assertEqual(cred["access_key_id"], "{{SECRET_akid_env}}")
        finally:
            for k, v in env_backup.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


class TestSinks(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.recs = make_records()
        upsert_records(self.conn, self.recs)
        self.tmp = tempfile.mkdtemp()

    def test_ledger_rows_business_columns(self):
        """账本列：渠道/账号/Key/业务类型/名称/数据口径/日期/金额/税。"""
        from bailian_cost.models import LEDGER_FIELDS, ledger_rows

        rows = ledger_rows(self.recs)
        self.assertEqual(
            LEDGER_FIELDS,
            ["channel", "account", "api_key", "maas_type", "name",
             "granularity_name", "period_label", "amount", "tax_amount"],
        )
        for r in rows:
            self.assertEqual(set(r), set(LEDGER_FIELDS))
        # 明细存在时 TOTAL 不重复入账
        self.assertFalse(any(r["name"] == "合计" for r in rows))
        # 日数据必须写明是日数据，日期就是产生数据的那天
        self.assertTrue(all(r["granularity_name"] == "日数据" for r in rows))
        self.assertTrue(all("当天数据" in r["period_label"] for r in rows))

    def test_ledger_rows_month_label(self):
        """月记录挂在当月 1 号，必须标成「整月汇总、截止月底」。"""
        from bailian_cost.models import ledger_rows

        recs = make_records(granularity="MONTH")
        rows = ledger_rows(recs)
        month_rows = [r for r in rows if r["granularity_name"] == "月数据"]
        self.assertTrue(month_rows)
        for r in month_rows:
            self.assertIn("整月汇总", r["period_label"])
            self.assertIn("2026-12-31", r["period_label"])

    def test_ledger_rows_keeps_days_separate(self):
        """账本带日期列后，不同天的数据必须分开，不能再合并成一行。"""
        from bailian_cost.models import ledger_rows

        rows = ledger_rows(self.recs)
        inference = [r for r in rows if r["maas_type"] == "模型调用"]
        self.assertEqual(len(inference), 2)          # 两天各一行
        amounts = sorted(r["amount"] for r in inference)
        self.assertAlmostEqual(amounts[0], 6.0, places=6)    # 10 * 0.6
        self.assertAlmostEqual(amounts[1], 12.0, places=6)   # 20 * 0.6

    def test_ledger_rows_keeps_total_when_only_total(self):
        """整批只有 TOTAL 时不能剔除，否则推送默认口径会推 0 条。"""
        from bailian_cost.models import ledger_rows

        totals = [r for r in self.recs if r.dimension == "TOTAL"]
        rows = ledger_rows(totals)
        self.assertEqual(len(rows), 2)               # 两天各一条合计
        self.assertAlmostEqual(sum(r["amount"] for r in rows), 30.0, places=6)
        self.assertEqual(rows[0]["channel"], "阿里云")

    def tearDown(self):
        self.conn.close()

    def test_csv_sink(self):
        path = os.path.join(self.tmp, "out.csv")
        sink = create_sink("csv", {"type": "csv", "path": path})
        result = sink.push(self.recs)
        self.assertTrue(result["ok"])
        # 账本带日期列：2 天 × (inference + training) = 4 行明细，TOTAL 不重复入账。
        self.assertEqual(result["pushed"], 4)
        with open(path, encoding="utf-8-sig") as f:
            lines = f.read().strip().splitlines()
        self.assertEqual(len(lines), 5)   # 表头 + 4 行

    def test_jsonl_sink(self):
        path = os.path.join(self.tmp, "out.jsonl")
        sink = create_sink("jsonl", {"type": "jsonl", "path": path})
        sink.push(self.recs)
        with open(path, encoding="utf-8") as f:
            objs = [json.loads(line) for line in f if line.strip()]
        self.assertEqual(len(objs), len(self.recs))
        self.assertIn("amount", objs[0])

    def test_idempotency_key_stable(self):
        from bailian_cost.accounting.base import BaseSink

        k1 = BaseSink.idempotency_key(self.recs)
        k2 = BaseSink.idempotency_key(list(reversed(self.recs)))
        self.assertEqual(k1, k2)

    def test_unknown_sink_type(self):
        from bailian_cost.accounting import SinkError

        with self.assertRaises(SinkError):
            create_sink("x", {"type": "does-not-exist"})


class TestConfig(unittest.TestCase):
    def test_defaults_and_env(self):
        os.environ["BAILIAN_COST_DB_PATH"] = "data/from-env.db"
        try:
            cfg = Config.load("__no_such_config__.json")
            self.assertEqual(cfg.db_path, "data/from-env.db")
        finally:
            del os.environ["BAILIAN_COST_DB_PATH"]


class TestApi(unittest.TestCase):
    def setUp(self):
        try:
            from fastapi.testclient import TestClient
        except ImportError:  # pragma: no cover
            self.skipTest("需要 fastapi/httpx")
        from bailian_cost.api import app as app_module
        from bailian_cost.api.app import create_app

        # 登录限流计数是模块级全局状态，测试之间必须清干净，否则互相污染
        with app_module._LOGIN_LOCK:
            app_module._LOGIN_FAILS.clear()

        self.tmp = tempfile.mkdtemp()
        cfg_path = os.path.join(self.tmp, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "db_path": os.path.join(self.tmp, "test.db"),
                    "accounts_file": os.path.join(self.tmp, "accounts.json"),
                    "sinks": {"csv": {"type": "csv", "path": os.path.join(self.tmp, "s.csv")}},
                },
                f,
            )
        cfg = Config.load(cfg_path)
        self.cfg = cfg
        self.app = create_app(cfg)
        self.client = TestClient(self.app)
        # 首次初始化：创建管理员账户并自动登录（Cookie 保存在 client 上）
        r = self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "test-pass-123"},
        )
        self.assertEqual(r.status_code, 200)

        conn = connect(cfg.db_path)
        upsert_records(conn, make_records())
        conn.close()

    def test_health(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["records"], 6)

    def test_meta(self):
        r = self.client.get("/api/meta")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertIn("dimensions", body)
        self.assertIn("granularities", body)
        self.assertTrue(any(s["name"] == "csv" for s in body["sinks"]))

    def test_no_demo_account_by_default(self):
        """未配置账号时不应虚构任何演示账号，采集也要给出明确提示。"""
        body = self.client.get("/api/meta").json()
        self.assertEqual(body["accounts"], [])
        r = self.client.post("/api/collect", json={})
        self.assertEqual(r.status_code, 400)
        self.assertIn("阿里云账号", r.json()["detail"])

    def test_meta_exposes_default_granularity(self):
        """meta 要把配置里的默认采集粒度回传，前端才能对齐筛选区。"""
        body = self.client.get("/api/meta").json()
        self.assertEqual(body["default_granularity"], "DAY")

    def test_collect_uses_config_granularity_when_omitted(self):
        """采集不传 granularity 时必须用配置里的默认粒度，不能写死。

        线上背景：前端采集按钮曾写死 MONTH，导致设置里选的 DAY 完全不生效。
        """
        from bailian_cost.services import collect as collect_service

        seen = {}

        class FakeCollector:
            def collect(self, start, end, granularity, dimension):
                seen["granularity"] = granularity
                return []

        orig_create = collect_service.create_collector
        orig_resolve = collect_service.resolve_targets
        collect_service.create_collector = lambda *a, **kw: FakeCollector()
        collect_service.resolve_targets = lambda *a, **kw: [
            {"name": "prod", "spec": {"access_key_id": "x", "access_key_secret": "y"}}
        ]
        # /api/collect 会先检查账号配置是否存在（不依赖 mock），先写一个
        with open(self.cfg.accounts_file, "w", encoding="utf-8") as f:
            json.dump({"default": "prod", "accounts": {
                "prod": {"access_key_id": "x", "access_key_secret": "y"}}}, f)
        try:
            # 配置默认 DAY，请求不传 granularity
            self.client.put("/api/settings", json={"config": {"granularity": "DAY"}})
            r = self.client.post("/api/collect", json={})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(seen["granularity"], "DAY")
            self.assertEqual(r.json()["granularity"], "DAY")

            # 配置默认 MONTH，同样不传 -> 应该跟配置走
            self.client.put("/api/settings", json={"config": {"granularity": "MONTH"}})
            r = self.client.post("/api/collect", json={})
            self.assertEqual(seen["granularity"], "MONTH")

            # 显式传参优先级最高
            r = self.client.post("/api/collect", json={"granularity": "DAY"})
            self.assertEqual(seen["granularity"], "DAY")
        finally:
            collect_service.create_collector = orig_create
            collect_service.resolve_targets = orig_resolve

    def test_collect_rejects_bad_granularity(self):
        r = self.client.post("/api/collect", json={"granularity": "WEEK"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("granularity", r.json()["detail"])

    def test_summary(self):
        r = self.client.get("/api/summary", params={"granularity": "DAY"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertAlmostEqual(body["total"]["amount"], 30.0, places=6)
        self.assertEqual(len(body["series"]), 2)

    def test_records_paging(self):
        r = self.client.get("/api/records", params={"limit": 2, "offset": 0})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        # 明细默认隐藏 TOTAL 合计行：6 条里 2 条是 TOTAL，剩 4 条
        self.assertEqual(body["total"], 4)
        self.assertEqual(len(body["items"]), 2)

    def test_records_hides_zero_amount_and_total(self):
        """明细视图默认不显示零金额行与合计行，但导出/推送口径不受影响。"""
        conn = connect(self.cfg.db_path)
        upsert_records(conn, [
            CostRecord(source="modelstudio", account="prod", date="2026-12-03",
                       granularity="DAY", dimension="API_KEY_DETAIL",
                       group_key="k|inference|m", amount=0.0),
            CostRecord(source="modelstudio", account="prod", date="2026-12-03",
                       granularity="DAY", dimension="API_KEY_DETAIL",
                       group_key="k|inference|m2", amount=1.5),
        ])
        conn.close()
        body = self.client.get("/api/records", params={"limit": 100}).json()
        self.assertTrue(all(i["amount"] not in (0, 0.0, None) for i in body["items"]))
        self.assertTrue(all(i["dimension"] != "TOTAL" for i in body["items"]))
        # 显式要求时仍可看到
        body2 = self.client.get(
            "/api/records", params={"exclude_zero": False, "exclude_total": False}
        ).json()
        self.assertGreater(body2["total"], body["total"])

    def test_export_csv(self):
        r = self.client.get("/api/export", params={"format": "csv"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/csv", r.headers["content-type"])
        lines = r.text.strip().splitlines()
        # 账本是业务视角 7 列：渠道/账号/Key/业务类型/名称/金额/税
        self.assertEqual(
            lines[0].lstrip("﻿").split(","),
            ["channel", "account", "api_key", "maas_type", "name",
             "granularity_name", "period_label", "amount", "tax_amount"],
        )
        # 表头 + 4 行（2 天 × inference/training；TOTAL 与明细并存时剔除）
        self.assertEqual(len(lines), 5)

    def test_export_jsonl(self):
        r = self.client.get("/api/export", params={"format": "jsonl"})
        self.assertEqual(r.status_code, 200)
        lines = [l for l in r.text.strip().splitlines() if l]
        self.assertEqual(len(lines), 6)

    def test_push(self):
        r = self.client.post("/api/push", json={"sink": "csv"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["ok"])
        # 默认走口径维度 TOTAL，避免 TOTAL 行 + 明细行重复记账
        self.assertEqual(body["basis"]["dimension"], "TOTAL")
        self.assertEqual(body["basis"]["granularity"], "DAY")
        # 账本带日期列，两天各一行合计（总额 30）
        self.assertEqual(body["pushed"], 2)

    def test_push_with_explicit_dimension(self):
        r = self.client.post("/api/push", json={"sink": "csv", "dimension": "MAAS_TYPE"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        # 2 个 MAAS_TYPE 分组 × 2 天 -> 4 行（账本带日期列）
        self.assertEqual(body["pushed"], 4)

    def test_push_unknown_sink(self):
        r = self.client.post("/api/push", json={"sink": "nope"})
        self.assertEqual(r.status_code, 400)

    def test_auth_gate_and_login(self):
        from fastapi.testclient import TestClient

        c = TestClient(self.app)   # 新客户端：不带 Cookie
        self.assertEqual(c.get("/api/summary").status_code, 401)
        st = c.get("/api/auth/status").json()
        self.assertFalse(st["setup_required"])
        self.assertFalse(st["authenticated"])

        # 已初始化后不能再次创建管理员
        r = c.post("/api/auth/setup", json={"username": "x2", "password": "AnotherPass123"})
        self.assertEqual(r.status_code, 403)
        # 错误密码
        r = c.post("/api/auth/login", json={"username": "admin", "password": "wrongpass"})
        self.assertEqual(r.status_code, 401)
        # 正确密码
        r = c.post("/api/auth/login", json={"username": "admin", "password": "test-pass-123"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(c.get("/api/summary").status_code, 200)
        # 登出后重新需要登录
        self.assertEqual(c.post("/api/auth/logout").status_code, 200)
        self.assertEqual(c.get("/api/summary").status_code, 401)

    def test_login_rate_limit(self):
        """同一 IP+用户名连续失败超过上限后锁定（防暴力破解）。"""
        from fastapi.testclient import TestClient

        c = TestClient(self.app)
        for _ in range(5):
            r = c.post("/api/auth/login", json={"username": "admin", "password": "wrongpass"})
            self.assertEqual(r.status_code, 401)
        # 第 6 次直接被限流挡住
        r = c.post("/api/auth/login", json={"username": "admin", "password": "wrongpass"})
        self.assertEqual(r.status_code, 429)
        self.assertIn("登录失败次数过多", r.json()["detail"])

    def test_settings_config_update(self):
        r = self.client.put(
            "/api/settings",
            json={"config": {"top_num": 5, "region": "cn-hangzhou", "dimensions": ["MAAS_TYPE"]}},
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["config"]["top_num"], 5)
        self.assertEqual(body["config"]["region"], "cn-hangzhou")
        self.assertEqual(body["config"]["dimensions"], ["MAAS_TYPE"])
        # 非法值被拒绝
        r = self.client.put("/api/settings", json={"config": {"top_num": 99}})
        self.assertEqual(r.status_code, 400)

    def test_settings_merges_legacy_dimensions(self):
        """设置里提交旧版三维度时自动合并成 API_KEY_DETAIL。"""
        r = self.client.put(
            "/api/settings",
            json={"config": {"dimensions": ["MAAS_TYPE", "BASE_MODEL", "API_KEY_ID"]}},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["config"]["dimensions"], ["API_KEY_DETAIL"])

    def test_settings_account_and_sink_masking(self):
        r = self.client.post(
            "/api/settings/accounts",
            json={
                "name": "prod", "description": "生产", "credential_mode": "ak",
                "access_key_id": "AKID123456", "access_key_secret": "verysecret",
            },
        )
        self.assertEqual(r.status_code, 200)
        a = r.json()["accounts"][0]
        self.assertEqual(a["access_key_secret"], "••••••")
        self.assertTrue(a["default"])
        # 回传掩码 = 保持原值不变
        r = self.client.post(
            "/api/settings/accounts",
            json={
                "name": "prod", "credential_mode": "ak",
                "access_key_id": "••••••", "access_key_secret": "••••••",
            },
        )
        self.assertEqual(r.status_code, 200)
        with open(self.cfg.accounts_file, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["accounts"]["prod"]["access_key_secret"], "verysecret")

        # 看板表单没有「接入点」输入框，编辑账号时不能把手工写的 endpoint 抹掉
        with open(self.cfg.accounts_file, encoding="utf-8") as f:
            data = json.load(f)
        data["accounts"]["prod"]["endpoint"] = "https://modelstudio.cn-beijing.aliyuncs.com"
        with open(self.cfg.accounts_file, "w", encoding="utf-8") as f:
            json.dump(data, f)
        r = self.client.post(
            "/api/settings/accounts",
            json={"name": "prod", "credential_mode": "ak", "description": "改名了"},
        )
        self.assertEqual(r.status_code, 200)
        with open(self.cfg.accounts_file, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(
            data["accounts"]["prod"]["endpoint"],
            "https://modelstudio.cn-beijing.aliyuncs.com",
        )
        self.assertEqual(data["accounts"]["prod"]["description"], "改名了")

        r = self.client.post(
            "/api/settings/sinks",
            json={
                "name": "erp", "type": "webhook", "url": "https://example.com/hook",
                "headers": {"Authorization": "Bearer token"}, "timeout": 15,
            },
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["config"]["sinks"]["erp"]["headers"]["Authorization"], "••••••")
        r = self.client.delete("/api/settings/sinks/erp")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("erp", r.json()["config"]["sinks"])
        r = self.client.delete("/api/settings/accounts/prod")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["accounts"], [])

    def test_password_change(self):
        r = self.client.post(
            "/api/auth/password",
            json={"old_password": "test-pass-123", "new_password": "{{SECRET_jvkmnqsi}}"},
        )
        self.assertEqual(r.status_code, 200)
        from fastapi.testclient import TestClient

        c = TestClient(self.app)
        r = c.post("/api/auth/login", json={"username": "admin", "password": "test-pass-123"})
        self.assertEqual(r.status_code, 401)
        r = c.post("/api/auth/login", json={"username": "admin", "password": "{{SECRET_jvkmnqsi}}"})
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
