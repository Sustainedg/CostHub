# -*- coding: utf-8 -*-
"""Phase 2 验收测试：多厂商数据模型、事实分表、身份作用域、快照替换与设置页解耦。

覆盖任务计划 Phase 2 验收点：
  * v2 迁移：空库初始化 / 从 v1 升级 / 重复执行幂等；
  * OpenAI usage 落 ``usage_facts``、DeepSeek balance 落 ``balance_snapshots``，
    不再污染 ``expenses`` / ``reconciliations`` / ``anomalies``；
  * 两个 SaaS 账号导入相同交易号互不覆盖（``txn_scope=account``）；
  * ``full_snapshot=True`` 连接器重采后旧行 ``superseded``，统计只看活跃行；
  * 核对与异常检测改为查库重算（合计/明细分两次采不再误报）；
  * 连接器能力元数据声明与设置页元数据驱动的 AK/SK 环境变量凭证。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from costhub.config import Config  # noqa: E402
from costhub.connectors.deepseek import parse_balance_response  # noqa: E402
from costhub.connectors.openai import parse_usage_response  # noqa: E402
from costhub.core.models import (  # noqa: E402
    FACT_KIND_BALANCE,
    FACT_KIND_USAGE,
    RECORD_TYPE_DETAIL,
    RECORD_TYPE_TOTAL,
    RawRecord,
)
from costhub.hub import db as hub_db  # noqa: E402
from costhub.hub import migrations  # noqa: E402
from costhub.hub.service import ExpenseHub  # noqa: E402

UNIX_2026_12_01 = 1796083200


def _make_raw(**kwargs) -> RawRecord:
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
    return RawRecord(**base)


class _TempHub:
    """临时目录 + Hub 的上下文管理器。"""

    def __enter__(self) -> ExpenseHub:
        self.tmp = tempfile.mkdtemp(prefix="costhub-phase2-")
        self.hub = ExpenseHub(
            db_path=os.path.join(self.tmp, "c.db"),
            config={"archive_dir": os.path.join(self.tmp, "archive")},
        )
        return self.hub

    def __exit__(self, *exc) -> None:
        self.hub.close()
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestMigrationsV2(unittest.TestCase):
    """v2 迁移：空库 / v1 升级 / 重复执行。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="costhub-mig2-")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _tables(self, conn):
        return {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }

    def _columns(self, conn, table):
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}

    def test_empty_database_builds_v2(self):
        conn = hub_db.connect(os.path.join(self.tmp, "empty.db"))
        try:
            self.assertEqual(migrations.apply_migrations(conn), 3)
            self.assertEqual(migrations.apply_migrations(conn), 3)  # 幂等
            tables = self._tables(conn)
            self.assertIn("usage_facts", tables)
            self.assertIn("balance_snapshots", tables)
            cols = self._columns(conn, "expenses")
            for col in (
                "source_id",
                "attributes",
                "ledger_status",
                "first_run_id",
                "last_run_id",
            ):
                self.assertIn(col, cols)
            index_sql = conn.execute(
                "SELECT sql FROM sqlite_master"
                " WHERE type='index' AND name='idx_expenses_source_status'"
            ).fetchone()
            self.assertIsNotNone(index_sql)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) c FROM schema_version").fetchone()["c"], 3
            )
        finally:
            conn.close()

    def test_v1_database_upgrades_to_v2_once(self):
        path = os.path.join(self.tmp, "v1.db")
        conn = hub_db.connect(path)
        try:
            # 只跑 v1，模拟旧库；并登记版本 1。
            migrations._migrate_v1(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_version"
                " (version INTEGER PRIMARY KEY, description TEXT, applied_at TEXT)"
            )
            conn.execute(
                "INSERT INTO schema_version (version, description, applied_at)"
                " VALUES (1, 'v1', '2026-01-01T00:00:00Z')"
            )
            conn.commit()
            self.assertNotIn("source_id", self._columns(conn, "expenses"))
            self.assertNotIn("usage_facts", self._tables(conn))
            # 升级到最新结构
            self.assertEqual(migrations.apply_migrations(conn), 3)
            self.assertIn("source_id", self._columns(conn, "expenses"))
            self.assertIn("usage_facts", self._tables(conn))
            self.assertEqual(migrations.apply_migrations(conn), 3)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) c FROM schema_version").fetchone()["c"], 3
            )
        finally:
            conn.close()


