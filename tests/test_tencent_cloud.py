# -*- coding: utf-8 -*-
"""Phase 6 验收测试：腾讯云连接器（TC3 / 跨月拆窗 / Context 翻页 / 契约）。"""

from __future__ import annotations

import io
import json
import os
import sys
import unittest
import urllib.error
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for _p in (_ROOT, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from connector_contract import CONTRACT_SECRET, ConnectorContractMixin  # noqa: E402
from costhub.accounts import AccountError, connector_options  # noqa: E402
from costhub.connectors import CONNECTORS, create_connector, list_connectors  # noqa: E402
from costhub.connectors import tencent_cloud as tc_mod  # noqa: E402
from costhub.connectors.tencent_cloud import (  # noqa: E402
    TencentCloudConnector,
    build_component_transaction_id,
    build_tc3_headers,
    derive_tc3_signing_key,
    map_pay_mode,
    parse_tencent_items,
)
from costhub.core.errors import ConnectorError, CredentialError  # noqa: E402


def _response(items, total=None, context=""):
    body = {"DetailSet": list(items)}
    if total is not None:
        body["Total"] = total
    if context:
        body["Context"] = context
    return {"Response": {"RequestId": "req-1", **body}}


class TestTC3Signing(unittest.TestCase):
    """TC3-HMAC-SHA256 签名确定性与头格式。"""

    def test_signed_headers_are_deterministic(self):
        timestamp = 1796112550
        url = "https://billing.tencentcloudapi.com/"
        body = (
            '{"Limit": 300, "Offset": 0, '
            '"BeginTime": "2026-12-01 00:00:00", '
            '"EndTime": "2026-12-01 23:59:59"}'
        )
        kwargs = dict(
            method="POST",
            url=url,
            body=body,
            access_key_id="tc-ak-test",
            secret_access_key="tc-sk-test",
            timestamp=timestamp,
        )
        first = build_tc3_headers(**kwargs)
        second = build_tc3_headers(**kwargs)
        self.assertEqual(first["Authorization"], second["Authorization"])
        self.assertEqual(
            first["Authorization"],
            (
                f"TC3-HMAC-SHA256 Credential={kwargs['access_key_id']}"
                "/2026-12-01/billing/tc3_request, "
                "SignedHeaders=content-type;host, "
                "Signature=f0d414c8238a9513f506362812b0a5cbf2207d9247e6e46ee368e90e2b9108af"
            ),
        )
        self.assertEqual(first["X-TC-Timestamp"], str(timestamp))
        self.assertEqual(first["X-TC-Action"], "DescribeBillDetail")
        self.assertEqual(first["X-TC-Version"], "2018-07-09")
        self.assertEqual(first["X-TC-Region"], "ap-guangzhou")
        self.assertNotIn("tc-sk-test", json.dumps(first, ensure_ascii=False))

    def test_signature_changes_with_body_and_timestamp(self):
        url = "https://billing.tencentcloudapi.com/"
        a = build_tc3_headers(
            "POST", url, '{"Offset": 0}', "AK", "SK", timestamp=1796112550
        )
        b = build_tc3_headers(
            "POST", url, '{"Offset": 300}', "AK", "SK", timestamp=1796112550
        )
        c = build_tc3_headers(
            "POST", url, '{"Offset": 0}', "AK", "SK", timestamp=1796112551
        )
        self.assertNotEqual(a["Authorization"], b["Authorization"])
        self.assertNotEqual(a["Authorization"], c["Authorization"])

    def test_derive_signing_key_accepts_secret_key_keyword(self):
        self.assertEqual(
            derive_tc3_signing_key(
                secret_key="tc-sk-test", date_stamp="2026-12-01"
            ),
            derive_tc3_signing_key("tc-sk-test", "2026-12-01"),
        )


class TestTencentParsing(unittest.TestCase):
    def _item(self, **overrides):
        item = {
            "TransactionId": "txn-1",
            "BeginTime": "2026-12-01 10:00:00",
            "Cost": "25.50",
            "CashPayAmount": "20.00",
            "PayMode": "postPay",
            "ProductCodeName": "云服务器",
            "ProductCode": "cvm",
            "BusinessCodeName": "计算",
            "BusinessCode": "cvm_compute",
            "ProjectName": "proj-a",
            "ProjectId": "1001",
            "Region": "ap-guangzhou",
            "ResourceId": "ins-123",
            "ActionType": "DescribeInstances",
        }
        item.update(overrides)
        return item

    def test_maps_vendor_fields_to_raw_record(self):
        records = parse_tencent_items([self._item()], "prod", "2026-12", "DAY")
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.connector, "tencent_cloud")
        self.assertEqual(record.vendor, "tencent_cloud")
        self.assertEqual(record.account, "prod")
        self.assertEqual(record.occurred_at, "2026-12-01")
        self.assertEqual(record.amount, 25.5)
        self.assertEqual(record.currency, "CNY")
        self.assertTrue(
            record.transaction_id.startswith("txn-1:DAY:2026-12-01:CNY:")
        )
        self.assertNotEqual(record.transaction_id, "txn-1")
        self.assertEqual(record.raw["TransactionId"], "txn-1")
        self.assertEqual(record.fee_type, "postpaid")
        self.assertEqual(record.item, "云服务器")
        self.assertEqual(record.granularity, "DAY")
        self.assertEqual(record.record_type, "detail")
        self.assertEqual(
            record.dimensions,
            {
                "BUSINESS_CODE": "cvm_compute",
                "PRODUCT_CODE": "cvm",
                "PROJECT": "proj-a",
                "REGION": "ap-guangzhou",
                "INSTANCE_ID": "ins-123",
                "PAY_MODE": "postPay",
                "ACTION_TYPE": "DescribeInstances",
            },
        )
        self.assertEqual(record.raw, self._item())

    def test_amount_field_and_currency_options(self):
        records = parse_tencent_items(
            [self._item()],
            "prod",
            "2026-12",
            "DAY",
            amount_field="CashPayAmount",
            currency="USD",
        )
        self.assertEqual(records[0].amount, 20.0)
        self.assertEqual(records[0].currency, "USD")

    def test_pay_mode_mapping_and_item_fallback(self):
        item = self._item(
            PayMode="prePay",
            ProductCodeName=None,
            BusinessCodeName=None,
            BusinessCode="cvm_compute",
        )
        records = parse_tencent_items([item], "prod", "2026-12", "DAY")
        self.assertEqual(records[0].fee_type, "prepaid")
        self.assertEqual(records[0].item, "cvm_compute")
        self.assertEqual(map_pay_mode("prePay"), "prepaid")
        self.assertEqual(map_pay_mode("postPay"), "postpaid")

    def test_month_granularity_uses_request_month(self):
        records = parse_tencent_items([self._item()], "prod", "2026-11", "MONTH")
        self.assertEqual(records[0].occurred_at, "2026-11")
        self.assertEqual(records[0].granularity, "MONTH")

    def test_day_filters_out_of_range_dates(self):
        rows = [
            self._item(TransactionId="in", BeginTime="2026-10-20 01:00:00"),
            self._item(TransactionId="out", BeginTime="2026-10-14 23:00:00"),
        ]
        records = parse_tencent_items(
            rows,
            "prod",
            "2026-10",
            "DAY",
            start="2026-10-15",
            end="2026-10-31",
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].raw["TransactionId"], "in")
        self.assertTrue(
            records[0].transaction_id.startswith("in:DAY:2026-10-20:CNY:")
        )

    def test_bad_rows_are_skipped_with_locator(self):
        warnings = []
        rows = [
            self._item(TransactionId="bad-date", BeginTime=None),
            self._item(TransactionId="bad-amount", Cost="nope"),
            "not-a-dict",
        ]
        records = parse_tencent_items(
            rows, "prod", "2026-12", "DAY", warnings=warnings
        )
        self.assertEqual(records, [])
        self.assertEqual(len(warnings), 3)
        self.assertTrue(any("bad-date" in w for w in warnings))
        self.assertTrue(any("bad-amount" in w for w in warnings))

    def test_component_set_produces_stable_distinct_transaction_ids(self):
        dims = {"PRODUCT_CODE": "cvm", "INSTANCE_ID": "ins-1"}
        scope = {
            "granularity": "DAY",
            "occurred_at": "2026-12-01",
            "currency": "CNY",
        }
        single = self._item(
            TransactionId="txn-single",
            ComponentSet=[{"ComponentCode": "a"}],
        )
        single_tx = build_component_transaction_id(single, dims, **scope)
        self.assertTrue(
            single_tx.startswith("txn-single:DAY:2026-12-01:CNY:")
        )
        self.assertEqual(
            single_tx, build_component_transaction_id(single, dims, **scope)
        )

        empty_component = self._item(TransactionId="txn-single", ComponentSet=[])
        self.assertNotEqual(
            single_tx,
            build_component_transaction_id(empty_component, dims, **scope),
        )

        multi_a = self._item(
            TransactionId="txn-multi",
            ComponentSet=[
                {"ComponentCode": "compute", "Amount": "10"},
                {"ComponentCode": "storage", "Amount": "5"},
            ],
        )
        multi_b = self._item(
            TransactionId="txn-multi",
            ComponentSet=[
                {"ComponentCode": "compute", "Amount": "10"},
                {"ComponentCode": "network", "Amount": "5"},
            ],
        )
        first = build_component_transaction_id(multi_a, dims, **scope)
        again = build_component_transaction_id(multi_a, dict(dims), **scope)
        other_components = build_component_transaction_id(
            multi_b, dims, **scope
        )
        other_dims = build_component_transaction_id(
            multi_a,
            {"PRODUCT_CODE": "cvm", "INSTANCE_ID": "ins-2"},
            **scope,
        )
        self.assertTrue(first.startswith("txn-multi:"))
        self.assertEqual(first, again)
        self.assertNotEqual(first, other_components)
        self.assertNotEqual(first, other_dims)
        # 同一 TransactionId 拆成两条单 ComponentSet 明细时不得撞键。
        row_a = self._item(
            TransactionId="txn-split",
            ComponentSet=[{"ComponentCode": "compute"}],
        )
        row_b = self._item(
            TransactionId="txn-split",
            ComponentSet=[{"ComponentCode": "storage"}],
        )
        self.assertNotEqual(
            build_component_transaction_id(row_a, dims, **scope),
            build_component_transaction_id(row_b, dims, **scope),
        )
        # 粒度 / 日期 / 币种变化均产生不同交易号。
        month_tx = build_component_transaction_id(
            single,
            dims,
            granularity="MONTH",
            occurred_at="2026-12",
            currency="CNY",
        )
        other_date = build_component_transaction_id(
            single,
            dims,
            granularity="DAY",
            occurred_at="2026-12-02",
            currency="CNY",
        )
        other_currency = build_component_transaction_id(
            single,
            dims,
            granularity="DAY",
            occurred_at="2026-12-01",
            currency="USD",
        )
        self.assertEqual(
            len({single_tx, month_tx, other_date, other_currency}), 4
        )
        self.assertIsNone(build_component_transaction_id({}, {}))


