# -*- coding: utf-8 -*-
"""Phase 4 验收测试：多实例财务目标、投递幂等账本、零代码自定义出口与 Web 动态 Schema。

覆盖任务计划 Phase 4 验收点：
  * Schema v3 迁移（空库 / v2 旧库升级 / 重复执行幂等）与 deliveries 表；
  * targets.py 选项解析（显式 *_env 注入、不静默回落）与按 schema 脱敏；
  * 两个零代码出口 ``custom_webhook`` / ``custom_tabular`` 业务行为与契约；
  * 多目标隔离、部分失败精确补送、重放幂等、scope 过滤与 dry_run/force；
  * Web API ``/api/targets`` CRUD、``/api/targets/{id}/push``、``/api/deliveries``
    及按连接器 config_schema 保存账号专属参数（无 fastapi 时跳过）。
"""

from __future__ import annotations

import csv
import io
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

from costhub.config import Config, DEFAULTS  # noqa: E402
from costhub.core.errors import CostHubError, IntegrationError, SettingsError  # noqa: E402
from costhub.core.models import Expense, compute_dedup_key  # noqa: E402
from costhub.hub import db as hub_db  # noqa: E402
from costhub.hub import migrations  # noqa: E402
from costhub.hub.service import ExpenseHub  # noqa: E402
from costhub.integrations import INTEGRATIONS, get_integration_class  # noqa: E402
from costhub.integrations.custom_tabular import CustomTabularIntegration  # noqa: E402
from costhub.integrations.custom_webhook import CustomWebhookIntegration  # noqa: E402
from costhub.targets import (  # noqa: E402
    TargetError,
    load_targets_file,
    mask_target,
    normalize_target,
    resolve_target_options,
    save_targets_file,
    targets_template,
)

from integration_contract import IntegrationContractMixin, make_expense  # noqa: E402

MASK = "••••••"


def _make_expense(txn: str, **overrides) -> Expense:
    spec = dict(
        transaction_id=txn,
        source="saas",
        vendor="saas",
        account="prod",
        occurred_at="2026-12-01T00:00:00Z",
        period="2026-12-01",
        granularity="DAY",
        record_type="detail",
        amount=10.0,
        currency="CNY",
        amount_base=10.0,
        base_currency="CNY",
        exchange_rate=1.0,
        fee_type="usage",
        category="ai_inference",
        item="item-" + txn,
    )
    spec.update(overrides)
    expense = Expense(**spec)
    expense.dedup_key = compute_dedup_key(expense)
    return expense


def _insert_expenses(hub: ExpenseHub, expenses) -> None:
    hub_db.upsert_expenses(hub.conn, expenses)


