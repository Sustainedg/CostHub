# -*- coding: utf-8 -*-
"""Phase 6 验收测试：火山引擎连接器（Volc-SigV4 / 跨月拆窗 / 翻页 / 契约）。"""

from __future__ import annotations

import io
import json
import os
import sys
import unittest
import urllib.error
from datetime import datetime, timezone
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for _p in (_ROOT, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from connector_contract import CONTRACT_SECRET, ConnectorContractMixin  # noqa: E402
from costhub.accounts import AccountError, connector_options  # noqa: E402
from costhub.connectors import CONNECTORS, create_connector, list_connectors  # noqa: E402
from costhub.connectors import volcengine as volc_mod  # noqa: E402
from costhub.connectors.volcengine import (  # noqa: E402
    VolcengineConnector,
    build_volc_signed_headers,
    map_billing_mode,
    parse_volcengine_items,
)
from costhub.core.errors import ConnectorError, CredentialError  # noqa: E402
from costhub.core.timewindow import split_month_windows  # noqa: E402


def _payload(items, total=None):
    result = {"List": list(items)}
    if total is not None:
        result["Total"] = total
    return {"ResponseMetadata": {"RequestId": "req-1"}, "Result": result}


class TestVolcSigning(unittest.TestCase):
    """Volc-SigV4 签名算法确定性与头格式。"""

    def test_signed_headers_are_deterministic(self):
        now = datetime(2026, 12, 1, 8, 9, 10, tzinfo=timezone.utc)
        url = "https://billing.volcengineapi.com/?Action=ListBillDetail&Version=2022-01-01"
        body = '{"BillPeriod": "2026-12", "GroupPeriod": 1, "Limit": 300, "Offset": 0}'
        kwargs = dict(
            method="POST",
            url=url,
            body=body,
            access_key_id="volc-ak-test",
            access_key_secret="sk-test",
            region="cn-beijing",
            now=now,
        )
        first = build_volc_signed_headers(**kwargs)
        second = build_volc_signed_headers(**kwargs)
        self.assertEqual(first["Authorization"], second["Authorization"])
        self.assertEqual(
            first["Authorization"],
            (
                f"HMAC-SHA256 Credential={kwargs['access_key_id']}"
                "/20261201/cn-beijing/billing/request, "
                "SignedHeaders=content-type;host;x-content-sha256;x-date, "
                "Signature=a5542bd76d398dc438e972d1793d84f2a429b3b16c2eced131fd89e9160542fa"
            ),
        )
        self.assertEqual(first["x-date"], "20261201T080910Z")
        self.assertEqual(first["host"], "billing.volcengineapi.com")
        self.assertNotIn("sk-test", json.dumps(first, ensure_ascii=False))

    def test_signature_changes_with_body(self):
        now = datetime(2026, 12, 1, 8, 9, 10, tzinfo=timezone.utc)
        url = "https://billing.volcengineapi.com/?Action=ListBillDetail&Version=2022-01-01"
        a = build_volc_signed_headers(
            "POST", url, '{"Offset": 0}', "AK", "SK", now=now
        )
        b = build_volc_signed_headers(
            "POST", url, '{"Offset": 300}', "AK", "SK", now=now
        )
        self.assertNotEqual(a["Authorization"], b["Authorization"])
        self.assertNotEqual(a["x-content-sha256"], b["x-content-sha256"])


class TestMonthWindows(unittest.TestCase):
    def test_cross_month_split(self):
        self.assertEqual(
            split_month_windows("2026-10-15", "2026-12-05"),
            [
                ("2026-10", "2026-10-15", "2026-10-31"),
                ("2026-11", "2026-11-01", "2026-11-30"),
                ("2026-12", "2026-12-01", "2026-12-05"),
            ],
        )

    def test_invalid_window_raises(self):
        with self.assertRaises(ValueError):
            split_month_windows("2026-12-05", "2026-10-15")


class TestVolcCredentials(unittest.TestCase):
    def test_explicit_env_and_plain_credentials(self):
        with mock.patch.dict(
            os.environ,
            {
                "VOLCENGINE_ACCESS_KEY_ID": "volc-env-ak",
                "VOLCENGINE_ACCESS_KEY_SECRET": "volc-env-sk",
            },
            clear=True,
        ):
            resolved = VolcengineConnector.resolve_credentials(
                {
                    "access_key_id_env": "VOLCENGINE_ACCESS_KEY_ID",
                    "access_key_secret_env": "VOLCENGINE_ACCESS_KEY_SECRET",
                },
                "prod",
            )
            self.assertEqual(resolved["access_key_id"], "volc-env-ak")
            self.assertEqual(resolved["access_key_secret"], "volc-env-sk")
            self.assertIn("VOLCENGINE_ACCESS_KEY_ID", resolved["source"])
            # 没有在账号里显式声明环境变量名时不得静默回落。
            with self.assertRaises(CredentialError):
                VolcengineConnector.resolve_credentials({}, "prod")
        resolved = VolcengineConnector.resolve_credentials(
            {"access_key_id": "plain-ak", "access_key_secret": "plain-sk"}, "prod"
        )
        self.assertEqual(resolved["access_key_id"], "plain-ak")
        self.assertNotIn("plain-sk", resolved["source"])


class TestVolcParsing(unittest.TestCase):
    def _item(self, **overrides):
        item = {
            "BillID": "bill-1",
            "ExpenseDate": "2026-12-01",
            "BillPeriod": "2026-12",
            "PayableAmount": "68.40",
            "AfterDiscountAmount": "70.00",
            "Currency": "CNY",
            "BillingMode": "PostPaid",
            "ProductZh": "云服务器",
            "Product": "ECS",
            "Element": "实例",
            "Project": "proj-a",
            "Region": "cn-beijing",
            "InstanceID": "i-123",
            "BillCategory": "compute",
        }
        item.update(overrides)
        return item

    def test_maps_vendor_fields_to_raw_record(self):
        records = parse_volcengine_items(
            [self._item()], "prod", "2026-12", "DAY"
        )
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.connector, "volcengine")
        self.assertEqual(record.vendor, "volcengine")
        self.assertEqual(record.account, "prod")
        self.assertEqual(record.occurred_at, "2026-12-01")
        self.assertEqual(record.amount, 68.4)
        self.assertEqual(record.currency, "CNY")
        self.assertTrue(
            record.transaction_id.startswith("bill-1:DAY:2026-12-01:CNY:")
        )
        self.assertNotEqual(record.transaction_id, "bill-1")
        self.assertEqual(record.raw["BillID"], "bill-1")
        self.assertEqual(record.fee_type, "postpaid")
        self.assertEqual(record.item, "云服务器")
        self.assertEqual(record.granularity, "DAY")
        self.assertEqual(record.record_type, "detail")
        self.assertEqual(
            record.dimensions,
            {
                "PRODUCT": "ECS",
                "PRODUCT_NAME": "云服务器",
                "PROJECT": "proj-a",
                "REGION": "cn-beijing",
                "INSTANCE_ID": "i-123",
                "BILLING_MODE": "PostPaid",
                "BILL_CATEGORY": "compute",
            },
        )
        self.assertEqual(record.raw, self._item())

    def test_amount_fallback_and_prepaid_mapping(self):
        item = self._item(
            BillID=None,
            PayableAmount=None,
            AfterDiscountAmount="12.50",
            BillingMode="PrePaid",
        )
        records = parse_volcengine_items([item], "prod", "2026-12", "DAY")
        self.assertEqual(records[0].amount, 12.5)
        self.assertEqual(records[0].fee_type, "prepaid")
        self.assertIsNone(records[0].transaction_id)
        self.assertEqual(map_billing_mode("PrePaid"), "prepaid")
        self.assertEqual(map_billing_mode("PostPaid"), "postpaid")

    def test_day_uses_expense_begin_time_and_filters_out_of_range(self):
        warnings = []
        rows = [
            self._item(
                BillID="in-range",
                ExpenseDate=None,
                ExpenseBeginTime="2026-10-20T03:00:00+08:00",
            ),
            self._item(
                BillID="out-range",
                ExpenseDate="2026-10-14",
                ExpenseBeginTime=None,
            ),
        ]
        records = parse_volcengine_items(
            rows,
            "prod",
            "2026-10",
            "DAY",
            start="2026-10-15",
            end="2026-10-31",
            warnings=warnings,
        )
        self.assertEqual(len(records), 1)
        self.assertTrue(
            records[0].transaction_id.startswith("in-range:DAY:2026-10-20:CNY:")
        )
        self.assertEqual(records[0].occurred_at, "2026-10-20")
        self.assertEqual(warnings, [])

    def test_transaction_id_is_scoped_by_granularity_date_currency_and_item(self):
        base = parse_volcengine_items(
            [self._item()], "prod", "2026-12", "DAY"
        )[0]
        same = parse_volcengine_items(
            [self._item()], "prod", "2026-12", "DAY"
        )[0]
        month = parse_volcengine_items(
            [self._item()], "prod", "2026-12", "MONTH"
        )[0]
        other_day = parse_volcengine_items(
            [self._item(ExpenseDate="2026-12-02", BillPeriod="2026-12")],
            "prod",
            "2026-12",
            "DAY",
        )[0]
        other_currency = parse_volcengine_items(
            [self._item(Currency="USD")], "prod", "2026-12", "DAY"
        )[0]
        other_element = parse_volcengine_items(
            [self._item(Element="其他实例")], "prod", "2026-12", "DAY"
        )[0]
        other_dimension = parse_volcengine_items(
            [self._item(InstanceID="i-999")], "prod", "2026-12", "DAY"
        )[0]
        self.assertEqual(base.transaction_id, same.transaction_id)
        self.assertEqual(base.raw["BillID"], "bill-1")
        self.assertEqual(month.raw["BillID"], "bill-1")
        self.assertEqual(other_currency.raw["BillID"], "bill-1")
        distinct = {
            base.transaction_id,
            month.transaction_id,
            other_day.transaction_id,
            other_currency.transaction_id,
            other_element.transaction_id,
            other_dimension.transaction_id,
        }
        self.assertEqual(len(distinct), 6)
        self.assertTrue(base.transaction_id.startswith("bill-1:DAY:2026-12-01:CNY:"))
        self.assertTrue(month.transaction_id.startswith("bill-1:MONTH:2026-12:CNY:"))

    def test_month_uses_bill_period(self):
        item = self._item(BillPeriod="2026-11")
        records = parse_volcengine_items([item], "prod", "2026-12", "MONTH")
        self.assertEqual(records[0].occurred_at, "2026-11")
        self.assertEqual(records[0].granularity, "MONTH")

    def test_bad_rows_are_skipped_with_locator(self):
        warnings = []
        rows = [
            self._item(BillID="bad-amount", PayableAmount="oops"),
            {"BillID": "bad-date", "PayableAmount": "1.0"},
            "not-a-dict",
        ]
        records = parse_volcengine_items(
            rows, "prod", "2026-12", "DAY", warnings=warnings
        )
        self.assertEqual(records, [])
        self.assertEqual(len(warnings), 3)
        self.assertTrue(any("bad-amount" in w for w in warnings))
        self.assertTrue(any("bad-date" in w for w in warnings))


