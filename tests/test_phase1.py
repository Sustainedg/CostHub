# -*- coding: utf-8 -*-
"""Phase 1 基础设施回归测试：迁移框架、统一流水线、入口作业、共享 HTTP。"""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from costhub.config import Config  # noqa: E402
from costhub.core.errors import ConnectorError  # noqa: E402
from costhub.core.models import (  # noqa: E402
    RECORD_TYPE_DETAIL,
    RECORD_TYPE_TOTAL,
    RawRecord,
)
from costhub.hub import db as hub_db  # noqa: E402
from costhub.hub import migrations  # noqa: E402
from costhub.hub.pipeline import IngestPipeline, RunContext  # noqa: E402
from costhub.hub.service import ExpenseHub  # noqa: E402


class _FakeResponse:
    def __init__(self, body):
        self._body = body if isinstance(body, bytes) else str(body).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def read(self):
        return self._body


class TestMigrations(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-migrations-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_empty_database_initializes_schema_version_once(self):
        conn = hub_db.connect(os.path.join(self.tmp, "empty.db"))
        try:
            self.assertEqual(migrations.MIGRATIONS[0][0], 1)
            self.assertTrue(
                [m[0] for m in migrations.MIGRATIONS]
                == sorted(m[0] for m in migrations.MIGRATIONS)
            )
            self.assertEqual(migrations.apply_migrations(conn), 3)
            self.assertEqual(migrations.apply_migrations(conn), 3)
            rows = conn.execute(
                "SELECT version, description, applied_at FROM schema_version"
            ).fetchall()
            self.assertEqual(len(rows), 3)
            self.assertEqual({r["version"] for r in rows}, {1, 2, 3})
            for row in rows:
                self.assertTrue(row["description"])
                self.assertTrue(row["applied_at"])
            tables = {
                r["name"]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            for table in (
                "schema_version",
                "expenses",
                "collect_runs",
                "bill_archives",
                "anomalies",
                "reconciliations",
                "users",
                "auth_sessions",
                "usage_facts",
                "balance_snapshots",
            ):
                self.assertIn(table, tables)
            run_cols = {
                r[1] for r in conn.execute("PRAGMA table_info(collect_runs)")
            }
            for col in ("source_id", "feed", "warnings_count", "error"):
                self.assertIn(col, run_cols)
            expense_cols = {
                r[1] for r in conn.execute("PRAGMA table_info(expenses)")
            }
            for col in (
                "source_id", "attributes", "ledger_status",
                "first_run_id", "last_run_id",
            ):
                self.assertIn(col, expense_cols)
        finally:
            conn.close()

    def test_old_database_columns_and_archive_index_upgrade_idempotently(self):
        path = os.path.join(self.tmp, "old.db")
        conn = hub_db.connect(path)
        try:
            conn.executescript(
                """
                CREATE TABLE collect_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    connector TEXT NOT NULL,
                    account TEXT NOT NULL DEFAULT '',
                    start_date TEXT NOT NULL DEFAULT '',
                    end_date TEXT NOT NULL DEFAULT '',
                    granularity TEXT NOT NULL DEFAULT 'DAY',
                    status TEXT NOT NULL DEFAULT 'ok',
                    message TEXT NOT NULL DEFAULT '',
                    inserted INTEGER NOT NULL DEFAULT 0,
                    updated INTEGER NOT NULL DEFAULT 0,
                    skipped INTEGER NOT NULL DEFAULT 0,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT NOT NULL DEFAULT '',
                    finished_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE bill_archives (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    account TEXT NOT NULL DEFAULT '',
                    period TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL DEFAULT 'raw',
                    file_path TEXT NOT NULL,
                    sha256 TEXT NOT NULL DEFAULT '',
                    record_count INTEGER NOT NULL DEFAULT 0,
                    amount_base REAL,
                    currency TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT ''
                );
                CREATE UNIQUE INDEX idx_archive_key
                    ON bill_archives(source, account, period, kind);
                INSERT INTO collect_runs (connector, account, status)
                    VALUES ('openai', 'prod', 'ok');
                INSERT INTO bill_archives
                    (source, account, period, kind, file_path)
                    VALUES ('openai', 'prod', '2026-12-01', 'raw', '/tmp/x.json');
                """
            )
            conn.commit()
        finally:
            conn.close()

        for _ in range(2):
            conn = hub_db.open_db(path)
            try:
                run_cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(collect_runs)")
                }
                archive_cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(bill_archives)")
                }
                index_sql = conn.execute(
                    "SELECT sql FROM sqlite_master"
                    " WHERE type='index' AND name='idx_archive_key'"
                ).fetchone()["sql"]
                version_rows = conn.execute(
                    "SELECT COUNT(*) c FROM schema_version"
                ).fetchone()["c"]
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) c FROM collect_runs").fetchone()["c"],
                    1,
                )
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) c FROM bill_archives").fetchone()["c"],
                    1,
                )
            finally:
                conn.close()
            for col in ("source_id", "feed", "warnings_count", "error"):
                self.assertIn(col, run_cols)
            self.assertIn("granularity", archive_cols)
            self.assertIn("granularity", index_sql)
            self.assertEqual(version_rows, 3)