class TestSchemaV3(unittest.TestCase):
    """deliveries 表与 schema_version v3 迁移。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-phase4-schema-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _tables(self, conn):
        return {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }

    def _columns(self, conn, table):
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}

    def _indexes(self, conn):
        return {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }

    def test_empty_database_initializes_v3_deliveries(self):
        conn = hub_db.connect(os.path.join(self.tmp, "empty.db"))
        try:
            self.assertEqual(migrations.apply_migrations(conn), 3)
            self.assertEqual(migrations.apply_migrations(conn), 3)
            self.assertIn("deliveries", self._tables(conn))
            self.assertTrue(
                {
                    "id",
                    "target_id",
                    "integration",
                    "dedup_key",
                    "status",
                    "external_id",
                    "message",
                    "delivered_at",
                }.issubset(self._columns(conn, "deliveries"))
            )
            self.assertTrue(
                {
                    "idx_deliveries_target_key",
                    "idx_deliveries_target_status",
                }.issubset(self._indexes(conn))
            )
            versions = {
                int(r["version"])
                for r in conn.execute("SELECT version FROM schema_version")
            }
            self.assertEqual(versions, {1, 2, 3})
        finally:
            conn.close()

    def test_v2_database_upgrades_to_v3_once(self):
        path = os.path.join(self.tmp, "v2.db")
        conn = hub_db.connect(path)
        try:
            # 只跑 v1 + v2，模拟 Phase 3 的旧库。
            migrations._migrate_v1(conn)
            migrations._migrate_v2(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_version"
                " (version INTEGER PRIMARY KEY, description TEXT, applied_at TEXT)"
            )
            for version in (1, 2):
                conn.execute(
                    "INSERT INTO schema_version (version, description, applied_at)"
                    " VALUES (?,?,?)",
                    (version, f"v{version}", "2026-01-01T00:00:00Z"),
                )
            conn.commit()
            self.assertNotIn("deliveries", self._tables(conn))
            self.assertEqual(migrations.apply_migrations(conn), 3)
            self.assertIn("deliveries", self._tables(conn))
            self.assertEqual(migrations.apply_migrations(conn), 3)
            count = conn.execute(
                "SELECT COUNT(*) c FROM schema_version WHERE version=3"
            ).fetchone()["c"]
            self.assertEqual(count, 1)
        finally:
            conn.close()

    def test_delivery_ledger_is_isolated_and_retryable(self):
        hub = ExpenseHub(db_path=os.path.join(self.tmp, "ledger.db"))
        try:
            stats = hub.record_deliveries(
                "t1",
                "custom_webhook",
                [
                    {"dedup_key": "k1", "status": "ok"},
                    {"dedup_key": "k2", "status": "failed", "message": "boom"},
                ],
            )
            self.assertEqual(stats["ok"], 1)
            self.assertEqual(stats["failed"], 1)
            hub.record_deliveries(
                "t2", "custom_webhook", [{"dedup_key": "k1", "status": "ok"}]
            )
            self.assertEqual(hub.delivered_keys("t1"), {"k1"})
            self.assertEqual(hub.delivered_keys("t2"), {"k1"})
            self.assertEqual(hub.record_deliveries("t1", "custom_webhook", [])["recorded"], 0)
            failed = hub.list_deliveries(target_id="t1", status="failed")
            self.assertEqual(len(failed), 1)
            self.assertEqual(failed[0]["dedup_key"], "k2")
            # 失败项重试成功后覆盖成 ok，不新增行
            hub.record_deliveries(
                "t1", "custom_webhook", [{"dedup_key": "k2", "status": "ok"}]
            )
            self.assertEqual(hub.delivered_keys("t1"), {"k1", "k2"})
            self.assertEqual(len(hub.list_deliveries(target_id="t1")), 2)
            self.assertEqual(len(hub.list_deliveries(target_id="t1", status="failed")), 0)
            # failed 记录不阻断 delivered_keys，也不跨目标污染
            hub.record_deliveries(
                "t1", "custom_webhook", [{"dedup_key": "k3", "status": "failed"}]
            )
            self.assertNotIn("k3", hub.delivered_keys("t1"))
            self.assertEqual(len(hub.list_deliveries(target_id="t2")), 1)
            self.assertEqual(len(hub.list_deliveries(limit=10)), 4)
        finally:
            hub.close()


class TestTargetsConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-phase4-targets-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_config_default_has_targets_file(self):
        self.assertEqual(DEFAULTS["targets_file"], "targets.json")
        cfg = Config.load(os.path.join(self.tmp, "__missing__.json"))
        self.assertEqual(cfg.targets_file, "targets.json")

    def test_load_save_roundtrip_and_invalid_json(self):
        path = os.path.join(self.tmp, "targets.json")
        self.assertIsNone(load_targets_file(path))
        self.assertEqual(targets_template(), {"targets": {}})
        data = {
            "targets": {
                "t1": {
                    "name": "金蝶",
                    "integration": "custom_tabular",
                    "enabled": True,
                    "scope": {"accounts": ["prod"]},
                    "options": {"path": "out/a.csv"},
                }
            }
        }
        save_targets_file(path, data)
        loaded = load_targets_file(path)
        self.assertEqual(loaded["targets"]["t1"]["name"], "金蝶")
        bad = os.path.join(self.tmp, "bad.json")
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        with self.assertRaises(TargetError):
            load_targets_file(bad)

    def test_resolve_target_options_reads_only_declared_env(self):
        spec = {
            "integration": "custom_webhook",
            "options": {
                "url": "https://example.invalid/hook",
                "auth_type": "bearer",
                "auth_secret_env": "COSTHUB_PHASE4_TEST_SECRET",
                "undeclared_secret_env": "COSTHUB_PHASE4_OTHER",
            },
        }
        env = {
            "COSTHUB_PHASE4_TEST_SECRET": "resolved-secret-value",
            "COSTHUB_PHASE4_OTHER": "should-not-be-read",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            resolved = resolve_target_options(spec, CustomWebhookIntegration)
        self.assertEqual(resolved["auth_secret"], "resolved-secret-value")
        self.assertNotIn("undeclared_secret", resolved)
        # 不修改原始 spec
        self.assertNotIn("auth_secret", spec["options"])

    def test_resolve_target_options_missing_declared_env_fails(self):
        spec = {
            "integration": "custom_webhook",
            "options": {
                "url": "https://example.invalid/hook",
                "auth_type": "bearer",
                "auth_secret_env": "COSTHUB_PHASE4_MISSING_ENV",
            },
        }
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("COSTHUB_PHASE4_MISSING_ENV", None)
            with self.assertRaises(TargetError) as ctx:
                resolve_target_options(spec, CustomWebhookIntegration)
        self.assertIn("COSTHUB_PHASE4_MISSING_ENV", str(ctx.exception))
        # 直接填写明文时不要求环境变量存在
        spec["options"]["auth_secret"] = "plain-secret"
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("COSTHUB_PHASE4_MISSING_ENV", None)
            resolved = resolve_target_options(spec, CustomWebhookIntegration)
        self.assertEqual(resolved["auth_secret"], "plain-secret")

    def test_mask_target_hides_secret_but_keeps_other_options(self):
        spec = {
            "integration": "custom_webhook",
            "options": {
                "url": "https://example.invalid/hook",
                "auth_type": "bearer",
                "auth_secret": "super-secret-value",
                "batch_size": 20,
                "field_mapping": {"txn": "transaction_id"},
            },
        }
        masked = mask_target(spec)
        self.assertEqual(masked["options"]["auth_secret"], MASK)
        self.assertEqual(masked["options"]["batch_size"], 20)
        self.assertEqual(masked["options"]["field_mapping"], {"txn": "transaction_id"})
        self.assertEqual(spec["options"]["auth_secret"], "super-secret-value")
        self.assertNotIn("super-secret-value", json.dumps(masked, ensure_ascii=False))

    def test_normalize_target_validates_scope_and_preserves_masked_secret(self):
        old = {
            "name": "旧目标",
            "integration": "custom_webhook",
            "enabled": True,
            "scope": {"accounts": ["prod"], "granularity": "DAY", "record_type": "detail"},
            "options": {"url": "https://example.invalid/hook", "auth_secret": "old-secret"},
        }
        spec = normalize_target(
            "t1",
            {
                "name": "新目标",
                "integration": "custom_webhook",
                "enabled": True,
                "scope": {
                    "accounts": "prod, oa",
                    "vendors": ["openai"],
                    "categories": [],
                    "granularity": "MONTH",
                    "record_type": "detail",
                },
                "options": {
                    "url": "https://example.invalid/hook2",
                    "auth_secret": MASK,
                    "batch_size": "25",
                },
            },
            old=old,
        )
        self.assertEqual(spec["scope"]["accounts"], ["prod", "oa"])
        self.assertEqual(spec["scope"]["granularity"], "MONTH")
        self.assertEqual(spec["options"]["auth_secret"], "old-secret")
        self.assertEqual(spec["options"]["batch_size"], 25)
        self.assertEqual(spec["options"]["url"], "https://example.invalid/hook2")
        with self.assertRaises(SettingsError):
            normalize_target("bad id!", {"integration": "custom_webhook"})
        with self.assertRaises(SettingsError):
            normalize_target("t1", {"integration": "nope"})
        with self.assertRaises(SettingsError):
            normalize_target(
                "t1",
                {"integration": "custom_webhook", "scope": {"granularity": "YEAR"}},
            )
        # targets 注册表里确实有这两个新出口
        self.assertIn("custom_webhook", INTEGRATIONS.names())
        self.assertIn("custom_tabular", INTEGRATIONS.names())

    def test_record_type_all_is_preserved_and_switch_integration_drops_old_options(self):
        all_spec = normalize_target(
            "t_all",
            {
                "integration": "custom_webhook",
                "scope": {"record_type": "all"},
                "options": {"url": "https://example.invalid/hook"},
            },
        )
        self.assertEqual(all_spec["scope"]["record_type"], "")
        old = {
            "name": "旧表格",
            "integration": "custom_tabular",
            "enabled": True,
            "scope": {"record_type": "detail"},
            "options": {"path": "out/old.csv", "granularity": "MONTH"},
        }
        switched = normalize_target(
            "t_switch",
            {
                "name": "新目标",
                "integration": "custom_webhook",
                "scope": {"record_type": ""},
                "options": {"url": "https://example.invalid/hook"},
            },
            old=old,
        )
        self.assertEqual(switched["scope"]["record_type"], "")
        self.assertNotIn("path", switched["options"])
        self.assertNotIn("granularity", switched["options"])


class _FakePayloadCollector:
    """替换 custom_webhook.http_post_json，记录每次请求的报文和请求头。"""

    def __init__(self, fail_on_call: int = 0, fail_message: str = "simulated failure"):
        self.calls = []
        self.fail_on_call = fail_on_call
        self.fail_message = fail_message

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
        if self.fail_on_call and len(self.calls) == self.fail_on_call:
            raise IntegrationError(self.fail_message)
        return (200, "{}")


class _TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-phase4-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def path(self, name: str) -> str:
        return os.path.join(self.tmp, name)


class CustomWebhookContract(_TempCase, IntegrationContractMixin):
    def setUp(self):
        super().setUp()
        self.fake = _FakePayloadCollector()
        self._patcher = mock.patch(
            "costhub.integrations.custom_webhook.http_post_json",
            side_effect=self.fake,
        )
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        super().tearDown()

    def make_integration(self):
        return CustomWebhookIntegration(
            options={
                "url": "https://example.invalid/hook",
                "batch_size": 2,
                "field_mapping": {
                    "txn": "transaction_id",
                    "amount": "amount_base",
                    "granularity": "granularity",
                },
            }
        )

    def contract_deliver(self, integration, expenses):
        self.fake.calls = []
        return integration.deliver(expenses, context=self.contract_context())

    def artifact_signature(self, integration):
        return tuple(
            json.dumps(call["payload"], ensure_ascii=False, sort_keys=True)
            for call in self.fake.calls
        )

    def produced_granularity_amounts(self, integration):
        amounts = {}
        for call in self.fake.calls:
            items = call["payload"]
            if isinstance(items, dict):
                items = next(iter(items.values()), [])
            for item in items:
                gran = str(item.get("granularity") or "").upper()
                amounts[gran] = amounts.get(gran, 0.0) + float(item.get("amount") or 0)
        return amounts


class CustomTabularContract(_TempCase, IntegrationContractMixin):
    def setUp(self):
        super().setUp()
        self._patcher = mock.patch(
            "costhub.integrations.custom_tabular.has_openpyxl", return_value=False
        )
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        super().tearDown()

    def make_integration(self):
        return CustomTabularIntegration(
            options={
                "path": self.path("voucher.csv"),
                "columns": [
                    {"header": "粒度", "field": "granularity"},
                    {"header": "金额", "field": "amount_base"},
                ],
                "account_mapping": {},
            }
        )

    def artifact_signature(self, integration):
        with open(self.path("voucher.csv"), "rb") as fh:
            return fh.read()

    def produced_granularity_amounts(self, integration):
        amounts = {}
        with open(self.path("voucher.csv"), "r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                gran = (row.get("粒度") or "").upper()
                amounts[gran] = amounts.get(gran, 0.0) + float(row.get("金额") or 0)
        return amounts


class TestCustomWebhookBehavior(_TempCase):
    def setUp(self):
        super().setUp()
        self.fake = _FakePayloadCollector()
        self._patcher = mock.patch(
            "costhub.integrations.custom_webhook.http_post_json",
            side_effect=self.fake,
        )
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        super().tearDown()

    def test_mapping_wrapper_and_auth_headers(self):
        integration = CustomWebhookIntegration(
            options={
                "url": "https://example.invalid/hook?token=leak-me",
                "auth_type": "header",
                "auth_header_name": "X-Finance-Token",
                "auth_secret": "plain-auth-secret",
                "field_mapping": {
                    "voucher_date": "period",
                    "expense_amount": "amount_base",
                    "project": "attributes.project",
                    "subject": "mapped_subject",
                },
                "account_mapping": {"ai_inference": "6602.01-AI算力费"},
                "payload_wrapper_key": "items",
            }
        )
        expense = _make_expense(
            "txn-1",
            attributes={"project": "proj-A"},
            category="ai_inference",
        )
        report = integration.deliver([expense])
        self.assertTrue(report["ok"])
        self.assertEqual(report["delivered_keys"], [expense.dedup_key])
        self.assertEqual(len(self.fake.calls), 1)
        call = self.fake.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["headers"]["X-Finance-Token"], "plain-auth-secret")
        self.assertIn("X-CostHub-Idempotency-Key", call["headers"])
        self.assertEqual(
            call["payload"],
            {
                "items": [
                    {
                        "voucher_date": "2026-12-01",
                        "expense_amount": 10.0,
                        "project": "proj-A",
                        "subject": "6602.01-AI算力费",
                    }
                ]
            },
        )
        self.assertNotIn("leak-me", json.dumps(report, ensure_ascii=False))
        self.assertNotIn("plain-auth-secret", json.dumps(report, ensure_ascii=False))

    def test_empty_wrapper_sends_array_and_empty_batch_no_request(self):
        integration = CustomWebhookIntegration(
            options={
                "url": "https://example.invalid/hook",
                "payload_wrapper_key": "",
                "field_mapping": {"txn": "transaction_id"},
            }
        )
        report = integration.deliver([])
        self.assertTrue(report["ok"])
        self.assertEqual(report["count"], 0)
        self.assertEqual(self.fake.calls, [])
        integration.deliver([_make_expense("txn-1")])
        self.assertIsInstance(self.fake.calls[0]["payload"], list)
        self.assertEqual(self.fake.calls[0]["payload"][0], {"txn": "txn-1"})

    def test_partial_failure_exposes_exact_keys(self):
        self.fake.fail_on_call = 2
        integration = CustomWebhookIntegration(
            options={
                "url": "https://example.invalid/hook",
                "batch_size": 2,
                "field_mapping": {"txn": "transaction_id"},
            }
        )
        expenses = [_make_expense(f"txn-{i}") for i in range(5)]
        with self.assertRaises(IntegrationError) as ctx:
            integration.deliver(expenses)
        delivered = [
            c["payload"]["items"][0]["txn"] if isinstance(c["payload"], dict)
            else c["payload"][0]["txn"]
            for c in self.fake.calls[:1]
        ]
        self.assertTrue(ctx.exception.delivered_keys)
        self.assertEqual(len(ctx.exception.delivered_keys), 2)
        self.assertEqual(len(ctx.exception.failed_keys), 3)
        report = ctx.exception.report
        self.assertFalse(report["ok"])
        self.assertEqual(report["count"], 2)
        self.assertEqual(len(delivered), 1)
        # 幂等键同批重试稳定
        key = self.fake.calls[0]["headers"]["X-CostHub-Idempotency-Key"]
        self.assertTrue(key)

    def test_auth_secret_env_missing_raises_without_leaking(self):
        integration = CustomWebhookIntegration(
            options={
                "url": "https://example.invalid/hook",
                "auth_type": "bearer",
                "auth_secret_env": "COSTHUB_PHASE4_UNSET_SECRET",
            }
        )
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("COSTHUB_PHASE4_UNSET_SECRET", None)
            with self.assertRaises(IntegrationError) as ctx:
                integration.deliver([_make_expense("txn-1")])
        self.assertIn("COSTHUB_PHASE4_UNSET_SECRET", str(ctx.exception))

    def test_mixed_granularity_is_split_into_separate_batches(self):
        integration = CustomWebhookIntegration(
            options={
                "url": "https://example.invalid/hook",
                "batch_size": 50,
                "field_mapping": {
                    "txn": "transaction_id",
                    "granularity": "granularity",
                },
            }
        )
        expenses = [
            _make_expense("day-1", granularity="DAY"),
            _make_expense("day-2", granularity="DAY"),
            _make_expense("mon-1", granularity="MONTH", period="2026-12-01"),
            _make_expense("mon-2", granularity="MONTH", period="2026-12-01"),
        ]
        report = integration.deliver(expenses)
        self.assertTrue(report["ok"])
        self.assertEqual(len(self.fake.calls), 2, "DAY 与 MONTH 必须拆成不同报文")
        seen_granularities = set()
        for call in self.fake.calls:
            items = call["payload"]["items"]
            grans = {item["granularity"] for item in items}
            self.assertEqual(len(grans), 1, "单个报文不得混入跨粒度数据")
            gran = next(iter(grans))
            seen_granularities.add(gran)
            self.assertEqual(call["headers"]["X-CostHub-Granularity"], gran)
        self.assertEqual(seen_granularities, {"DAY", "MONTH"})

    def test_invalid_timeout_raises_integration_error(self):
        for bad in ("abc", -1, 0):
            with self.subTest(timeout=bad):
                integration = CustomWebhookIntegration(
                    options={
                        "url": "https://example.invalid/hook",
                        "timeout": bad,
                    }
                )
                with self.assertRaises(IntegrationError):
                    integration.deliver([_make_expense("txn-1")])
        self.assertEqual(self.fake.calls, [])


class TestCustomTabularBehavior(_TempCase):
    def setUp(self):
        super().setUp()
        self._patcher = mock.patch(
            "costhub.integrations.custom_tabular.has_openpyxl", return_value=False
        )
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        super().tearDown()

    def _columns(self):
        return [
            {"header": "记账日期", "field": "period"},
            {"header": "借方科目", "field": "mapped_subject"},
            {"header": "项目", "field": "attributes.project"},
            {"header": "金额(本位币)", "field": "amount_base"},
            {"header": "粒度", "field": "granularity"},
            {"header": "交易编号", "field": "transaction_id"},
        ]

    def _read_rows(self, path):
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))

    def test_custom_headers_mapping_attributes_and_deterministic_snapshot(self):
        path = self.path("voucher.csv")
        integration = CustomTabularIntegration(
            options={
                "path": path,
                "columns": self._columns(),
                "account_mapping": {"ai_inference": "6602.01-AI算力费"},
            }
        )
        expenses = [
            _make_expense(
                "day-a",
                amount=30.0,
                amount_base=30.0,
                attributes={"project": "proj-A"},
            ),
            _make_expense(
                "day-b",
                amount=70.0,
                amount_base=70.0,
                attributes={"project": "proj-B"},
            ),
            _make_expense(
                "mon-a",
                period="2026-12-01",
                granularity="MONTH",
                amount=100.0,
                amount_base=100.0,
                attributes={"project": "proj-A"},
            ),
        ]
        report = integration.deliver(expenses)
        self.assertTrue(report["ok"])
        self.assertEqual(report["count"], 3)
        self.assertEqual(report["format"], "csv")
        rows = self._read_rows(path)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["借方科目"], "6602.01-AI算力费")
        self.assertEqual({r["项目"] for r in rows}, {"proj-A", "proj-B"})
        day_total = sum(float(r["金额(本位币)"]) for r in rows if r["粒度"] == "DAY")
        month_total = sum(float(r["金额(本位币)"]) for r in rows if r["粒度"] == "MONTH")
        self.assertAlmostEqual(day_total, 100.0)
        self.assertAlmostEqual(month_total, 100.0)
        with open(path, "rb") as fh:
            first = fh.read()
        integration.deliver(expenses)
        with open(path, "rb") as fh:
            second = fh.read()
        self.assertEqual(first, second, "快照重复生成产物必须一致")
        self.assertTrue(first.startswith(b"\xef\xbb\xbf"), "默认 CSV 带 UTF-8 BOM")

    def test_explicit_granularity_filters_without_mixing(self):
        path = self.path("day.csv")
        integration = CustomTabularIntegration(
            options={
                "path": path,
                "granularity": "DAY",
                "columns": self._columns(),
                "account_mapping": {"ai_inference": "6602.01-AI算力费"},
            }
        )
        expenses = [
            _make_expense("day-a", amount=30.0, amount_base=30.0),
            _make_expense("day-b", amount=70.0, amount_base=70.0),
            _make_expense(
                "mon-a",
                granularity="MONTH",
                amount=100.0,
                amount_base=100.0,
            ),
        ]
        report = integration.deliver(expenses)
        self.assertEqual(report["count"], 2)
        self.assertEqual(report["excluded"], 1)
        rows = self._read_rows(path)
        self.assertEqual({r["粒度"] for r in rows}, {"DAY"})
        self.assertAlmostEqual(
            sum(float(r["金额(本位币)"]) for r in rows), 100.0
        )

    def test_xlsx_falls_back_to_csv_without_openpyxl(self):
        integration = CustomTabularIntegration(
            options={
                "path": self.path("voucher.xlsx"),
                "format": "xlsx",
                "columns": self._columns(),
                "include_bom": False,
            }
        )
        report = integration.deliver([_make_expense("day-a")])
        self.assertEqual(report["format"], "csv")
        self.assertTrue(report["path"].endswith("voucher.csv"))
        with open(report["path"], "rb") as fh:
            raw = fh.read()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))

    def test_bad_columns_and_missing_path_raise(self):
        with self.assertRaises(IntegrationError):
            CustomTabularIntegration(options={}).deliver([_make_expense("a")])
        integration = CustomTabularIntegration(
            options={"path": self.path("bad.csv"), "columns": [{"header": "x"}]}
        )
        with self.assertRaises(IntegrationError):
            integration.deliver([_make_expense("a")])


class TestMultiTargetPush(_TempCase):
    def setUp(self):
        super().setUp()
        self.config_path = self.path("config.json")
        self.targets_file = self.path("targets.json")
        self.db_path = self.path("costhub.db")
        with open(self.config_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "db_path": self.db_path,
                    "accounts_file": self.path("accounts.json"),
                    "targets_file": self.targets_file,
                    "archive_dir": self.path("archive"),
                    "plugins": {"dir": self.path("plugins"), "enabled": True},
                },
                fh,
                ensure_ascii=False,
            )
        self.cfg = Config.load(self.config_path)
        self.expenses = [
            _make_expense(f"p{i}", amount=float(i), amount_base=float(i))
            for i in range(1, 6)
        ]
        other = _make_expense("other-acc", account="oa", amount=50.0, amount_base=50.0)
        month = _make_expense(
            "month-1", granularity="MONTH", period="2026-12-01", amount=99.0, amount_base=99.0
        )
        hub = ExpenseHub(db_path=self.db_path, config=self.cfg.data)
        try:
            _insert_expenses(hub, self.expenses + [other, month])
        finally:
            hub.close()
        save_targets_file(
            self.targets_file,
            {
                "targets": {
                    "t1": {
                        "name": "目标一",
                        "integration": "custom_webhook",
                        "enabled": True,
                        "scope": {
                            "accounts": ["prod"],
                            "vendors": [],
                            "categories": [],
                            "granularity": "DAY",
                            "record_type": "detail",
                        },
                        "options": {
                            "url": "https://t1.invalid/hook",
                            "batch_size": 2,
                            "field_mapping": {"txn": "transaction_id"},
                        },
                    },
                    "t2": {
                        "name": "目标二",
                        "integration": "custom_webhook",
                        "enabled": True,
                        "scope": {
                            "accounts": ["prod"],
                            "vendors": [],
                            "categories": [],
                            "granularity": "DAY",
                            "record_type": "detail",
                        },
                        "options": {
                            "url": "https://t2.invalid/hook",
                            "batch_size": 2,
                            "field_mapping": {"txn": "transaction_id"},
                        },
                    },
                }
            },
        )

    def _keys_in_calls(self, calls):
        keys = []
        for call in calls:
            payload = call["payload"]
            items = payload.get("items") if isinstance(payload, dict) else payload
            for item in items or []:
                keys.append(item.get("txn"))
        return keys

    def test_multi_target_isolation_and_partial_retry(self):
        from costhub.jobs import run_push_target

        fake = _FakePayloadCollector(fail_on_call=2)
        with mock.patch(
            "costhub.integrations.custom_webhook.http_post_json",
            side_effect=fake,
        ):
            first = run_push_target(self.cfg, "t1")
            self.assertFalse(first["ok"])
            self.assertEqual(first["selected"], 5)
            self.assertEqual(first["count"], 2)
            self.assertEqual(len(first["delivered_keys"]), 2)
            self.assertEqual(len(first["failed_keys"]), 3)
            self.assertEqual(len(fake.calls), 2)
            # t1 已成功的批进入账本；失败批为 failed，不阻塞重试
            hub = ExpenseHub(db_path=self.db_path, config=self.cfg.data)
            try:
                self.assertEqual(len(hub.delivered_keys("t1")), 2)
                self.assertEqual(hub.delivered_keys("t2"), set())
                statuses = {
                    row["status"]
                    for row in hub.list_deliveries(target_id="t1")
                }
                self.assertEqual(statuses, {"ok", "failed"})
            finally:
                hub.close()

            # 重试 t1：只补送失败的 3 条，已成功批不重送
            fake.fail_on_call = 0
            calls_before = len(fake.calls)
            retry = run_push_target(self.cfg, "t1")
            self.assertTrue(retry["ok"])
            self.assertEqual(retry["count"], 3)
            self.assertEqual(retry["skipped"], 2)
            new_calls = fake.calls[calls_before:]
            by_key = {e.dedup_key: e.transaction_id for e in self.expenses}
            self.assertEqual(
                sorted(self._keys_in_calls(new_calls)),
                sorted(by_key[k] for k in first["failed_keys"]),
            )

            # 再重放 t1：没有新数据，不发请求
            calls_before = len(fake.calls)
            replay = run_push_target(self.cfg, "t1")
            self.assertTrue(replay["ok"])
            self.assertEqual(replay["count"], 0)
            self.assertEqual(replay["skipped"], 5)
            self.assertEqual(len(fake.calls), calls_before)

            # t2 独立账本：完整推送 5 条，不受 t1 影响
            calls_before = len(fake.calls)
            t2_result = run_push_target(self.cfg, "t2")
            self.assertTrue(t2_result["ok"])
            self.assertEqual(t2_result["count"], 5)
            t2_calls = fake.calls[calls_before:]
            self.assertEqual(sorted(self._keys_in_calls(t2_calls)),
                             sorted(e.transaction_id for e in self.expenses))
            hub = ExpenseHub(db_path=self.db_path, config=self.cfg.data)
            try:
                self.assertEqual(len(hub.delivered_keys("t1")), 5)
                self.assertEqual(len(hub.delivered_keys("t2")), 5)
                self.assertEqual(len(hub.list_deliveries(target_id="t1")), 5)
                self.assertEqual(len(hub.list_deliveries(target_id="t2")), 5)
            finally:
                hub.close()

            # t2 重放零重复
            calls_before = len(fake.calls)
            t2_replay = run_push_target(self.cfg, "t2")
            self.assertTrue(t2_replay["ok"])
            self.assertEqual(t2_replay["count"], 0)
            self.assertEqual(len(fake.calls), calls_before)

    def test_scope_filters_granularity_and_record_type(self):
        from costhub.jobs import run_push_target

        # 增加一条 total 行与不同 vendor/category
        hub = ExpenseHub(db_path=self.db_path, config=self.cfg.data)
        try:
            _insert_expenses(
                hub,
                [
                    _make_expense(
                        "total-1",
                        record_type="total",
                        amount=15.0,
                        amount_base=15.0,
                    ),
                    _make_expense(
                        "openai-1",
                        vendor="openai",
                        category="other",
                        amount=7.0,
                        amount_base=7.0,
                    ),
                ],
            )
        finally:
            hub.close()
        loaded = load_targets_file(self.targets_file)
        spec = loaded["targets"]["t1"]
        spec["integration"] = "custom_tabular"
        spec["scope"] = {
            "accounts": ["prod"],
            "vendors": ["openai"],
            "categories": ["other"],
            "granularity": "DAY",
            "record_type": "detail",
        }
        spec["options"] = {
            "path": self.path("scope.csv"),
            "columns": [
                {"header": "txn", "field": "transaction_id"},
                {"header": "granularity", "field": "granularity"},
            ],
        }
        save_targets_file(self.targets_file, loaded)
        with mock.patch(
            "costhub.integrations.custom_tabular.has_openpyxl", return_value=False
        ):
            result = run_push_target(self.cfg, "t1")
        self.assertTrue(result["ok"])
        self.assertEqual(result["selected"], 1)
        self.assertEqual(result["count"], 1)
        rows = self._read_csv(self.path("scope.csv"))
        self.assertEqual([r["txn"] for r in rows], ["openai-1"])
        self.assertEqual(rows[0]["granularity"], "DAY")

    def _read_csv(self, path):
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))

    def test_dry_run_and_force(self):
        from costhub.jobs import run_push_target

        fake = _FakePayloadCollector()
        with mock.patch(
            "costhub.integrations.custom_webhook.http_post_json",
            side_effect=fake,
        ):
            dry = run_push_target(self.cfg, "t1", dry_run=True)
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["count"], 5)
            self.assertEqual(fake.calls, [])
            first = run_push_target(self.cfg, "t1")
            self.assertEqual(first["count"], 5)
            calls_after_first = len(fake.calls)
            forced = run_push_target(self.cfg, "t1", force=True)
            self.assertTrue(forced["ok"])
            self.assertEqual(forced["count"], 5)
            self.assertGreater(len(fake.calls), calls_after_first)

    def test_missing_target_raises(self):
        from costhub.jobs import run_push_target

        with self.assertRaises(TargetError):
            run_push_target(self.cfg, "does_not_exist")

    def test_record_type_all_selects_detail_and_total_rows(self):
        from costhub.jobs import run_push_target

        hub = ExpenseHub(db_path=self.db_path, config=self.cfg.data)
        try:
            _insert_expenses(
                hub,
                [
                    _make_expense(
                        "all-total",
                        record_type="total",
                        amount=5.0,
                        amount_base=5.0,
                    )
                ],
            )
        finally:
            hub.close()
        loaded = load_targets_file(self.targets_file)
        loaded["targets"]["t1"]["scope"]["record_type"] = ""
        save_targets_file(self.targets_file, loaded)
        fake = _FakePayloadCollector()
        with mock.patch(
            "costhub.integrations.custom_webhook.http_post_json",
            side_effect=fake,
        ):
            result = run_push_target(self.cfg, "t1")
        self.assertTrue(result["ok"])
        self.assertEqual(result["selected"], 6)
        self.assertEqual(result["count"], 6)
        txns = self._keys_in_calls(fake.calls)
        self.assertIn("all-total", txns)
        self.assertIn("p1", txns)

    def test_disabled_target_rejected_unless_forced(self):
        from costhub.jobs import run_push_target

        loaded = load_targets_file(self.targets_file)
        loaded["targets"]["t2"]["enabled"] = False
        save_targets_file(self.targets_file, loaded)
        with self.assertRaises(TargetError):
            run_push_target(self.cfg, "t2")
        # dry-run 只预览，不算真正推送
        preview = run_push_target(self.cfg, "t2", dry_run=True)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["count"], 5)
        # force 可显式覆盖停用状态
        fake = _FakePayloadCollector()
        with mock.patch(
            "costhub.integrations.custom_webhook.http_post_json",
            side_effect=fake,
        ):
            forced = run_push_target(self.cfg, "t2", force=True)
        self.assertTrue(forced["ok"])
        self.assertEqual(forced["count"], 5)

    def test_force_keeps_history_and_only_refreshes_window(self):
        from costhub.jobs import run_push_target
        from costhub.integrations.enterprise import EnterpriseIntegration
        from costhub.integrations.personal import PersonalIntegration

        dec2 = [
            _make_expense(
                "d2-a",
                period="2026-12-02",
                occurred_at="2026-12-02T00:00:00Z",
                amount=20.0,
                amount_base=20.0,
            ),
            _make_expense(
                "d2-b",
                period="2026-12-02",
                occurred_at="2026-12-02T00:00:00Z",
                amount=30.0,
                amount_base=30.0,
            ),
        ]
        hub = ExpenseHub(db_path=self.db_path, config=self.cfg.data)
        try:
            _insert_expenses(hub, dec2)
        finally:
            hub.close()

        cases = [
            (
                "personal_t",
                "personal",
                PersonalIntegration,
                {"path": self.path("personal_force.csv"),
                 "journal_path": self.path("personal_force.txt")},
                "personal_force.csv",
                "日期",
                "折算金额",
                "交易编号",
            ),
            (
                "enterprise_t",
                "enterprise",
                EnterpriseIntegration,
                {"path": self.path("enterprise_force.csv"),
                 "journal_path": self.path("enterprise_force.json")},
                "enterprise_force.csv",
                "凭证日期",
                "本位币金额",
                "交易编号",
            ),
        ]
        for target_id, integration_name, integration_cls, options, csv_name, date_col, amount_col, txn_col in cases:
            with self.subTest(integration=integration_name):
                loaded = load_targets_file(self.targets_file)
                loaded["targets"][target_id] = {
                    "name": integration_name,
                    "integration": integration_name,
                    "enabled": True,
                    "scope": {
                        "accounts": ["prod"],
                        "vendors": [],
                        "categories": [],
                        "granularity": "DAY",
                        "record_type": "detail",
                    },
                    "options": options,
                }
                save_targets_file(self.targets_file, loaded)

                first = run_push_target(
                    self.cfg,
                    target_id,
                    start="2026-12-01",
                    end="2026-12-02",
                )
                self.assertTrue(first["ok"])
                self.assertEqual(first["selected"], 7)
                self.assertEqual(first["count"], 7)
                self.assertEqual(len(first["report"]["delivered_keys"]), 7)

                # 修改 12-02 两条金额后，只强制重推 12-02 窗口。
                refreshed = [
                    _make_expense(
                        "d2-a",
                        period="2026-12-02",
                        occurred_at="2026-12-02T00:00:00Z",
                        amount=99.99,
                        amount_base=99.99,
                    ),
                    _make_expense(
                        "d2-b",
                        period="2026-12-02",
                        occurred_at="2026-12-02T00:00:00Z",
                        amount=55.55,
                        amount_base=55.55,
                    ),
                ]
                hub = ExpenseHub(db_path=self.db_path, config=self.cfg.data)
                try:
                    _insert_expenses(hub, refreshed)
                finally:
                    hub.close()

                forced = run_push_target(
                    self.cfg,
                    target_id,
                    start="2026-12-02",
                    end="2026-12-02",
                    force=True,
                )
                self.assertTrue(forced["ok"])
                self.assertEqual(forced["selected"], 2)
                self.assertEqual(forced["count"], 2)
                self.assertEqual(forced["report"]["count"], 2)
                self.assertEqual(len(forced["report"]["delivered_keys"]), 2)

                csv_path = self.path(csv_name)
                with open(csv_path, "r", encoding="utf-8-sig", newline="") as fh:
                    rows = list(csv.DictReader(fh))
                self.assertEqual(len(rows), 7, "历史日期记录不能被 force 清空")
                day1 = [r for r in rows if r[date_col] == "2026-12-01"]
                day2 = [r for r in rows if r[date_col] == "2026-12-02"]
                self.assertEqual(len(day1), 5)
                self.assertEqual(len(day2), 2)
                self.assertEqual(
                    sorted(r[txn_col] for r in day1),
                    sorted(f"p{i}" for i in range(1, 6)),
                )
                self.assertAlmostEqual(
                    sum(float(r[amount_col]) for r in day2),
                    99.99 + 55.55,
                    places=2,
                )

                # 非 force 重复投递：sidecar 跳过项不得虚报 count / delivered_keys。
                integration = integration_cls(options=options)
                repeat = integration.deliver(refreshed, context={})
                self.assertEqual(repeat["count"], 0)
                self.assertEqual(repeat["skipped"], 2)
                self.assertEqual(repeat["delivered_keys"], [])
                with open(csv_path, "r", encoding="utf-8-sig", newline="") as fh:
                    rows_after = list(csv.DictReader(fh))
                self.assertEqual(len(rows_after), 7)


class TestCliTargets(_TempCase):
    def test_parser_accepts_target_and_old_integration(self):
        from costhub.cli import build_parser

        args = build_parser().parse_args(["push", "--target", "t1", "--dry-run"])
        self.assertEqual(args.target, "t1")
        self.assertIsNone(args.integration)
        self.assertTrue(args.dry_run)
        old = build_parser().parse_args(["push", "--integration", "excel"])
        self.assertEqual(old.integration, "excel")

    def test_cli_push_target_dry_run(self):
        from costhub import cli

        config_path = self.path("config.json")
        db_path = self.path("costhub.db")
        targets_file = self.path("targets.json")
        with open(config_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "db_path": db_path,
                    "accounts_file": self.path("accounts.json"),
                    "targets_file": targets_file,
                    "archive_dir": self.path("archive"),
                    "plugins": {"dir": self.path("plugins"), "enabled": True},
                },
                fh,
                ensure_ascii=False,
            )
        cfg = Config.load(config_path)
        hub = ExpenseHub(db_path=db_path, config=cfg.data)
        try:
            _insert_expenses(hub, self.expenses_for_cli())
        finally:
            hub.close()
        save_targets_file(
            targets_file,
            {
                "targets": {
                    "t1": {
                        "name": "dry",
                        "integration": "custom_webhook",
                        "enabled": True,
                        "scope": {"accounts": [], "vendors": [], "categories": [],
                                  "granularity": "", "record_type": "detail"},
                        "options": {"url": "https://example.invalid/hook"},
                    }
                }
            },
        )
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            code = cli.main(
                ["--config", config_path, "push", "--target", "t1", "--dry-run"]
            )
        self.assertEqual(code, 0, err.getvalue())
        body = json.loads(out.getvalue())
        self.assertTrue(body["ok"])
        self.assertEqual(body["count"], 2)

    @staticmethod
    def expenses_for_cli():
        return [
            _make_expense("c1", amount=1.0, amount_base=1.0),
            _make_expense("c2", amount=2.0, amount_base=2.0),
        ]


class TestSettingsServicePhase4(_TempCase):
    """不依赖 fastapi 也可验证的账号 Schema 保存 / 集成脱敏逻辑。"""

    def setUp(self):
        super().setUp()
        self.config_path = self.path("config.json")
        self.targets_file = self.path("targets.json")
        with open(self.config_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "db_path": self.path("costhub.db"),
                    "accounts_file": self.path("accounts.json"),
                    "targets_file": self.targets_file,
                    "archive_dir": self.path("archive"),
                    "plugins": {"dir": self.path("plugins"), "enabled": True},
                },
                fh,
                ensure_ascii=False,
            )
        self.cfg = Config.load(self.config_path)

    def test_account_schema_params_saved_masked_and_used_by_collect(self):
        from costhub.api import settings_service
        from costhub.jobs import build_collect_targets

        result = settings_service.upsert_account(
            self.cfg,
            "oa",
            {
                "connector": "openai",
                "credential_mode": "api_key_env",
                "api_key_env": "OPENAI_API_KEY",
                "base_url": "https://gateway.example.invalid/v1",
                "source": "usage",
                "limit": "25",
                "collect_granularity": "MONTH",
                "collect_dimensions": ["MODEL"],
            },
        )
        self.assertEqual(
            result["options"]["base_url"], "https://gateway.example.invalid/v1"
        )
        self.assertEqual(result["options"]["limit"], 25)
        self.assertEqual(result["collect_granularity"], "MONTH")
        self.assertEqual(result["collect_dimensions"], ["MODEL"])
        with open(self.path("accounts.json"), encoding="utf-8") as fh:
            saved = json.load(fh)["accounts"]["oa"]
        self.assertEqual(saved["options"]["source"], "usage")
        self.assertEqual(saved["collect_granularity"], "MONTH")
        # 采集目标使用账号级采集偏好（显式参数仍可覆盖）
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-test-key"}):
            targets = build_collect_targets(self.cfg)
            overridden = build_collect_targets(
                self.cfg, granularity="DAY", dimensions=["PROJECT_ID"]
            )
        self.assertEqual(targets[0].granularity, "MONTH")
        self.assertEqual(targets[0].dimensions, ["MODEL"])
        self.assertEqual(overridden[0].granularity, "DAY")
        self.assertEqual(overridden[0].dimensions, ["PROJECT_ID"])
        # 运行时 options 透传专属参数且不含账号级采集偏好元字段
        self.assertEqual(
            targets[0].options["base_url"], "https://gateway.example.invalid/v1"
        )
        self.assertNotIn("collect_granularity", targets[0].options)

    def test_integration_schema_mask_preserved_on_resave(self):
        from costhub.api import settings_service

        first = settings_service.upsert_integration(
            self.cfg,
            "custom_webhook",
            {
                "enabled": True,
                "url": "https://example.invalid/hook",
                "auth_type": "bearer",
                "auth_secret": "integration-secret-value",
                "batch_size": "10",
            },
        )
        masked = first["config"]["integrations"]["custom_webhook"]
        self.assertEqual(masked["auth_secret"], MASK)
        self.assertEqual(masked["batch_size"], 10)
        self.assertNotIn("integration-secret-value", json.dumps(first, ensure_ascii=False))
        settings_service.upsert_integration(
            self.cfg,
            "custom_webhook",
            {
                "enabled": True,
                "url": "https://example.invalid/hook",
                "auth_type": "bearer",
                "auth_secret": MASK,
            },
        )
        with open(self.config_path, encoding="utf-8") as fh:
            saved = json.load(fh)["integrations"]["custom_webhook"]
        self.assertEqual(saved["auth_secret"], "integration-secret-value")

    def test_switching_connector_does_not_inherit_old_options(self):
        from costhub.api import settings_service

        settings_service.upsert_account(
            self.cfg,
            "acc",
            {
                "connector": "openai",
                "credential_mode": "api_key_env",
                "api_key_env": "OPENAI_API_KEY",
                "base_url": "https://gateway.example.invalid/v1",
                "source": "usage",
                "limit": "25",
            },
        )
        settings_service.upsert_account(
            self.cfg,
            "acc",
            {
                "connector": "deepseek",
                "credential_mode": "api_key_env",
                "api_key_env": "DEEPSEEK_API_KEY",
            },
        )
        with open(self.path("accounts.json"), encoding="utf-8") as fh:
            saved = json.load(fh)["accounts"]["acc"]
        self.assertEqual(saved["connector"], "deepseek")
        options = saved.get("options") or {}
        self.assertNotIn("source", options)
        self.assertNotIn("limit", options)
        self.assertNotIn("base_url", saved)
        self.assertNotIn("source", saved)

    def test_clearing_number_option_reverts_to_default(self):
        from costhub.api import settings_service

        settings_service.upsert_account(
            self.cfg,
            "oa",
            {
                "connector": "openai",
                "credential_mode": "api_key_env",
                "api_key_env": "OPENAI_API_KEY",
                "limit": "25",
            },
        )
        settings_service.upsert_account(
            self.cfg,
            "oa",
            {
                "connector": "openai",
                "credential_mode": "api_key_env",
                "api_key_env": "OPENAI_API_KEY",
                "options": {"limit": None},
            },
        )
        with open(self.path("accounts.json"), encoding="utf-8") as fh:
            saved = json.load(fh)["accounts"]["oa"]
        self.assertNotIn("limit", saved.get("options") or {})
        self.assertNotIn("limit", saved)


class TestTargetsApi(_TempCase):
    def setUp(self):
        super().setUp()
        try:
            from fastapi.testclient import TestClient
        except ImportError:  # pragma: no cover - 可选依赖
            self.skipTest("缺少 fastapi")
        from costhub.api.app import create_app

        self.config_path = self.path("config.json")
        self.targets_file = self.path("targets.json")
        self.db_path = self.path("costhub.db")
        with open(self.config_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "db_path": self.db_path,
                    "accounts_file": self.path("accounts.json"),
                    "targets_file": self.targets_file,
                    "archive_dir": self.path("archive"),
                    "plugins": {"dir": self.path("plugins"), "enabled": True},
                },
                fh,
                ensure_ascii=False,
            )
        self.cfg = Config.load(self.config_path)
        self.client = TestClient(create_app(self.cfg))
        setup = self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "{{SECRET_9q5m9q5m}}"},
        )
        self.assertEqual(setup.status_code, 200, setup.text)
        hub = ExpenseHub(db_path=self.db_path, config=self.cfg.data)
        try:
            _insert_expenses(
                hub,
                [_make_expense("api-1", amount=12.0, amount_base=12.0)],
            )
        finally:
            hub.close()

    def test_targets_crud_masking_and_deliveries(self):
        empty = self.client.get("/api/targets")
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.json()["targets"], [])
        body = {
            "name": "金蝶凭证",
            "integration": "custom_webhook",
            "enabled": True,
            "scope": {
                "accounts": ["prod"],
                "vendors": [],
                "categories": [],
                "granularity": "DAY",
                "record_type": "detail",
            },
            "options": {
                "url": "https://kingdee.invalid/hook",
                "auth_type": "bearer",
                "auth_secret": "api-secret-value",
                "batch_size": "10",
                "field_mapping": {"txn": "transaction_id"},
            },
        }
        created = self.client.put("/api/targets/kingdee_cn", json=body)
        self.assertEqual(created.status_code, 200, created.text)
        self.assertNotIn("api-secret-value", created.text)
        target = created.json()["target"]
        self.assertEqual(target["id"], "kingdee_cn")
        self.assertEqual(target["options"]["auth_secret"], MASK)
        self.assertEqual(target["options"]["batch_size"], 10)
        self.assertEqual(target["scope"]["granularity"], "DAY")
        with open(self.targets_file, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(
            saved["targets"]["kingdee_cn"]["options"]["auth_secret"],
            "api-secret-value",
        )
        # 回传掩码保持原值
        updated = self.client.put(
            "/api/targets/kingdee_cn",
            json={
                "name": "金蝶凭证-改",
                "integration": "custom_webhook",
                "options": {
                    "url": "https://kingdee.invalid/hook",
                    "auth_type": "bearer",
                    "auth_secret": MASK,
                },
            },
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        with open(self.targets_file, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(
            saved["targets"]["kingdee_cn"]["options"]["auth_secret"],
            "api-secret-value",
        )
        self.assertEqual(saved["targets"]["kingdee_cn"]["name"], "金蝶凭证-改")
        # 推送并查投递记录
        fake = _FakePayloadCollector()
        with mock.patch(
            "costhub.integrations.custom_webhook.http_post_json",
            side_effect=fake,
        ):
            pushed = self.client.post(
                "/api/targets/kingdee_cn/push", json={"start": "", "end": ""}
            )
        self.assertEqual(pushed.status_code, 200, pushed.text)
        pushed_body = pushed.json()
        self.assertTrue(pushed_body["ok"])
        self.assertEqual(pushed_body["count"], 1)
        self.assertNotIn("api-secret-value", pushed.text)
        deliveries = self.client.get(
            "/api/deliveries", params={"target_id": "kingdee_cn"}
        )
        self.assertEqual(deliveries.status_code, 200)
        items = deliveries.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["status"], "ok")
        self.assertEqual(items[0]["integration"], "custom_webhook")
        # 重放不重复投递
        calls_before = len(fake.calls)
        replay = self.client.post("/api/targets/kingdee_cn/push", json={})
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json()["count"], 0)
        self.assertEqual(len(fake.calls), calls_before)
        deleted = self.client.delete("/api/targets/kingdee_cn")
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(self.client.get("/api/targets").json()["targets"], [])

    def test_account_schema_params_and_collect_preferences(self):
        resp = self.client.post(
            "/api/settings/accounts",
            json={
                "name": "oa",
                "connector": "openai",
                "credential_mode": "api_key_env",
                "api_key_env": "OPENAI_API_KEY",
                "base_url": "https://gateway.example.invalid/v1",
                "source": "usage",
                "limit": "25",
                "collect_granularity": "MONTH",
                "collect_dimensions": ["MODEL"],
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        account = resp.json()["accounts"][0]
        self.assertEqual(account["options"]["base_url"], "https://gateway.example.invalid/v1")
        self.assertEqual(account["options"]["limit"], 25)
        self.assertEqual(account["collect_granularity"], "MONTH")
        self.assertEqual(account["collect_dimensions"], ["MODEL"])
        with open(self.path("accounts.json"), encoding="utf-8") as fh:
            saved = json.load(fh)["accounts"]["oa"]
        self.assertEqual(saved["options"]["source"], "usage")
        self.assertEqual(saved["options"]["base_url"], "https://gateway.example.invalid/v1")
        self.assertEqual(saved["collect_granularity"], "MONTH")
        self.assertEqual(saved["collect_dimensions"], ["MODEL"])

    def test_meta_and_settings_expose_schema_and_delivery_mode(self):
        meta = self.client.get("/api/meta").json()
        custom = {i["name"]: i for i in meta["integrations"]}["custom_webhook"]
        self.assertEqual(custom["delivery_mode"], "append")
        self.assertTrue(custom["config_schema"])
        settings = self.client.get("/api/settings").json()
        meta_integrations = {
            i["name"]: i for i in settings["meta"]["integrations"]
        }
        self.assertIn("config_schema", meta_integrations["custom_tabular"])
        self.assertEqual(
            meta_integrations["custom_tabular"]["delivery_mode"], "snapshot"
        )
        connectors = {
            c["name"]: c for c in settings["meta"]["connectors"]
        }
        self.assertIn("config_schema", connectors["openai"])
        self.assertIn("capabilities", connectors["openai"])

    def test_targets_routes_require_login(self):
        from fastapi.testclient import TestClient
        from costhub.api.app import create_app

        anon = TestClient(create_app(self.cfg))
        for path in ("/api/targets", "/api/deliveries"):
            resp = anon.get(path)
            self.assertEqual(resp.status_code, 401, path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