class TestVolcengineCollect(unittest.TestCase):
    def _connector(self, **options):
        opts = {
            "credentials": {
                "access_key_id": "AK-ENV-TEST",
                "access_key_secret": "SK-ENV-TEST",
            },
            "page_size": 2,
        }
        opts.update(options)
        return VolcengineConnector("prod", opts)

    def test_cross_month_split_makes_three_requests(self):
        calls = []

        def fake_request(method, url, headers=None, body=None, timeout=30):
            payload = json.loads(body)
            calls.append({"url": url, "body": payload, "headers": dict(headers or {})})
            month = payload["BillPeriod"]
            day = f"{month}-20" if month == "2026-11" else (
                "2026-10-20" if month == "2026-10" else "2026-12-03"
            )
            return _payload(
                [
                    {
                        "BillID": f"bill-{month}",
                        "ExpenseDate": day,
                        "BillPeriod": month,
                        "PayableAmount": "1.00",
                        "Currency": "CNY",
                    }
                ],
                total=1,
            )

        connector = self._connector()
        with mock.patch.object(volc_mod, "request_json", side_effect=fake_request):
            records = connector.collect("2026-10-15", "2026-12-05", "DAY")

        self.assertEqual(len(calls), 3)
        self.assertEqual(
            [c["body"]["BillPeriod"] for c in calls],
            ["2026-10", "2026-11", "2026-12"],
        )
        for call in calls:
            self.assertEqual(call["body"]["GroupPeriod"], 1)
            self.assertEqual(call["body"]["Limit"], 2)
            self.assertEqual(call["body"]["Offset"], 0)
            self.assertIn("Action=ListBillDetail", call["url"])
            self.assertIn("Version=2022-01-01", call["url"])
            self.assertTrue(
                call["headers"]["Authorization"].startswith("HMAC-SHA256 ")
            )
            self.assertNotIn("SK-ENV-TEST", json.dumps(call["headers"]))
        self.assertEqual(
            [r.occurred_at for r in records],
            ["2026-10-20", "2026-11-20", "2026-12-03"],
        )

    def test_month_granularity_uses_group_period_zero(self):
        calls = []

        def fake_request(method, url, headers=None, body=None, timeout=30):
            payload = json.loads(body)
            calls.append(payload)
            return {"Result": {"List": [], "Total": 0}}

        connector = self._connector()
        with mock.patch.object(volc_mod, "request_json", side_effect=fake_request):
            connector.collect("2026-10-15", "2026-12-05", "MONTH")
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(c["GroupPeriod"] == 0 for c in calls))

    def test_pagination_offsets_advance(self):
        offsets = []

        def fake_request(method, url, headers=None, body=None, timeout=30):
            payload = json.loads(body)
            offsets.append(payload["Offset"])
            if payload["Offset"] == 0:
                return _payload([self._item("B-1")], total=2)
            return _payload([self._item("B-2")], total=2)

        connector = self._connector(page_size=1)
        with mock.patch.object(volc_mod, "request_json", side_effect=fake_request):
            records = connector.collect("2026-12-01", "2026-12-01", "DAY")
        self.assertEqual(offsets, [0, 1])
        self.assertEqual([r.raw["BillID"] for r in records], ["B-1", "B-2"])
        self.assertEqual(len({r.transaction_id for r in records}), 2)

    def test_pagination_truncation_records_warning(self):
        def fake_request(method, url, headers=None, body=None, timeout=30):
            return _payload([self._item("B-1")], total=5)

        connector = self._connector(page_size=1)
        with mock.patch.object(volc_mod, "MAX_PAGES", 1), mock.patch.object(
            volc_mod, "request_json", side_effect=fake_request
        ):
            records = connector.collect("2026-12-01", "2026-12-01", "DAY")
        self.assertEqual(len(records), 1)
        self.assertTrue(any("翻页超过上限" in w for w in connector.warnings))

    def test_empty_page_returns_empty(self):
        connector = self._connector()
        with mock.patch.object(
            volc_mod, "request_json", return_value={"Result": {"List": [], "Total": 0}}
        ):
            self.assertEqual(
                connector.collect("2026-12-01", "2026-12-01", "DAY"), []
            )

    def test_http_failure_raises_connector_error_with_safe_message(self):
        cause = urllib.error.HTTPError(
            "https://billing.volcengineapi.com/?Action=ListBillDetail&Version=2022-01-01",
            503,
            "Service Unavailable",
            {},
            io.BytesIO(b'{"error":"SK-ENV-TEST"}'),
        )
        error = ConnectorError(
            "HTTP 503 https://billing.volcengineapi.com/ -> ***"
        )
        error.__cause__ = cause
        connector = self._connector()
        with mock.patch.object(volc_mod, "request_json", side_effect=error):
            with self.assertRaises(ConnectorError) as ctx:
                connector.collect("2026-12-01", "2026-12-01", "DAY")
        self.assertIsNotNone(ctx.exception.__cause__)
        self.assertNotIn("SK-ENV-TEST", str(ctx.exception))

    def test_api_error_payload_raises_connector_error(self):
        connector = self._connector()
        payload = {
            "ResponseMetadata": {
                "Error": {"Code": "InvalidParameter", "Message": "bad period"}
            }
        }
        with mock.patch.object(volc_mod, "request_json", return_value=payload):
            with self.assertRaises(ConnectorError) as ctx:
                connector.collect("2026-12-01", "2026-12-01", "DAY")
        self.assertIn("InvalidParameter", str(ctx.exception))
        self.assertEqual(connector.warnings, [])

    def test_metadata_declares_schema_and_capabilities(self):
        meta = VolcengineConnector.metadata()
        schema_keys = [f["key"] for f in meta["config_schema"]]
        for key in ("region", "endpoint", "page_size"):
            self.assertIn(key, schema_keys)
        self.assertEqual(
            next(f for f in meta["config_schema"] if f["key"] == "region")["default"],
            "cn-beijing",
        )
        self.assertEqual(
            next(f for f in meta["config_schema"] if f["key"] == "endpoint")["default"],
            "https://billing.volcengineapi.com/",
        )
        self.assertEqual(meta["capabilities"]["granularities"], ["DAY", "MONTH"])
        self.assertFalse(meta["capabilities"]["emits_total"])
        self.assertEqual(meta["capabilities"]["record_kinds"], ["cost"])
        self.assertTrue(meta["full_snapshot"])
        self.assertEqual(meta["txn_scope"], "account")
        self.assertEqual(meta["default_category"], "cloud_infra")
        codes = {m["mode"] for m in meta["credential_modes"]}
        self.assertEqual(codes, {"ak_env", "ak"})
        self.assertEqual(meta["dimension_mapping"]["PROJECT"], "project")
        self.assertEqual(meta["dimension_mapping"]["PRODUCT"], "service")

    @staticmethod
    def _item(bill_id):
        return {
            "BillID": bill_id,
            "ExpenseDate": "2026-12-01",
            "BillPeriod": "2026-12",
            "PayableAmount": "10.00",
            "Currency": "CNY",
        }