class TestFactKindSplit(unittest.TestCase):
    """用量 / 余额分表，不污染费用主表与对账。"""

    def test_openai_usage_goes_to_usage_facts_only(self):
        records = parse_usage_response(
            {
                "data": [
                    {
                        "start_time": UNIX_2026_12_01,
                        "end_time": UNIX_2026_12_01 + 86400,
                        "results": [
                            {
                                "id": "usage-1",
                                "model": "gpt-4o",
                                "input_tokens": 100,
                                "output_tokens": 50,
                                "num_model_requests": 3,
                            }
                        ],
                    }
                ]
            },
            account="org",
        )
        self.assertTrue(records)
        self.assertTrue(all(r.kind == FACT_KIND_USAGE for r in records))
        with _TempHub() as hub:
            result = hub.import_records(records, source="openai", account="org", archive=False)
            self.assertEqual(result.usage_count, 1)
            self.assertEqual(result.expense_count, 0)
            self.assertEqual(
                hub.conn.execute("SELECT COUNT(*) c FROM usage_facts").fetchone()["c"], 1
            )
            self.assertEqual(
                hub.conn.execute("SELECT COUNT(*) c FROM expenses").fetchone()["c"], 0
            )
            self.assertEqual(
                hub.conn.execute("SELECT COUNT(*) c FROM reconciliations").fetchone()["c"], 0
            )

    def test_deepseek_balance_goes_to_balance_snapshots_only(self):
        records = parse_balance_response(
            {"balance_infos": [{"currency": "CNY", "total_balance": "100.00"}]},
            account="ds",
            occurred_at="2026-12-01",
        )
        self.assertTrue(records)
        self.assertTrue(all(r.kind == FACT_KIND_BALANCE for r in records))
        with _TempHub() as hub:
            result = hub.import_records(records, source="deepseek", account="ds", archive=False)
            self.assertEqual(result.balance_count, 1)
            self.assertEqual(result.expense_count, 0)
            self.assertEqual(
                hub.conn.execute("SELECT COUNT(*) c FROM balance_snapshots").fetchone()["c"], 1
            )
            self.assertEqual(
                hub.conn.execute("SELECT COUNT(*) c FROM expenses").fetchone()["c"], 0
            )
            # 余额不是费用：不得产生对账/异常误报
            self.assertEqual(
                hub.conn.execute("SELECT COUNT(*) c FROM reconciliations").fetchone()["c"], 0
            )
            self.assertEqual(
                hub.conn.execute("SELECT COUNT(*) c FROM anomalies").fetchone()["c"], 0
            )