class TestSharedHttp(unittest.TestCase):
    def setUp(self):
        from costhub.connectors import _http

        self.http = _http

    def _error(self, status=503, body=b'{"api_key":"secret-response-value"}', headers=None):
        return urllib.error.HTTPError(
            "https://api.example.com/v1/cost?api_key=secret-query-value",
            status,
            "Service Unavailable",
            headers or {},
            io.BytesIO(body),
        )

    def test_request_json_retries_429_with_retry_after(self):
        sleeps = []
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            if len(calls) == 1:
                raise self._error(status=429, headers={"Retry-After": "1.5"})
            return _FakeResponse(b'{"ok": true}')

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            payload = self.http.request_json(
                "GET",
                "https://api.example.com/v1/cost?api_key=secret-query-value",
                headers={"Authorization": "Bearer secret-header-value"},
                max_retries=2,
                sleep_fn=sleeps.append,
            )
        self.assertEqual(payload, {"ok": True})
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [1.5])
        self.assertEqual(calls[0].get_method(), "GET")

    def test_request_json_5xx_backoff_and_final_error_is_redacted(self):
        sleeps = []
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            raise self._error(status=503)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(ConnectorError) as ctx:
                self.http.request_json(
                    "POST",
                    "https://api.example.com/v1/cost?api_key=secret-query-value",
                    headers={"Authorization": "Bearer secret-header-value"},
                    body={"a": 1},
                    max_retries=2,
                    backoff_base=0.5,
                    sleep_fn=sleeps.append,
                )
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [0.5, 1.0])
        self.assertIsInstance(ctx.exception.__cause__, urllib.error.HTTPError)
        message = str(ctx.exception)
        self.assertIn("HTTP 503", message)
        self.assertIn("https://api.example.com/v1/cost", message)
        self.assertNotIn("secret-query-value", message)
        self.assertNotIn("secret-header-value", message)
        self.assertNotIn("secret-response-value", message)
        self.assertNotIn("Bearer", message)
        self.assertEqual(calls[0].data, b'{"a": 1}')

    def test_request_json_non_retry_status_fails_immediately(self):
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            raise self._error(status=401, body=b'{"error":"unauthorized"}')

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(ConnectorError) as ctx:
                self.http.request_json(
                    "GET",
                    "https://api.example.com/v1/cost?api_key=secret-query-value",
                    max_retries=3,
                    sleep_fn=lambda _s: None,
                )
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(ctx.exception.__cause__, urllib.error.HTTPError)

    def test_request_json_network_error_keeps_cause_and_masks_url(self):
        with mock.patch(
            "urllib.request.urlopen",
            side_effect=urllib.error.URLError("api_key=secret-value"),
        ):
            with self.assertRaises(ConnectorError) as ctx:
                self.http.request_json(
                    "GET",
                    "https://user:pass@api.example.com/v1/cost?api_key=secret-query-value",
                    max_retries=0,
                    sleep_fn=lambda _s: None,
                )
        self.assertIsInstance(ctx.exception.__cause__, urllib.error.URLError)
        message = str(ctx.exception)
        self.assertNotIn("secret-query-value", message)
        self.assertNotIn("pass@", message)
        self.assertNotIn("secret-value", message)

    def test_request_json_invalid_json_keeps_cause(self):
        with mock.patch(
            "urllib.request.urlopen",
            return_value=_FakeResponse(b"{not-json"),
        ):
            with self.assertRaises(ConnectorError) as ctx:
                self.http.request_json(
                    "GET", "https://api.example.com/v1/cost", max_retries=0
                )
        self.assertIsInstance(ctx.exception.__cause__, json.JSONDecodeError)

    def test_paginate_collects_all_pages_and_calls_truncate(self):
        pages = {None: ([1, 2], "p2"), "p2": ([3], None)}
        seen = []

        def fetch(cursor):
            seen.append(cursor)
            return pages[cursor]

        self.assertEqual(self.http.paginate(fetch, max_pages=5), [1, 2, 3])
        self.assertEqual(seen, [None, "p2"])

        truncated = []

        def endless(cursor):
            return ([cursor or "p1"], "next")

        items = self.http.paginate(
            endless, max_pages=2, on_truncate=truncated.append
        )
        self.assertEqual(items, ["p1", "next"])
        self.assertEqual(len(truncated), 1)

    def test_connector_http_wrappers_delegate_to_request_json(self):
        from costhub.connectors import aws, deepseek, openai, stripe

        cases = [
            (openai, "http_get_json", ("GET",)),
            (stripe, "http_get_json", ("GET",)),
            (deepseek, "_http_get_json", ("GET",)),
            (aws, "post_json", ("POST",)),
        ]
        for mod, name, expected in cases:
            with self.subTest(module=mod.__name__):
                with mock.patch.object(mod, "request_json", return_value={"ok": 1}) as req:
                    if name == "post_json":
                        out = mod.post_json("https://x.invalid/", {}, "{}")
                    else:
                        out = getattr(mod, name)("https://x.invalid/", {})
                    self.assertEqual(out, {"ok": 1})
                    self.assertEqual(req.call_args[0][0], expected[0])


class TestJobsAndPipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-phase1-")
        self.accounts_path = os.path.join(self.tmp, "accounts.json")
        with open(self.accounts_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "default": "prod",
                    "accounts": {
                        "prod": {
                            "connector": "openai",
                            "api_key": "phase1-secret-key",
                        },
                        "awsacc": {
                            "connector": "aws",
                            "access_key_id": "phase1-ak",
                            "access_key_secret": "phase1-sk",
                        },
                        "saasacc": {
                            "connector": "saas",
                            "fixed_cost": "10",
                            "app": "notion",
                            "billing_cycle": "monthly",
                        },
                    },
                },
                fh,
            )
        self.cfg = Config.load("__no_such_config__.json")
        self.cfg.data["db_path"] = os.path.join(self.tmp, "costhub.db")
        self.cfg.data["archive_dir"] = os.path.join(self.tmp, "archive")
        self.cfg.data["accounts_file"] = self.accounts_path

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_build_collect_targets_and_split_span(self):
        from costhub.jobs import build_collect_targets, split_date_span

        targets = build_collect_targets(
            self.cfg,
            accounts=["prod"],
            start="2026-12-01",
            end="2026-12-31",
            granularity="MONTH",
            dimensions=["MODEL"],
        )
        self.assertEqual(len(targets), 1)
        target = targets[0]
        self.assertEqual(target.account, "prod")
        self.assertEqual(target.connector, "openai")
        self.assertEqual(target.granularity, "MONTH")
        self.assertEqual(target.dimensions, ["MODEL"])
        self.assertEqual(target.start, "2026-12-01")
        self.assertEqual(target.end, "2026-12-31")
        self.assertEqual(
            target.options["credentials"]["api_key"], "phase1-secret-key"
        )
        self.assertEqual(target.options["account"], "prod")

        all_targets = build_collect_targets(self.cfg)
        self.assertEqual(
            {t.account for t in all_targets}, {"prod", "awsacc", "saasacc"}
        )

        errors = []
        bad = build_collect_targets(
            self.cfg, accounts=["missing"], strict=False, errors=errors
        )
        self.assertEqual(bad, [])
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["status"], "failed")
        self.assertNotIn("phase1-secret-key", errors[0]["message"])

        chunks = split_date_span(
            "2026-10-15", "2026-12-05", "MONTH", max_months=1
        )
        self.assertEqual(
            chunks,
            [
                ("2026-10-01", "2026-10-31"),
                ("2026-11-01", "2026-11-30"),
                ("2026-12-01", "2026-12-05"),
            ],
        )
        with self.assertRaises(ValueError):
            split_date_span("2026-12-05", "2026-10-15", "DAY")

    def test_run_collect_targets_returns_results_and_isolates_failures(self):
        from costhub import jobs
        from costhub.jobs import CollectTarget, run_collect_targets

        captured = []

        class FakeResult:
            def to_dict(self):
                return {
                    "expense_count": 2,
                    "raw_count": 3,
                    "inserted": 1,
                    "updated": 1,
                    "duplicates": 0,
                    "cleaned": 0,
                    "amount_base": 12.5,
                    "base_currency": "CNY",
                    "anomalies": 0,
                    "reconcile_mismatch": 0,
                    "warnings": ["warn"],
                }

        class FakeHub:
            def __init__(self, db_path, config):
                self.db_path = db_path
                self.config = config

            def collect(self, **kwargs):
                captured.append(kwargs)
                if kwargs["account"] == "bad":
                    raise ConnectorError(
                        "HTTP 500 https://api.example.com/v1/cost?api_key=phase1-secret-key"
                    )
                return FakeResult()

            def close(self):
                captured.append({"closed": True})

        targets = [
            CollectTarget(
                account="good",
                connector="openai",
                options={"credentials": {"api_key": "secret"}},
                start="2026-12-01",
                end="2026-12-01",
                granularity="DAY",
            ),
            CollectTarget(
                account="bad",
                connector="openai",
                options={},
                start="2026-12-01",
                end="2026-12-01",
                granularity="DAY",
            ),
        ]
        with mock.patch.object(jobs, "ExpenseHub", FakeHub):
            results = run_collect_targets(self.cfg, targets, archive=False)
        self.assertEqual(len(results), 2)
        good, bad = results
        self.assertEqual(good["status"], "ok")
        self.assertEqual(good["records"], 2)
        self.assertEqual(good["account"], "good")
        self.assertEqual(bad["status"], "failed")
        self.assertEqual(bad["records"], 0)
        self.assertNotIn("phase1-secret-key", bad["message"])
        self.assertFalse(captured[0]["archive"])
        self.assertEqual(captured[0]["granularity"], "DAY")
        self.assertTrue(any(c.get("closed") for c in captured))

    def test_run_collect_targets_end_to_end_writes_pipeline_and_run_log(self):
        from costhub.jobs import build_collect_targets, run_collect_targets

        targets = build_collect_targets(
            self.cfg,
            accounts=["saasacc"],
            start="2026-12-01",
            end="2026-12-31",
            granularity="MONTH",
        )
        results = run_collect_targets(self.cfg, targets, archive=False)
        self.assertEqual(results[0]["status"], "ok")
        self.assertEqual(results[0]["inserted"], 1)
        hub = ExpenseHub(
            db_path=self.cfg.db_path, config=self.cfg.data
        )
        try:
            rows = hub.conn.execute(
                "SELECT * FROM collect_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertEqual(rows["status"], "ok")
            self.assertEqual(rows["connector"], "saas")
            self.assertEqual(rows["account"], "saasacc")
            self.assertEqual(rows["source_id"], "saas:saasacc")
            self.assertIn("warnings_count", rows.keys())
            self.assertEqual(rows["error"], "")
            self.assertEqual(rows["inserted"], 1)
            self.assertEqual(len(hub.records()), 1)
        finally:
            hub.close()

    def test_pipeline_run_context_populates_and_finishes_run(self):
        hub = ExpenseHub(db_path=self.cfg.db_path, config=self.cfg.data)
        try:
            ctx = RunContext(
                connector="aliyun_bailian",
                account="prod",
                start="2026-12-01",
                end="2026-12-01",
                granularity="DAY",
                raw_records=[
                    RawRecord(
                        connector="aliyun_bailian",
                        vendor="aliyun_bailian",
                        account="prod",
                        occurred_at="2026-12-01",
                        amount=10.0,
                        currency="CNY",
                        transaction_id="p1-1",
                    ),
                    RawRecord(
                        connector="aliyun_bailian",
                        vendor="aliyun_bailian",
                        account="prod",
                        occurred_at="2026-12-01",
                        amount=40.0,
                        currency="CNY",
                        transaction_id="p1-2",
                    ),
                    RawRecord(
                        connector="aliyun_bailian",
                        vendor="aliyun_bailian",
                        account="prod",
                        occurred_at="2026-12-01",
                        amount=50.0,
                        currency="CNY",
                        record_type=RECORD_TYPE_TOTAL,
                        transaction_id="p1-total",
                    ),
                    RawRecord(
                        connector="aliyun_bailian",
                        vendor="aliyun_bailian",
                        account="prod",
                        occurred_at="2026-12-01",
                        amount=1.0,
                        currency="ZZZ",
                        transaction_id="p1-bad",
                    ),
                ],
                archive=False,
            )
            result = IngestPipeline(hub).run(ctx)
            self.assertIsNotNone(ctx.run_id)
            self.assertEqual(result.inserted, 3)
            self.assertEqual(len(ctx.expenses), 3)
            self.assertEqual(result.amount_base, 50.0)
            self.assertEqual(result.reconcile_ok, 1)
            self.assertTrue(any("标准化第 4 条记录" in w for w in result.warnings))
            row = hub.conn.execute(
                "SELECT * FROM collect_runs WHERE id=?", (ctx.run_id,)
            ).fetchone()
            self.assertEqual(row["status"], "ok")
            self.assertEqual(row["source_id"], "aliyun_bailian:prod")
            self.assertEqual(row["warnings_count"], len(result.warnings))
            self.assertEqual(row["finished_at"] != "", True)
        finally:
            hub.close()

    def test_api_collect_one_delegates_to_jobs(self):
        from costhub.api.app import _collect_one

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

        seen = {}

        def fake_collect(*args, **kwargs):
            seen.update(kwargs)
            return FakeResult()

        with mock.patch(
            "costhub.hub.ExpenseHub.collect", side_effect=fake_collect
        ):
            body = _collect_one(
                self.cfg,
                "prod",
                None,
                "2026-12-01",
                "2026-12-31",
                "MONTH",
                ["MODEL"],
            )
        self.assertEqual(body["status"], "ok")
        self.assertEqual(seen["connector"], "openai")
        self.assertEqual(seen["granularity"], "MONTH")
        self.assertEqual(seen["dimensions"], ["MODEL"])
        self.assertEqual(
            seen["connector_options"]["credentials"]["api_key"],
            "phase1-secret-key",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