class TestVolcengineRegistration(unittest.TestCase):
    def test_registered_and_account_options(self):
        self.assertIn("volcengine", list_connectors())
        self.assertIs(CONNECTORS.get("volcengine"), VolcengineConnector)
        env = {
            "VOLCENGINE_ACCESS_KEY_ID": "test-volc-ak",
            "VOLCENGINE_ACCESS_KEY_SECRET": "test-volc-sk",
        }
        spec = {
            "connector": "volcengine",
            "access_key_id_env": "VOLCENGINE_ACCESS_KEY_ID",
            "access_key_secret_env": "VOLCENGINE_ACCESS_KEY_SECRET",
            "region": "cn-beijing",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            options = connector_options(spec, "volc")
        self.assertEqual(
            options["credentials"]["access_key_id"], "test-volc-ak"
        )
        self.assertEqual(
            options["credentials"]["access_key_secret"], "test-volc-sk"
        )
        self.assertEqual(options["region"], "cn-beijing")
        connector = create_connector("volcengine", "volc", options)
        self.assertIsInstance(connector, VolcengineConnector)
        self.assertEqual(connector.account, "volc")
        self.assertEqual(connector.region, "cn-beijing")

        # 环境变量存在但账号未显式声明变量名时不得静默回落。
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(AccountError):
                connector_options({"connector": "volcengine"}, "volc")


class TestVolcengineContract(ConnectorContractMixin, unittest.TestCase):
    sample_payload = _payload(
        [
            {
                "BillID": "contract-bill-1",
                "ExpenseDate": "2026-12-01",
                "BillPeriod": "2026-12",
                "PayableAmount": "12.34",
                "Currency": "CNY",
                "BillingMode": "PostPaid",
                "ProductZh": "云服务器",
                "Product": "ECS",
                "Project": "proj-a",
                "Region": "cn-beijing",
                "InstanceID": "i-1",
            }
        ],
        total=1,
    )
    empty_payload = {"Result": {"List": [], "Total": 0}}

    def make_connector(self):
        return VolcengineConnector(
            "prod",
            {
                "credentials": {
                    "access_key_id": "contract-volc-ak",
                    "access_key_secret": CONTRACT_SECRET,
                }
            },
        )

    def contract_secrets(self):
        return [CONTRACT_SECRET, "contract-volc-ak"]


if __name__ == "__main__":
    unittest.main(verbosity=2)