class TestTencentCredentials(unittest.TestCase):
    def test_secret_id_aliases_and_explicit_env(self):
        resolved = TencentCloudConnector.resolve_credentials(
            {"secret_id": "sid", "secret_key": "skey"}, "prod"
        )
        self.assertEqual(resolved["access_key_id"], "sid")
        self.assertEqual(resolved["access_key_secret"], "skey")
        self.assertNotIn("skey", resolved["source"])

        env = {"TC_ID_TEST": "env-sid", "TC_KEY_TEST": "env-skey"}
        with mock.patch.dict(os.environ, env, clear=True):
            resolved = TencentCloudConnector.resolve_credentials(
                {
                    "secret_id_env": "TC_ID_TEST",
                    "secret_key_env": "TC_KEY_TEST",
                },
                "prod",
            )
        self.assertEqual(resolved["access_key_id"], "env-sid")
        self.assertEqual(resolved["access_key_secret"], "env-skey")
        self.assertIn("TC_ID_TEST", resolved["source"])
        self.assertNotIn("env-skey", resolved["source"])

    def test_creds_falls_back_to_secret_id_aliases(self):
        connector = TencentCloudConnector(
            "prod",
            {"credentials": {"secret_id": "sid", "secret_key": "skey"}},
        )
        self.assertEqual(connector.creds["access_key_id"], "sid")
        self.assertEqual(connector.creds["access_key_secret"], "skey")

    def test_missing_or_incomplete_credentials_raise(self):
        with self.assertRaises(CredentialError):
            TencentCloudConnector.resolve_credentials({}, "prod")
        with self.assertRaises(CredentialError):
            TencentCloudConnector.resolve_credentials(
                {"secret_id_env": "ONLY_ID"}, "prod"
            )
        with mock.patch.dict(
            os.environ,
            {"TENCENTCLOUD_SECRET_ID": "default", "TENCENTCLOUD_SECRET_KEY": "default"},
            clear=True,
        ):
            with self.assertRaises(CredentialError):
                TencentCloudConnector.resolve_credentials({}, "prod")
            with self.assertRaises(CredentialError):
                TencentCloudConnector.resolve_credentials(
                    {"access_key_id_env": "MISSING_ENV", "access_key_secret_env": "TC_KEY_MISSING"},
                    "prod",
                )


