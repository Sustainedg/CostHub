# -*- coding: utf-8 -*-
"""连接器契约测试套件（可被任意连接器测试类复用）。

子类只需提供：

  * ``make_connector()`` -> BaseConnector 实例
  * ``sample_payload`` -> 一份能产出至少一条记录的厂商响应 / fixture
  * ``empty_payload``  -> 空响应 / 空 fixture

可选覆盖 ``contract_collect_with_payload`` / ``contract_collect_with_error``
以适配本地文件型或 SDK 型连接器。
"""

from __future__ import annotations

import copy
import io
import json
import sys
import urllib.error
from contextlib import ExitStack
from typing import Any, Dict, List
from unittest import mock

from costhub.core.errors import ConnectorError
from costhub.core.models import RawRecord
from costhub.normalization.pipeline import Normalizer

CONTRACT_SECRET = "contract-secret-sentinel"


class ConnectorContractMixin:
    """连接器通用契约断言（与 unittest.TestCase 混用）。"""

    sample_start = "2026-12-01"
    sample_end = "2026-12-01"
    sample_granularity = "DAY"
    sample_payload: Any = {}
    empty_payload: Any = {}
    contract_http_applicable = True

    # ---- 子类必须实现 ----
    def make_connector(self) -> Any:  # pragma: no cover - 由子类提供
        raise NotImplementedError

    # ---- 夹具与密钥提取 ----
    def _resolve_fixture(self, name: str) -> Any:
        value = getattr(self, name)
        if callable(value):
            value = value()
        return copy.deepcopy(value)

    def contract_secrets(self) -> List[str]:
        """返回本契约用例必须不能出现在 raw / metadata / 错误信息里的敏感值。"""
        return [CONTRACT_SECRET]

    def _secrets_for(self, connector: Any) -> List[str]:
        secrets = {str(s) for s in (self.contract_secrets() or []) if s}

        def walk(obj: Any, key: str = "") -> None:
            if isinstance(obj, dict):
                for k, v in obj.items():
                    walk(v, str(k))
            elif isinstance(obj, (list, tuple)):
                for item in obj:
                    walk(item, key)
            elif isinstance(obj, str):
                low = key.lower()
                if low in ("source", "credential_mode"):
                    return
                if low.endswith("_env"):
                    return
                if any(
                    token in low
                    for token in (
                        "secret",
                        "token",
                        "api_key",
                        "access_key",
                        "password",
                        "credential",
                    )
                ) and len(obj) >= 4:
                    secrets.add(obj)

        walk(getattr(connector, "options", {}) or {})
        return [s for s in secrets if s]

    # ---- 网络模拟 ----
    def _network_targets(self, connector: Any) -> List[Any]:
        """找出连接器模块里用于发 HTTP 请求的薄包装 / 共享函数。"""
        mod = sys.modules.get(type(connector).__module__)
        targets: List[Any] = []
        if mod is None:
            return targets
        wrappers = {
            "request_json",
            "http_get_json",
            "_http_get_json",
            "post_json",
            "_request_json",
        }
        try:
            import costhub.connectors._http as http_mod

            shared = getattr(http_mod, "request_json", None)
        except Exception:  # noqa: BLE001
            shared = None
        for name, value in list(vars(mod).items()):
            if not callable(value):
                continue
            if name in wrappers or (shared is not None and value is shared):
                targets.append((mod, name))
        return targets

    def _patch_network(
        self,
        connector: Any,
        stack: ExitStack,
        return_value: Any = None,
        side_effect: Any = None,
    ) -> None:
        targets = self._network_targets(connector)
        for owner, name in targets:
            kwargs: Dict[str, Any] = {}
            if side_effect is not None:
                kwargs["side_effect"] = side_effect
            else:
                kwargs["return_value"] = copy.deepcopy(return_value)
            stack.enter_context(mock.patch.object(owner, name, **kwargs))
        if not targets:
            # 兜底：直接拦截 urllib；无网络调用的本地连接器会走子类覆盖。
            stack.enter_context(
                mock.patch(
                    "urllib.request.urlopen",
                    side_effect=side_effect
                    if side_effect is not None
                    else mock.Mock(
                        return_value=_FakeResponse(return_value)
                    ),
                )
            )

    def contract_collect_with_payload(self, connector: Any, payload: Any) -> List[Any]:
        events: List[str] = []

        def _return(*args: Any, **kwargs: Any) -> Any:
            events.append("call")
            return copy.deepcopy(payload)

        with ExitStack() as stack:
            self._patch_network(connector, stack, side_effect=_return)
            records = connector.collect(
                self.sample_start, self.sample_end, self.sample_granularity
            )
        return list(records or [])

    def _contract_http_error(self) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            f"https://api.example.com/v1/cost?api_key={CONTRACT_SECRET}",
            503,
            "Service Unavailable",
            {},
            io.BytesIO(f'{{"error":"{CONTRACT_SECRET}"}}'.encode("utf-8")),
        )

    def contract_collect_with_error(self, connector: Any) -> List[Any]:
        safe = ConnectorError(
            "HTTP 503 https://api.example.com/v1/cost -> ***"
        )
        safe.__cause__ = self._contract_http_error()

        def _raise(*args: Any, **kwargs: Any) -> Any:
            raise safe

        with ExitStack() as stack:
            self._patch_network(connector, stack, side_effect=_raise)
            records = connector.collect(
                self.sample_start, self.sample_end, self.sample_granularity
            )
        return list(records or [])

    # ---- 契约测试 ----
    def test_contract_returns_raw_records_with_safe_raw(self):
        connector = self.make_connector()
        payload = self._resolve_fixture("sample_payload")
        records = self.contract_collect_with_payload(connector, payload)
        self.assertIsInstance(records, list)
        self.assertTrue(records, "示例 fixture 应至少产出一条 RawRecord")
        for record in records:
            self.assertIsInstance(record, RawRecord)
            self.assertIsInstance(record.raw, dict)
            self.assertTrue(record.raw, "RawRecord.raw 必须保留原始字段且非空")
        rendered = json.dumps(
            [r.to_dict() for r in records], ensure_ascii=False, default=str
        )
        for secret in self._secrets_for(connector):
            self.assertNotIn(secret, rendered)

    def test_contract_empty_payload_returns_empty_without_exception(self):
        connector = self.make_connector()
        payload = self._resolve_fixture("empty_payload")
        records = self.contract_collect_with_payload(connector, payload)
        self.assertEqual(records, [])

    def test_contract_http_failure_becomes_connector_error_with_cause(self):
        if not self.contract_http_applicable:
            self.skipTest("该连接器不通过 HTTP 取数")
        connector = self.make_connector()
        with self.assertRaises(ConnectorError) as ctx:
            self.contract_collect_with_error(connector)
        self.assertIsNotNone(
            ctx.exception.__cause__, "ConnectorError 必须保留底层 __cause__"
        )
        message = str(ctx.exception)
        for secret in self._secrets_for(connector):
            self.assertNotIn(secret, message)
        self.assertNotIn("api_key=", message)

    def test_contract_recollect_dedup_keys_are_stable(self):
        normalizer = Normalizer()
        first_connector = self.make_connector()
        first_records = self.contract_collect_with_payload(
            first_connector, self._resolve_fixture("sample_payload")
        )
        second_connector = self.make_connector()
        second_records = self.contract_collect_with_payload(
            second_connector, self._resolve_fixture("sample_payload")
        )
        first_keys = {
            e.dedup_key for e in normalizer.normalize_many(first_records)
        }
        second_keys = {
            e.dedup_key for e in normalizer.normalize_many(second_records)
        }
        self.assertTrue(first_keys)
        self.assertEqual(first_keys, second_keys)

    def test_contract_metadata_is_complete_and_secret_free(self):
        connector = self.make_connector()
        meta = type(connector).metadata()
        self.assertIsInstance(meta, dict)
        for key in (
            "name",
            "label",
            "vendor",
            "supports_dimensions",
            "default_dimensions",
            "dimensions",
            "default_options",
            "capabilities",
            "credential_fields",
            "requires_credentials",
        ):
            self.assertIn(key, meta)
        self.assertEqual(meta["name"], getattr(connector, "name", ""))
        rendered = json.dumps(meta, ensure_ascii=False, default=str)
        for secret in self._secrets_for(connector):
            self.assertNotIn(secret, rendered)


class _FakeResponse:
    """简单 urllib 响应替身（供无薄包装连接器的兜底模拟）。"""

    def __init__(self, payload: Any):
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def read(self) -> bytes:
        return self._body


__all__ = ["ConnectorContractMixin", "CONTRACT_SECRET"]
