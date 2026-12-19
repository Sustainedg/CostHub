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


class TestSinks(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.recs = make_records()
        upsert_records(self.conn, self.recs)
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        self.conn.close()

    def test_csv_sink(self):
        path = os.path.join(self.tmp, "out.csv")
        sink = create_sink("csv", {"type": "csv", "path": path})
        result = sink.push(self.recs)
        self.assertTrue(result["ok"])
        self.assertEqual(result["pushed"], len(self.recs))
        with open(path, encoding="utf-8-sig") as f:
            lines = f.read().strip().splitlines()
        self.assertEqual(len(lines), len(self.recs) + 1)   # 表头 + 数据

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
        from bailian_cost.api.app import create_app

        self.tmp = tempfile.mkdtemp()
        cfg = Config.load("__no_such_config__.json")
        cfg.data["db_path"] = os.path.join(self.tmp, "test.db")
        cfg.data["sinks"] = {"csv": {"type": "csv", "path": os.path.join(self.tmp, "s.csv")}}
        self.app = create_app(cfg)
        self.client = TestClient(self.app)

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
        self.assertEqual(body["total"], 6)
        self.assertEqual(len(body["items"]), 2)

    def test_export_csv(self):
        r = self.client.get("/api/export", params={"format": "csv"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/csv", r.headers["content-type"])
        self.assertEqual(len(r.text.strip().splitlines()), 7)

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
        self.assertEqual(body["pushed"], 2)

    def test_push_with_explicit_dimension(self):
        r = self.client.post("/api/push", json={"sink": "csv", "dimension": "MAAS_TYPE"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["pushed"], 4)   # 2 天 × 2 个 MAAS_TYPE 分组

    def test_push_unknown_sink(self):
        r = self.client.post("/api/push", json={"sink": "nope"})
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