class TestTencentCollect(unittest.TestCase):
    def _connector(self, **options):
        opts = {
            "credentials": {
                "access_key_id": "AKID-ENV-TEST",
                "access_key_secret": "TC-SECRET-ENV-TEST",
            },
            "page_size": 2,
        }
        opts.update(options)
        return TencentCloudConnector("prod", opts)

    def _day_item(self, txn, begin_time):
        return {
            "TransactionId": txn,
            "BeginTime": begin_time,
            "Cost": "10.00",
            "PayMode": "postPay",
            "ProductCodeName": "云服务器",
            "ProductCode": "cvm",
            "BusinessCode": "cvm_compute",
            "Region": "ap-guangzhou",
        }

    def test_day_cross_month_split_makes_three_requests(self):
        calls = []

        def fake_request(method, url, headers=None, body=None, timeout=30):
            payload = json.loads(body)
            calls.append({"body": payload, "headers": dict(headers or {})})
            begin = payload["BeginTime"][:10]
            return _response([self._day_item(f"txn-{begin}", payload["BeginTime"])], 1)

        connector = self._connector()
        with mock.patch.object(tc_mod, "request_json", side_effect=fake_request):
            records = connector.collect("2026-10-15", "2026-12-05", "DAY")

        self.assertEqual(len(calls), 3)
        self.assertEqual(
            [(c["body"]["BeginTime"], c["body"]["EndTime"]) for c in calls],
            [
                ("2026-10-15 00:00:00", "2026-10-31 23:59:59"),
                ("2026-11-01 00:00:00", "2026-11-30 23:59:59"),
                ("2026-12-01 00:00:00", "2026-12-05 23:59:59"),
            ],
        )
        for call in calls:
            self.assertNotIn("Month", call["body"])
            self.assertEqual(call["body"]["Offset"], 0)
            self.assertEqual(call["body"]["Limit"], 2)
            self.assertEqual(call["body"]["NeedRecordNum"], 1)
            self.assertTrue(
                call["headers"]["Authorization"].startswith("TC3-HMAC-SHA256 ")
            )
            self.assertEqual(call["headers"]["X-TC-Action"], "DescribeBillDetail")
            self.assertEqual(call["headers"]["X-TC-Version"], "2018-07-09")
            self.assertNotIn("TC-SECRET-ENV-TEST", json.dumps(call["headers"]))
        self.assertEqual(
            [r.occurred_at for r in records],
            ["2026-10-15", "2026-11-01", "2026-12-01"],
        )

    def test_month_granularity_sends_month_per_request(self):
        calls = []

        def fake_request(method, url, headers=None, body=None, timeout=30):
            payload = json.loads(body)
            calls.append(payload)
            return _response([], 0)

        connector = self._connector()
        with mock.patch.object(tc_mod, "request_json", side_effect=fake_request):
            connector.collect("2026-10-15", "2026-12-05", "MONTH")
        self.assertEqual(
            [c["Month"] for c in calls], ["2026-10", "2026-11", "2026-12"]
        )
        self.assertTrue(all("BeginTime" not in c and "EndTime" not in c for c in calls))

    def test_pagination_passes_context_and_advances_offset(self):
        calls = []

        def fake_request(method, url, headers=None, body=None, timeout=30):
            payload = json.loads(body)
            calls.append(payload)
            if payload["Offset"] == 0:
                return _response(
                    [self._day_item("txn-1", "2026-12-01 01:00:00")],
                    total=2,
                    context="ctx-1",
                )
            return _response(
                [self._day_item("txn-2", "2026-12-01 02:00:00")],
                total=2,
                context="ctx-2",
            )

        connector = self._connector(page_size=1)
        with mock.patch.object(tc_mod, "request_json", side_effect=fake_request):
            records = connector.collect("2026-12-01", "2026-12-01", "DAY")
        self.assertEqual([c["Offset"] for c in calls], [0, 1])
        self.assertEqual(calls[1]["Context"], "ctx-1")
        self.assertEqual(
            [r.raw["TransactionId"] for r in records], ["txn-1", "txn-2"]
        )
        self.assertEqual(len({r.transaction_id for r in records}), 2)

    def test_pagination_stops_on_short_page_without_total_but_with_context(self):
        calls = []

        def fake_request(method, url, headers=None, body=None, timeout=30):
            payload = json.loads(body)
            calls.append(payload)
            return _response(
                [self._day_item("txn-last", "2026-12-01 01:00:00")],
                total=None,
                context="ctx-last",
            )

        connector = self._connector(page_size=2)
        with mock.patch.object(tc_mod, "request_json", side_effect=fake_request):
            records = connector.collect("2026-12-01", "2026-12-01", "DAY")
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].raw["TransactionId"], "txn-last")

    def test_pagination_truncation_records_warning(self):
        def fake_request(method, url, headers=None, body=None, timeout=30):
            return _response(
                [self._day_item("txn-1", "2026-12-01 01:00:00")],
                total=5,
                context="ctx-more",
            )

        connector = self._connector(page_size=1)
        with mock.patch.object(tc_mod, "MAX_PAGES", 1), mock.patch.object(
            tc_mod, "request_json", side_effect=fake_request
        ):
            records = connector.collect("2026-12-01", "2026-12-01", "DAY")
        self.assertEqual(len(records), 1)
        self.assertTrue(any("翻页超过上限" in w for w in connector.warnings))

    def test_amount_field_and_currency_passthrough(self):
        payload = {
            "Response": {
                "DetailSet": [
                    self._day_item("txn-1", "2026-12-01 01:00:00")
                    | {"CashPayAmount": "7.25"}
                ],
                "Total": 1,
            }
        }
        connector = self._connector(amount_field="CashPayAmount", currency="USD")
        with mock.patch.object(tc_mod, "request_json", return_value=payload):
            records = connector.collect("2026-12-01", "2026-12-01", "DAY")
        self.assertEqual(records[0].amount, 7.25)
        self.assertEqual(records[0].currency, "USD")

    def test_empty_page_returns_empty(self):
        connector = self._connector()
        with mock.patch.object(
            tc_mod, "request_json", return_value={"Response": {"DetailSet": [], "Total": 0}}
        ):
            self.assertEqual(
                connector.collect("2026-12-01", "2026-12-01", "DAY"), []
            )

    def test_http_failure_raises_connector_error_with_safe_message(self):
        cause = urllib.error.HTTPError(
            "https://billing.tencentcloudapi.com/",
            503,
            "Service Unavailable",
            {},
            io.BytesIO(b'{"error":"TC-SECRET-ENV-TEST"}'),
        )
        error = ConnectorError("HTTP 503 https://billing.tencentcloudapi.com/ -> ***")
        error.__cause__ = cause
        connector = self._connector()
        with mock.patch.object(tc_mod, "request_json", side_effect=error):
            with self.assertRaises(ConnectorError) as ctx:
                connector.collect("2026-12-01", "2026-12-01", "DAY")
        self.assertIsNotNone(ctx.exception.__cause__)
        self.assertNotIn("TC-SECRET-ENV-TEST", str(ctx.exception))

    def test_api_error_payload_raises_connector_error(self):
        connector = self._connector()
        payload = {
            "Response": {
                "Error": {
                    "Code": "AuthFailure.SignatureFailure",
                    "Message": "bad signature",
                }
            }
        }
        with mock.patch.object(tc_mod, "request_json", return_value=payload):
            with self.assertRaises(ConnectorError) as ctx:
                connector.collect("2026-12-01", "2026-12-01", "DAY")
        self.assertIn("AuthFailure.SignatureFailure", str(ctx.exception))

    def test_metadata_declares_schema_and_capabilities(self):
        meta = TencentCloudConnector.metadata()
        schema_keys = [f["key"] for f in meta["config_schema"]]
        for key in ("region", "amount_field", "currency", "endpoint"):
            self.assertIn(key, schema_keys)
        amount_schema = next(
            f for f in meta["config_schema"] if f["key"] == "amount_field"
        )
        self.assertEqual(amount_schema["default"], "Cost")
        self.assertEqual(amount_schema["options"], ["Cost", "CashPayAmount"])
        self.assertEqual(meta["capabilities"]["granularities"], ["DAY", "MONTH"])
        self.assertFalse(meta["capabilities"]["emits_total"])
        self.assertEqual(meta["capabilities"]["record_kinds"], ["cost"])
        self.assertTrue(meta["full_snapshot"])
        self.assertEqual(meta["txn_scope"], "account")
        self.assertEqual(meta["default_category"], "cloud_infra")
        codes = {m["mode"] for m in meta["credential_modes"]}
        self.assertEqual(codes, {"ak_env", "ak"})
        self.assertEqual(meta["dimension_mapping"]["BUSINESS_CODE"], "service")
        self.assertEqual(meta["dimension_mapping"]["PRODUCT_CODE"], "sku")


