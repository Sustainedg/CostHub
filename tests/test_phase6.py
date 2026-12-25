# -*- coding: utf-8 -*-
"""Phase 6 端到端验收：火山引擎 + 腾讯云 + 阿里云百炼三源归集与多目标投递。

覆盖任务计划 Phase 6 验收点：
  * 模拟三源采集 → 按 vendor / account / attributes.project / DAY / MONTH 汇总与对账；
  * 通过 Phase 4 的 ``custom_tabular``（快照）与 ``custom_webhook``（追加）多目标推送；
  * 重放幂等：追加型零重复，快照型重复生成结果一致。
"""

from __future__ import annotations

import csv
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for _p in (_ROOT, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from costhub.config import Config  # noqa: E402
from costhub.connectors import aliyun_bailian as aliyun_mod  # noqa: E402
from costhub.connectors import tencent_cloud as tc_mod  # noqa: E402
from costhub.connectors import volcengine as volc_mod  # noqa: E402
from costhub.connectors.tencent_cloud import TencentCloudConnector  # noqa: E402
from costhub.connectors.volcengine import VolcengineConnector  # noqa: E402
from costhub.hub.service import ExpenseHub  # noqa: E402
from costhub.targets import save_targets_file  # noqa: E402


def _volc_payload(body):
    payload = json.loads(body)
    if payload["GroupPeriod"] == 1:
        rows = [
            {
                "BillID": "volc-d1",
                "ExpenseDate": "2026-12-01",
                "BillPeriod": "2026-12",
                "PayableAmount": "60.00",
                "Currency": "CNY",
                "BillingMode": "PostPaid",
                "ProductZh": "云服务器",
                "Product": "ECS",
                "Project": "proj-a",
                "Region": "cn-beijing",
                "InstanceID": "i-a",
            },
            {
                "BillID": "volc-d2",
                "ExpenseDate": "2026-12-01",
                "BillPeriod": "2026-12",
                "PayableAmount": "40.00",
                "Currency": "CNY",
                "BillingMode": "PostPaid",
                "ProductZh": "对象存储",
                "Product": "TOS",
                "Project": "proj-b",
                "Region": "cn-beijing",
                "InstanceID": "i-b",
            },
        ]
    else:
        rows = [
            {
                "BillID": "volc-m1",
                "ExpenseDate": "2026-12-01",
                "BillPeriod": "2026-12",
                "PayableAmount": "60.00",
                "Currency": "CNY",
                "BillingMode": "PostPaid",
                "ProductZh": "云服务器",
                "Product": "ECS",
                "Project": "proj-a",
                "Region": "cn-beijing",
                "InstanceID": "i-a",
            },
            {
                "BillID": "volc-m2",
                "ExpenseDate": "2026-12-01",
                "BillPeriod": "2026-12",
                "PayableAmount": "40.00",
                "Currency": "CNY",
                "BillingMode": "PostPaid",
                "ProductZh": "对象存储",
                "Product": "TOS",
                "Project": "proj-b",
                "Region": "cn-beijing",
                "InstanceID": "i-b",
            },
        ]
    return {"Result": {"List": rows, "Total": len(rows)}}


def _tc_payload(body):
    payload = json.loads(body)
    prefix = "m" if "Month" in payload else "d"
    rows = [
        {
            "TransactionId": f"tc-{prefix}-1",
            "BeginTime": "2026-12-01 01:00:00",
            "Cost": "25.00",
            "PayMode": "postPay",
            "ProductCodeName": "云服务器",
            "ProductCode": "cvm",
            "BusinessCode": "cvm_compute",
            "ProjectName": "proj-a",
            "Region": "ap-guangzhou",
            "ResourceId": "ins-a",
            "ActionType": "RunInstances",
        },
        {
            "TransactionId": f"tc-{prefix}-2",
            "BeginTime": "2026-12-01 02:00:00",
            "Cost": "75.00",
            "PayMode": "postPay",
            "ProductCodeName": "云数据库",
            "ProductCode": "cdb",
            "BusinessCode": "cdb_compute",
            "ProjectName": "proj-b",
            "Region": "ap-guangzhou",
            "ResourceId": "ins-b",
            "ActionType": "CreateDBInstance",
        },
    ]
    return {"Response": {"DetailSet": rows, "Total": len(rows)}}


def _aliyun_payload(*args, **kwargs):
    return {
        "resultByTime": [
            {
                "date": "2026-12-01",
                "period": "20261201",
                "amount": 100.0,
                "pretaxAmount": 100.0,
                "taxAmount": 0.0,
                "currency": "CNY",
                "details": [
                    {
                        "key": "inference",
                        "name": "推理服务",
                        "amount": 30.0,
                        "pretaxAmount": 30.0,
                        "taxAmount": 0.0,
                        "percentage": 0.3,
                    },
                    {
                        "key": "training",
                        "name": "模型训练",
                        "amount": 70.0,
                        "pretaxAmount": 70.0,
                        "taxAmount": 0.0,
                        "percentage": 0.7,
                    },
                ],
            }
        ]
    }


def _fake_volc_request(method, url, headers=None, body=None, timeout=30):
    return _volc_payload(body)


def _fake_tc_request(method, url, headers=None, body=None, timeout=30):
    return _tc_payload(body)


class _FakeWebhook:
    def __init__(self):
        self.calls = []

    def __call__(
        self, url, payload, headers=None, method="POST", timeout=30.0, context=""
    ):
        self.calls.append(
            {
                "url": url,
                "payload": payload,
                "headers": dict(headers or {}),
                "method": method,
                "timeout": timeout,
            }
        )
        return (200, "{}")


class TestPhase6EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-phase6-")
        self.db_path = self.path("costhub.db")
        self.targets_file = self.path("targets.json")
        self.config_path = self.path("config.json")
        with open(self.config_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "db_path": self.db_path,
                    "accounts_file": self.path("accounts.json"),
                    "targets_file": self.targets_file,
                    "archive_dir": self.path("archive"),
                    "plugins": {"dir": self.path("plugins"), "enabled": False},
                },
                fh,
                ensure_ascii=False,
            )
        self.cfg = Config.load(self.config_path)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.tmp, name)

    def _collect_three_sources(self):
        from costhub.connectors.aliyun_bailian import AliyunBailianConnector

        hub = ExpenseHub(db_path=self.db_path, config=self.cfg.data)
        volc = VolcengineConnector(
            "volc-prod",
            {
                "credentials": {
                    "access_key_id": "fake-volc-ak",
                    "access_key_secret": "fake-volc-sk",
                }
            },
        )
        tc = TencentCloudConnector(
            "tc-prod",
            {
                "credentials": {
                    "access_key_id": "fake-tc-ak",
                    "access_key_secret": "fake-tc-sk",
                }
            },
        )
        ali = AliyunBailianConnector(
            "ali-prod",
            {
                "credentials": {
                    "access_key_id": "fake-ali-ak",
                    "access_key_secret": "fake-ali-sk",
                }
            },
        )
        ali._client = object()
        try:
            with mock.patch.object(
                volc_mod, "request_json", side_effect=_fake_volc_request
            ), mock.patch.object(
                tc_mod, "request_json", side_effect=_fake_tc_request
            ), mock.patch.object(
                aliyun_mod, "fetch_trend", side_effect=_aliyun_payload
            ):
                for gran in ("DAY", "MONTH"):
                    hub.collect(
                        volc,
                        account="volc-prod",
                        start="2026-12-01",
                        end="2026-12-01",
                        granularity=gran,
                    )
                    hub.collect(
                        tc,
                        account="tc-prod",
                        start="2026-12-01",
                        end="2026-12-01",
                        granularity=gran,
                    )
                    hub.collect(
                        ali,
                        account="ali-prod",
                        start="2026-12-01",
                        end="2026-12-01",
                        granularity=gran,
                        dimensions=["MAAS_TYPE"],
                    )
        finally:
            hub.close()

    def test_three_source_collect_aggregate_and_reconcile(self):
        self._collect_three_sources()
        hub = ExpenseHub(db_path=self.db_path, config=self.cfg.data)
        try:
            day = hub.summary(granularity="DAY")
            self.assertEqual(day["granularity_rows"], "DAY")
            self.assertAlmostEqual(day["total_amount_base"], 300.0, places=6)
            self.assertEqual(day["count"], 6)
            self.assertEqual(
                {row["key"]: row["amount_base"] for row in day["by_vendor"]},
                {"volcengine": 100.0, "tencent_cloud": 100.0, "aliyun_bailian": 100.0},
            )
            self.assertEqual(
                {row["key"]: row["amount_base"] for row in day["by_account"]},
                {"volc-prod": 100.0, "tc-prod": 100.0, "ali-prod": 100.0},
            )

            month = hub.summary(granularity="MONTH")
            self.assertEqual(month["granularity_rows"], "MONTH")
            self.assertAlmostEqual(month["total_amount_base"], 300.0, places=6)
            self.assertEqual(month["count"], 6)
            self.assertEqual(
                {row["key"]: row["amount_base"] for row in month["by_vendor"]},
                {"volcengine": 100.0, "tencent_cloud": 100.0, "aliyun_bailian": 100.0},
            )

            expected_projects = {
                ("volcengine", "proj-a"): 60.0,
                ("volcengine", "proj-b"): 40.0,
                ("tencent_cloud", "proj-a"): 25.0,
                ("tencent_cloud", "proj-b"): 75.0,
            }
            for gran in ("DAY", "MONTH"):
                projects = {}
                records = hub.records(granularity=gran)
                self.assertEqual(len(records), 6)
                for expense in records:
                    project = (expense.attributes or {}).get("project")
                    if project:
                        key = (expense.vendor, project)
                        projects[key] = round(
                            projects.get(key, 0.0) + expense.amount_base, 6
                        )
                self.assertEqual(projects, expected_projects)

            # 百炼给出 total 行，核对必须为 ok；DAY / MONTH 各自对账。
            recon = hub.reconciliations(limit=100)
            ok_buckets = {
                (row["account"], row["granularity"])
                for row in recon
                if row["account"] == "ali-prod" and row["status"] == "ok"
            }
            self.assertEqual(ok_buckets, {("ali-prod", "DAY"), ("ali-prod", "MONTH")})
        finally:
            hub.close()

    def test_multi_target_push_and_replay_idempotency(self):
        from costhub.jobs import run_push_target

        self._collect_three_sources()
        save_targets_file(
            self.targets_file,
            {
                "targets": {
                    "monthly_csv": {
                        "name": "月度凭证表",
                        "integration": "custom_tabular",
                        "enabled": True,
                        "scope": {
                            "granularity": "MONTH",
                            "record_type": "detail",
                        },
                        "options": {
                            "path": self.path("monthly.csv"),
                            "columns": [
                                {"header": "交易号", "field": "transaction_id"},
                                {"header": "供应商", "field": "vendor"},
                                {"header": "账号", "field": "account"},
                                {"header": "粒度", "field": "granularity"},
                                {"header": "金额", "field": "amount_base"},
                            ],
                        },
                    },
                    "daily_hook": {
                        "name": "日明细 Webhook",
                        "integration": "custom_webhook",
                        "enabled": True,
                        "scope": {
                            "granularity": "DAY",
                            "record_type": "detail",
                        },
                        "options": {
                            "url": "https://phase6.invalid/hook",
                            "batch_size": 4,
                            "field_mapping": {
                                "txn": "transaction_id",
                                "vendor": "vendor",
                                "project": "attributes.project",
                                "granularity": "granularity",
                                "amount": "amount_base",
                            },
                        },
                    },
                }
            },
        )
        fake = _FakeWebhook()
        with mock.patch(
            "costhub.integrations.custom_tabular.has_openpyxl", return_value=False
        ), mock.patch(
            "costhub.integrations.custom_webhook.http_post_json", side_effect=fake
        ):
            csv_result = run_push_target(self.cfg, "monthly_csv")
            self.assertTrue(csv_result["ok"], csv_result)
            self.assertEqual(csv_result["selected"], 6)
            self.assertEqual(csv_result["count"], 6)
            with open(self.path("monthly.csv"), "rb") as fh:
                first_csv = fh.read()
            rows = list(
                csv.DictReader(
                    first_csv.decode("utf-8-sig").splitlines()
                )
            )
            self.assertEqual(len(rows), 6)
            self.assertEqual({row["粒度"] for row in rows}, {"MONTH"})
            self.assertAlmostEqual(
                sum(float(row["金额"]) for row in rows), 300.0, places=6
            )
            self.assertEqual(
                {row["供应商"] for row in rows},
                {"volcengine", "tencent_cloud", "aliyun_bailian"},
            )

            hook_result = run_push_target(self.cfg, "daily_hook")
            self.assertTrue(hook_result["ok"], hook_result)
            self.assertEqual(hook_result["selected"], 6)
            self.assertEqual(hook_result["count"], 6)
            items = []
            for call in fake.calls:
                payload = call["payload"]
                batch = payload.get("items") if isinstance(payload, dict) else payload
                items.extend(batch or [])
            self.assertEqual(len(items), 6)
            self.assertEqual({item["granularity"] for item in items}, {"DAY"})
            self.assertAlmostEqual(
                sum(float(item["amount"]) for item in items), 300.0, places=6
            )
            self.assertTrue(
                {item["project"] for item in items}
                >= {"proj-a", "proj-b"}
            )

            # 追加型重放：零重复、不再发请求；快照型重放：重新生成但结果一致。
            calls_before = len(fake.calls)
            hook_replay = run_push_target(self.cfg, "daily_hook")
            self.assertTrue(hook_replay["ok"])
            self.assertEqual(hook_replay["count"], 0)
            self.assertEqual(hook_replay["skipped"], 6)
            self.assertEqual(len(fake.calls), calls_before)

            csv_replay = run_push_target(self.cfg, "monthly_csv")
            self.assertTrue(csv_replay["ok"], csv_replay)
            self.assertEqual(csv_replay["count"], 6)
            with open(self.path("monthly.csv"), "rb") as fh:
                second_csv = fh.read()
            self.assertEqual(first_csv, second_csv)

    def test_same_vendor_ids_across_granularity_and_rows_do_not_collide(self):
        hub = ExpenseHub(db_path=self.db_path, config=self.cfg.data)
        volc = VolcengineConnector(
            "volc-prod",
            {
                "credentials": {
                    "access_key_id": "fake-volc-ak",
                    "access_key_secret": "fake-volc-sk",
                }
            },
        )
        tc = TencentCloudConnector(
            "tc-prod",
            {
                "credentials": {
                    "access_key_id": "fake-tc-ak",
                    "access_key_secret": "fake-tc-sk",
                }
            },
        )
        volc_base = {
            "BillID": "same-bill",
            "ExpenseDate": "2026-12-01",
            "BillPeriod": "2026-12",
            "Currency": "CNY",
            "BillingMode": "PostPaid",
            "ProductZh": "云服务器",
            "Product": "ECS",
            "Element": "instance-a",
            "Project": "proj-a",
            "Region": "cn-beijing",
            "InstanceID": "i-a",
        }
        tc_base = {
            "TransactionId": "same-txn",
            "BeginTime": "2026-12-01 01:00:00",
            "PayMode": "postPay",
            "ProductCodeName": "云服务器",
            "ProductCode": "cvm",
            "BusinessCode": "cvm_compute",
            "ProjectName": "proj-a",
            "Region": "ap-guangzhou",
            "ResourceId": "ins-a",
            "ActionType": "RunInstances",
        }

        def fake_volc(method, url, headers=None, body=None, timeout=30):
            payload = json.loads(body)
            if payload["GroupPeriod"] == 1:
                rows = [
                    dict(volc_base, PayableAmount="30.00"),
                    dict(
                        volc_base,
                        PayableAmount="20.00",
                        ExpenseDate="2026-12-03",
                    ),
                    dict(volc_base, PayableAmount="10.00", Currency="USD"),
                ]
            else:
                rows = [dict(volc_base, PayableAmount="100.00")]
            return {"Result": {"List": rows, "Total": len(rows)}}

        def fake_tc(method, url, headers=None, body=None, timeout=30):
            payload = json.loads(body)
            if "Month" in payload:
                rows = [dict(tc_base, Cost="100.00", ComponentSet=[])]
            else:
                rows = [
                    dict(
                        tc_base,
                        Cost="30.00",
                        ComponentSet=[
                            {
                                "ComponentCode": "compute",
                                "ComponentName": "计算",
                                "Amount": "30",
                            }
                        ],
                    ),
                    dict(
                        tc_base,
                        Cost="70.00",
                        ComponentSet=[
                            {
                                "ComponentCode": "storage",
                                "ComponentName": "存储",
                                "Amount": "70",
                            }
                        ],
                    ),
                ]
            return {"Response": {"DetailSet": rows, "Total": len(rows)}}

        def collect_all():
            for gran in ("DAY", "MONTH"):
                hub.collect(
                    volc,
                    account="volc-prod",
                    start="2026-12-01",
                    end="2026-12-03",
                    granularity=gran,
                )
                hub.collect(
                    tc,
                    account="tc-prod",
                    start="2026-12-01",
                    end="2026-12-01",
                    granularity=gran,
                )

        try:
            with mock.patch.object(
                volc_mod, "request_json", side_effect=fake_volc
            ), mock.patch.object(
                tc_mod, "request_json", side_effect=fake_tc
            ):
                collect_all()

            volc_day = hub.summary(
                vendor="volcengine",
                account="volc-prod",
                granularity="DAY",
            )
            self.assertEqual(volc_day["count"], 3)
            self.assertAlmostEqual(
                volc_day["total_amount_base"], 121.0, places=6
            )
            volc_month = hub.summary(
                vendor="volcengine",
                account="volc-prod",
                granularity="MONTH",
            )
            self.assertEqual(volc_month["count"], 1)
            self.assertAlmostEqual(
                volc_month["total_amount_base"], 100.0, places=6
            )
            tc_day = hub.summary(
                vendor="tencent_cloud",
                account="tc-prod",
                granularity="DAY",
            )
            self.assertEqual(tc_day["count"], 2)
            self.assertAlmostEqual(tc_day["total_amount_base"], 100.0, places=6)
            tc_month = hub.summary(
                vendor="tencent_cloud",
                account="tc-prod",
                granularity="MONTH",
            )
            self.assertEqual(tc_month["count"], 1)
            self.assertAlmostEqual(
                tc_month["total_amount_base"], 100.0, places=6
            )

            volc_day_rows = hub.records(
                vendor="volcengine",
                account="volc-prod",
                granularity="DAY",
            )
            self.assertEqual(len(volc_day_rows), 3)
            self.assertEqual(
                {row.raw["BillID"] for row in volc_day_rows}, {"same-bill"}
            )
            self.assertEqual(
                {row.currency for row in volc_day_rows}, {"CNY", "USD"}
            )
            volc_day_ids = {row.transaction_id for row in volc_day_rows}
            self.assertEqual(len(volc_day_ids), 3)
            volc_month_rows = hub.records(
                vendor="volcengine",
                account="volc-prod",
                granularity="MONTH",
            )
            self.assertEqual(len(volc_month_rows), 1)
            self.assertEqual(volc_month_rows[0].raw["BillID"], "same-bill")
            self.assertTrue(
                volc_day_ids.isdisjoint(
                    {row.transaction_id for row in volc_month_rows}
                )
            )

            tc_day_rows = hub.records(
                vendor="tencent_cloud",
                account="tc-prod",
                granularity="DAY",
            )
            self.assertEqual(len(tc_day_rows), 2)
            self.assertEqual(
                {row.raw["TransactionId"] for row in tc_day_rows},
                {"same-txn"},
            )
            tc_day_ids = {row.transaction_id for row in tc_day_rows}
            self.assertEqual(len(tc_day_ids), 2)
            tc_month_rows = hub.records(
                vendor="tencent_cloud",
                account="tc-prod",
                granularity="MONTH",
            )
            self.assertEqual(len(tc_month_rows), 1)
            self.assertEqual(
                tc_month_rows[0].raw["TransactionId"], "same-txn"
            )
            self.assertTrue(
                tc_day_ids.isdisjoint(
                    {row.transaction_id for row in tc_month_rows}
                )
            )

            ids_before = sorted(
                [
                    row.transaction_id
                    for row in hub.records(granularity="DAY")
                ]
                + [
                    row.transaction_id
                    for row in hub.records(granularity="MONTH")
                ]
            )
            with mock.patch.object(
                volc_mod, "request_json", side_effect=fake_volc
            ), mock.patch.object(
                tc_mod, "request_json", side_effect=fake_tc
            ):
                collect_all()
            ids_after = sorted(
                [
                    row.transaction_id
                    for row in hub.records(granularity="DAY")
                ]
                + [
                    row.transaction_id
                    for row in hub.records(granularity="MONTH")
                ]
            )
            self.assertEqual(ids_after, ids_before)
            self.assertEqual(len(hub.records(granularity="DAY")), 5)
            self.assertEqual(len(hub.records(granularity="MONTH")), 2)
        finally:
            hub.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