class TestSignatureScope(unittest.TestCase):
    """``txn_scope=account``：跨账号相同交易号互不覆盖。"""

    def test_two_saas_accounts_same_invoice_stay_separate(self):
        records = [
            _make_raw(connector="saas", vendor="saas", account="a", transaction_id="INV-001"),
            _make_raw(connector="saas", vendor="saas", account="b", transaction_id="INV-001"),
        ]
        with _TempHub() as hub:
            result = hub.import_records(records, source="saas", account="a", archive=False)
            self.assertEqual(result.inserted, 2)
            rows = hub.conn.execute(
                "SELECT account, transaction_id, source_id FROM expenses WHERE source='saas'"
            ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual({r["account"] for r in rows}, {"a", "b"})
            self.assertEqual(
                {r["transaction_id"] for r in rows}, {"a:INV-001", "b:INV-001"}
            )


class TestSnapshotReplacement(unittest.TestCase):
    """``full_snapshot=True`` 时旧行 superseded，统计只看活跃行。"""

    class _FakeSnapshotConnector:
        name = "aws"
        account = "acc"
        warnings = []
        full_snapshot = True

        def __init__(self, batch):
            self.batch = batch

        def requested_dimensions(self, dims=None):
            return []

        def collect(self, start, end, granularity="DAY", dimensions=None):
            return [
                RawRecord(
                    connector="aws",
                    vendor="aws",
                    account="acc",
                    occurred_at=start,
                    amount=amount,
                    currency="USD",
                    transaction_id=txn,
                )
                for txn, amount in self.batch
            ]

    def test_missing_rows_are_superseded_and_stats_use_active_only(self):
        with _TempHub() as hub:
            hub.collect(
                self._FakeSnapshotConnector([("t1", 1.0), ("t2", 2.0)]),
                account="acc",
                start="2026-12-01",
                end="2026-12-01",
                archive=False,
            )
            self.assertEqual(len(hub.records(record_type="")), 2)

            result = hub.collect(
                self._FakeSnapshotConnector([("t1", 1.0)]),
                account="acc",
                start="2026-12-01",
                end="2026-12-01",
                archive=False,
            )
            self.assertGreaterEqual(result.cleaned, 1)
            self.assertEqual(len(hub.records(record_type="")), 1)
            # 统计只算最新活跃行
            self.assertAlmostEqual(hub.summary()["total_amount_base"], 7.1, places=6)
            # 审计可见被替换的旧行
            superseded = hub.conn.execute(
                "SELECT COUNT(*) c FROM expenses WHERE ledger_status='superseded'"
            ).fetchone()["c"]
            self.assertEqual(superseded, 1)
            audit = hub.records(record_type="", include_superseded=True)
            self.assertEqual(len(audit), 2)


class TestRecomputeFromDb(unittest.TestCase):
    """核对/异常查库重算：合计与明细分两次采不再误报。"""

    def test_total_arriving_later_resolves_missing_total(self):
        with _TempHub() as hub:
            first = hub.import_records(
                [
                    _make_raw(transaction_id="d1", amount=6.0),
                    _make_raw(transaction_id="d2", amount=4.0),
                ],
                source="aliyun_bailian",
                account="prod",
                archive=False,
            )
            self.assertEqual(first.reconcile_missing, 1)
            self.assertIn("missing_total", {a["kind"] for a in hub.anomalies()})

            second = hub.import_records(
                [_make_raw(transaction_id="t1", amount=10.0, record_type=RECORD_TYPE_TOTAL)],
                source="aliyun_bailian",
                account="prod",
                archive=False,
            )
            self.assertEqual(second.reconcile_missing, 0)
            self.assertEqual(second.reconcile_ok, 1)
            self.assertEqual({a["kind"] for a in hub.anomalies()}, set())


class TestConnectorSemantics(unittest.TestCase):
    """连接器声明多厂商语义与凭证模式，并在元数据中可见。"""

    def test_connector_metadata_declares_phase2_semantics(self):
        from costhub.connectors import CONNECTORS

        for name in ("aliyun_bailian", "aws", "openai", "deepseek", "saas"):
            meta = CONNECTORS.get(name).metadata()
            self.assertIn("txn_scope", meta)
            self.assertIn("full_snapshot", meta)
            self.assertIn("dimension_mapping", meta)
            self.assertIn("credential_modes", meta)
            self.assertTrue({m["mode"] for m in meta["credential_modes"]})

        self.assertEqual(CONNECTORS.get("saas").metadata()["txn_scope"], "account")
        self.assertTrue(CONNECTORS.get("aws").metadata()["full_snapshot"])
        self.assertTrue(CONNECTORS.get("aliyun_bailian").metadata()["full_snapshot"])
        self.assertEqual(CONNECTORS.get("aliyun_bailian").metadata()["txn_scope"], "global")

        aws_modes = {m["mode"] for m in CONNECTORS.get("aws").metadata()["credential_modes"]}
        self.assertEqual(aws_modes, {"ak_env", "ak"})
        bailian_modes = {
            m["mode"] for m in CONNECTORS.get("aliyun_bailian").metadata()["credential_modes"]
        }
        self.assertTrue({"env", "profile", "ini", "ak"}.issubset(bailian_modes))


class TestAttributesMapping(unittest.TestCase):
    """L2 按 dimension_mapping 生成规范属性，业务账本优先读 attributes。"""

    def test_bailian_dimensions_become_attributes(self):
        with _TempHub() as hub:
            hub.import_records(
                [
                    _make_raw(
                        transaction_id="attr-1",
                        dimensions={
                            "API_KEY_ID": "sk-1",
                            "MAAS_TYPE": "inference",
                            "BASE_MODEL": "qwen-max",
                            "BUSINESS_REGION": "cn-beijing",
                        },
                    )
                ],
                source="aliyun_bailian",
                account="prod",
                archive=False,
            )
            exp = hub.records(source="aliyun_bailian")[0]
            self.assertEqual(exp.attributes.get("api_key"), "sk-1")
            self.assertEqual(exp.attributes.get("model"), "qwen-max")
            self.assertEqual(exp.attributes.get("service"), "inference")
            self.assertEqual(exp.attributes.get("region"), "cn-beijing")
            from costhub.core.models import expense_business_fields

            biz = expense_business_fields(exp)
            self.assertEqual(biz["api_key"], "sk-1")
            self.assertEqual(biz["maas_type"], "inference")


class TestSettingsMetadataDrivenCredentials(unittest.TestCase):
    """设置页不再对百炼特判：AWS 等 AK/SK 连接器可配置环境变量凭证。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="costhub-settings2-")
        self.accounts_file = os.path.join(self.tmp, "accounts.json")
        self.cfg = Config.load("__no_such_config__.json")
        self.cfg.data["accounts_file"] = self.accounts_file

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_aws_ak_env_account_saved_and_masked(self):
        from costhub.api import settings_service

        result = settings_service.upsert_account(
            self.cfg,
            "awsacc",
            {
                "connector": "aws",
                "credential_mode": "ak_env",
                "access_key_id_env": "AWS_ACCESS_KEY_ID",
                "access_key_secret_env": "AWS_SECRET_ACCESS_KEY",
                "region": "us-east-1",
            },
        )
        self.assertEqual(result["connector"], "aws")
        self.assertEqual(result["credential_mode"], "ak_env")
        self.assertEqual(result["access_key_id_env"], "AWS_ACCESS_KEY_ID")
        self.assertEqual(result["access_key_secret_env"], "AWS_SECRET_ACCESS_KEY")
        with open(self.accounts_file, encoding="utf-8") as fh:
            saved = json.load(fh)
        spec = saved["accounts"]["awsacc"]
        self.assertEqual(spec["access_key_id_env"], "AWS_ACCESS_KEY_ID")
        self.assertEqual(spec["access_key_secret_env"], "AWS_SECRET_ACCESS_KEY")
        rendered = json.dumps(result, ensure_ascii=False) + json.dumps(saved, ensure_ascii=False)
        self.assertNotIn("SECRET_KEY_VALUE", rendered)

    def test_settings_meta_exposes_credential_modes(self):
        from costhub.api import settings_service

        view = settings_service.get_settings(self.cfg)
        modes_map = view["meta"]["connector_credential_modes"]
        self.assertEqual(set(modes_map["aws"]), {"ak_env", "ak"})
        self.assertTrue(
            {"env", "profile", "ini", "ak"}.issubset(set(modes_map["aliyun_bailian"]))
        )

    def test_bailian_ak_mode_still_supported(self):
        from costhub.api import settings_service

        result = settings_service.upsert_account(
            self.cfg,
            "bailian",
            {
                "connector": "aliyun_bailian",
                "credential_mode": "ak",
                "access_key_id": "synthetic-ak-id",
                "access_key_secret": "synthetic-ak-secret",
            },
        )
        self.assertEqual(result["credential_mode"], "ak")
        self.assertEqual(result["access_key_secret"], "••••••")


class TestBusinessFieldPriority(unittest.TestCase):
    """expense_business_fields：raw/维度展示名优先，attrs 不覆盖产品名。"""

    def _exp(self, **kwargs):
        from costhub.core.models import Expense

        base = dict(
            transaction_id="t",
            source="aliyun_bailian",
            vendor="aliyun_bailian",
            account="prod",
            occurred_at="2026-12-01T00:00:00Z",
            period="2026-12-01",
            granularity="DAY",
            record_type=RECORD_TYPE_DETAIL,
            amount=1.0,
            currency="CNY",
            amount_base=1.0,
            base_currency="CNY",
            exchange_rate=1.0,
        )
        base.update(kwargs)
        return Expense(**base)

    def test_raw_display_names_win_over_attributes(self):
        from costhub.core.models import expense_business_fields

        exp = self._exp(
            item="attr-item",
            attributes={"service": "attr-service", "model": "attr-model", "project": "proj-x"},
            raw={"maas_type_name": "raw-maas", "base_model_name": "raw-model"},
        )
        fields = expense_business_fields(exp)
        self.assertEqual(fields["maas_type"], "raw-maas")
        self.assertEqual(fields["name"], "raw-model")

    def test_dimension_display_name_beats_attributes(self):
        from costhub.core.models import expense_business_fields

        exp = self._exp(
            item="x",
            dimensions={"MAAS_TYPE_NAME": "dim-maas", "BASE_MODEL_NAME": "dim-model"},
            attributes={"service": "attr-service", "model": "attr-model"},
        )
        fields = expense_business_fields(exp)
        self.assertEqual(fields["maas_type"], "dim-maas")
        self.assertEqual(fields["name"], "dim-model")

    def test_attributes_do_not_override_item_name_and_sku_fallback(self):
        from costhub.core.models import expense_business_fields

        # attrs.project 不得覆盖产品名 item
        exp = self._exp(item="产品项", attributes={"project": "P1"})
        self.assertEqual(expense_business_fields(exp)["name"], "产品项")

        # item 为空时回落 attrs.model / attrs.sku
        exp2 = self._exp(item="", attributes={"model": "m-1"})
        self.assertEqual(expense_business_fields(exp2)["name"], "m-1")
        exp3 = self._exp(item="", attributes={"sku": "sku-1"})
        self.assertEqual(expense_business_fields(exp3)["name"], "sku-1")

    def test_maas_type_falls_back_to_attributes_service(self):
        from costhub.core.models import expense_business_fields

        exp = self._exp(item="x", attributes={"service": "inference"})
        self.assertEqual(expense_business_fields(exp)["maas_type"], "inference")


class _MonthSnapshotConnector:
    name = "aws"
    account = "acc"
    full_snapshot = True

    def __init__(self, batch, warnings=None):
        self.batch = batch
        self.warnings = list(warnings or [])

    def requested_dimensions(self, dims=None):
        return []

    def collect(self, start, end, granularity="DAY", dimensions=None):
        return [
            RawRecord(
                connector="aws",
                vendor="aws",
                account="acc",
                occurred_at="2026-12-01",
                amount=amount,
                currency="USD",
                transaction_id=txn,
                granularity=granularity,
            )
            for txn, amount in self.batch
        ]


class TestSnapshotWindowAndWarnings(unittest.TestCase):
    """MONTH 窗口规整 + 有 warning 时禁止快照替换。"""

    def test_month_window_is_normalized_to_first_day(self):
        with _TempHub() as hub:
            hub.collect(
                _MonthSnapshotConnector([("t1", 1.0), ("t2", 2.0)]),
                account="acc",
                start="2026-12-01",
                end="2026-12-31",
                granularity="MONTH",
                archive=False,
            )
            # 第二次窗口从 12-15 开始；若不规整成 12-01，period=2026-12-01 的旧行不会被替换
            result = hub.collect(
                _MonthSnapshotConnector([("t1", 1.0)]),
                account="acc",
                start="2026-12-15",
                end="2026-12-31",
                granularity="MONTH",
                archive=False,
            )
            self.assertGreaterEqual(result.cleaned, 1)
            self.assertEqual(len(hub.records(record_type="", granularity="MONTH")), 1)

    def test_warnings_disable_snapshot_replacement(self):
        with _TempHub() as hub:
            hub.collect(
                _MonthSnapshotConnector([("t1", 1.0), ("t2", 2.0)]),
                account="acc",
                start="2026-12-01",
                end="2026-12-31",
                granularity="MONTH",
                archive=False,
            )
            result = hub.collect(
                _MonthSnapshotConnector([("t1", 1.0)], warnings=["翻页达到上限，结果可能截断"]),
                account="acc",
                start="2026-12-01",
                end="2026-12-31",
                granularity="MONTH",
                archive=False,
            )
            self.assertEqual(result.cleaned, 0)
            # 旧行未被误删，仍保留两条活跃行
            self.assertEqual(len(hub.records(record_type="", granularity="MONTH")), 2)


class TestSettingsModeValidation(unittest.TestCase):
    """凭证模式必须在连接器允许范围内；env 模式不继承旧明文密钥。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="costhub-mode-")
        self.accounts_file = os.path.join(self.tmp, "accounts.json")
        self.cfg = Config.load("__no_such_config__.json")
        self.cfg.data["accounts_file"] = self.accounts_file

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_rejects_mode_outside_connector_declared_modes(self):
        from costhub.api import settings_service

        with self.assertRaises(settings_service.SettingsError):
            settings_service.upsert_account(
                self.cfg,
                "awsbad",
                {"connector": "aws", "credential_mode": "profile", "profile": "x"},
            )
        with self.assertRaises(settings_service.SettingsError):
            settings_service.upsert_account(
                self.cfg,
                "oabad",
                {"connector": "openai", "credential_mode": "ak", "access_key_id": "a", "access_key_secret": "b"},
            )

    def test_api_key_env_does_not_inherit_old_plaintext(self):
        from costhub.api import settings_service

        settings_service.upsert_account(
            self.cfg,
            "oa",
            {"connector": "openai", "credential_mode": "api_key", "api_key": "plain-secret-key"},
        )
        settings_service.upsert_account(
            self.cfg,
            "oa",
            {"connector": "openai", "credential_mode": "api_key_env", "api_key_env": "OPENAI_API_KEY"},
        )
        with open(self.accounts_file, encoding="utf-8") as fh:
            spec = json.load(fh)["accounts"]["oa"]
        self.assertEqual(spec["api_key_env"], "OPENAI_API_KEY")
        self.assertNotIn("api_key", spec)


if __name__ == "__main__":
    unittest.main(verbosity=2)
