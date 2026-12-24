# -*- coding: utf-8 -*-
"""所有内置连接器接入 :mod:`connector_contract` 的核心契约断言。"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for _p in (_ROOT, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from connector_contract import CONTRACT_SECRET, ConnectorContractMixin  # noqa: E402
from costhub.connectors.aliyun_bailian import AliyunBailianConnector  # noqa: E402
from costhub.connectors.aws import AWSConnector  # noqa: E402
from costhub.connectors.deepseek import DeepSeekConnector  # noqa: E402
from costhub.connectors.openai import OpenAIConnector  # noqa: E402
from costhub.connectors.saas import SaaSConnector  # noqa: E402
from costhub.connectors.stripe import StripeConnector  # noqa: E402

UNIX_2026_12_01 = 1796083200


class TestOpenAIContract(ConnectorContractMixin, unittest.TestCase):
    sample_payload = {
        "data": [
            {
                "id": "cost-fixture-1",
                "start_time": UNIX_2026_12_01,
                "line_item": "model_name:gpt-4o,project_id:proj-1,type:usage",
                "amount": {"value": "12.34", "currency": "USD"},
                "project_id": "proj-1",
            }
        ]
    }
    empty_payload = {"data": []}

    def make_connector(self):
        return OpenAIConnector(
            "prod",
            {
                "credentials": {"api_key": CONTRACT_SECRET},
                "source": "costs",
            },
        )

    def contract_secrets(self):
        return [CONTRACT_SECRET]


class TestStripeContract(ConnectorContractMixin, unittest.TestCase):
    sample_payload = {
        "data": [
            {
                "id": "in_fixture_1",
                "created": UNIX_2026_12_01,
                "currency": "usd",
                "lines": {
                    "data": [
                        {
                            "id": "il_fixture_1",
                            "amount": 1234,
                            "currency": "usd",
                            "description": "API usage",
                        }
                    ]
                },
            }
        ]
    }
    empty_payload = {"data": []}

    def make_connector(self):
        return StripeConnector(
            "prod", {"credentials": {"api_key": CONTRACT_SECRET}}
        )

    def contract_secrets(self):
        return [CONTRACT_SECRET]


class TestDeepSeekContract(ConnectorContractMixin, unittest.TestCase):
    sample_payload = {
        "is_available": True,
        "balance_infos": [
            {
                "currency": "CNY",
                "total_balance": "100.00",
                "granted_balance": "0.00",
                "topped_up_balance": "100.00",
            }
        ],
    }
    empty_payload = {"is_available": True, "balance_infos": []}

    def make_connector(self):
        return DeepSeekConnector(
            "prod", {"credentials": {"api_key": CONTRACT_SECRET}}
        )

    def contract_secrets(self):
        return [CONTRACT_SECRET]


class TestAWSContract(ConnectorContractMixin, unittest.TestCase):
    sample_payload = {
        "ResultsByTime": [
            {
                "TimePeriod": {"Start": "2026-12-01", "End": "2026-12-02"},
                "Groups": [
                    {
                        "Keys": ["Amazon EC2"],
                        "Metrics": {
                            "UnblendedCost": {
                                "Amount": "12.50",
                                "Unit": "USD",
                            }
                        },
                    }
                ],
            }
        ]
    }
    empty_payload = {"ResultsByTime": []}

    def make_connector(self):
        return AWSConnector(
            "prod",
            {
                "credentials": {
                    "access_key_id": "contract-aws-ak",
                    "access_key_secret": CONTRACT_SECRET,
                }
            },
        )

    def contract_secrets(self):
        return [CONTRACT_SECRET, "contract-aws-ak"]


class TestAliyunBailianContract(ConnectorContractMixin, unittest.TestCase):
    sample_payload = {
        "resultByTime": [
            {
                "date": "2026-12-01",
                "period": "20261201",
                "amount": 12.5,
                "pretaxAmount": 12.5,
                "taxAmount": 0.0,
                "currency": "CNY",
                "details": [
                    {
                        "key": "inference",
                        "name": "推理服务",
                        "amount": 12.5,
                        "pretaxAmount": 12.5,
                        "taxAmount": 0.0,
                        "percentage": 1.0,
                    }
                ],
            }
        ]
    }
    empty_payload = {"resultByTime": []}

    def make_connector(self):
        return AliyunBailianConnector(
            "prod",
            {
                "credentials": {
                    "access_key_id": "contract-aliyun-ak",
                    "access_key_secret": CONTRACT_SECRET,
                }
            },
        )

    def contract_secrets(self):
        return [CONTRACT_SECRET, "contract-aliyun-ak"]

    def contract_collect_with_payload(self, connector, payload):
        import costhub.connectors.aliyun_bailian as aliyun_mod
        from unittest import mock

        connector._client = object()

        def fake_fetch(client, *args, **kwargs):
            return json.loads(json.dumps(payload, ensure_ascii=False))

        with mock.patch.object(aliyun_mod, "fetch_trend", side_effect=fake_fetch):
            return list(
                connector.collect(
                    self.sample_start,
                    self.sample_end,
                    self.sample_granularity,
                    dimensions=["MAAS_TYPE"],
                )
                or []
            )

    def contract_collect_with_error(self, connector):
        import costhub.connectors.aliyun_bailian as aliyun_mod
        from unittest import mock

        connector._client = object()
        error = urllib.error.HTTPError(
            f"https://api.example.com/v1/cost?api_key={CONTRACT_SECRET}",
            503,
            "Service Unavailable",
            {},
            io.BytesIO(b'{"error":"failure"}'),
        )
        with mock.patch.object(aliyun_mod, "fetch_trend", side_effect=error):
            return list(
                connector.collect(
                    self.sample_start,
                    self.sample_end,
                    self.sample_granularity,
                    dimensions=["MAAS_TYPE"],
                )
                or []
            )


class TestSaaSContract(ConnectorContractMixin, unittest.TestCase):
    sample_payload = [
        {
            "date": "2026-12-01",
            "model": "gpt-4o",
            "amount": 12.5,
            "currency": "CNY",
        }
    ]
    empty_payload = []

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-saas-contract-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_connector(self):
        return SaaSConnector(
            "prod",
            {"statement_file": os.path.join(self.tmp, "unused.json")},
        )

    def contract_secrets(self):
        return [CONTRACT_SECRET]

    def _write_payload(self, payload):
        path = os.path.join(self.tmp, "bill.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        return path

    def contract_collect_with_payload(self, connector, payload):
        connector.options["statement_file"] = self._write_payload(payload)
        return list(
            connector.collect(
                self.sample_start, self.sample_end, self.sample_granularity
            )
            or []
        )

    def contract_collect_with_error(self, connector):
        path = os.path.join(self.tmp, "broken.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not-json")
        connector.options["statement_file"] = path
        return list(
            connector.collect(
                self.sample_start, self.sample_end, self.sample_granularity
            )
            or []
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