class TestTencentCloudRegistration(unittest.TestCase):
    def test_registered_and_account_options(self):
        self.assertIn("tencent_cloud", list_connectors())
        self.assertIs(CONNECTORS.get("tencent_cloud"), TencentCloudConnector)
        env = {
            "TENCENTCLOUD_SECRET_ID": "test-tc-id",
            "TENCENTCLOUD_SECRET_KEY": "test-tc-key",
        }
        spec = {
            "connector": "tencent_cloud",
            "access_key_id_env": "TENCENTCLOUD_SECRET_ID",
            "access_key_secret_env": "TENCENTCLOUD_SECRET_KEY",
            "region": "ap-guangzhou",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            options = connector_options(spec, "tc")
        self.assertEqual(
            options["credentials"]["access_key_id"], "test-tc-id"
        )
        self.assertEqual(
            options["credentials"]["access_key_secret"], "test-tc-key"
        )
        self.assertEqual(options["region"], "ap-guangzhou")
        connector = create_connector("tencent_cloud", "tc", options)
        self.assertIsInstance(connector, TencentCloudConnector)
        self.assertEqual(connector.account, "tc")
        self.assertEqual(connector.region, "ap-guangzhou")

        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(AccountError):
                connector_options({"connector": "tencent_cloud"}, "tc")


class TestTencentCloudContract(ConnectorContractMixin, unittest.TestCase):
    sample_payload = _response(
        [
            {
                "TransactionId": "contract-txn-1",
                "BeginTime": "2026-12-01 10:00:00",
                "Cost": "12.50",
                "PayMode": "postPay",
                "ProductCodeName": "云服务器",
                "ProductCode": "cvm",
                "BusinessCode": "cvm_compute",
                "ProjectName": "proj-a",
                "Region": "ap-guangzhou",
                "ResourceId": "ins-1",
                "ActionType": "RunInstances",
            }
        ],
        total=1,
    )
    empty_payload = {"Response": {"DetailSet": [], "Total": 0}}

    def make_connector(self):
        return TencentCloudConnector(
            "prod",
            {
                "credentials": {
                    "access_key_id": "contract-tc-ak",
                    "access_key_secret": CONTRACT_SECRET,
                }
            },
        )

    def contract_secrets(self):
        return [CONTRACT_SECRET, "contract-tc-ak"]


if __name__ == "__main__":
    unittest.main(verbosity=2)
