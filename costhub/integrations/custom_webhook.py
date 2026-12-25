# -*- coding: utf-8 -*-
"""第四层 · 零代码自定义 Webhook / 财务 API。

用户只配置字段映射（``field_mapping``）与分类→会计科目映射（``account_mapping``），
无需写代码即可把费用推送到任意财务接口。每批请求附带
``X-CostHub-Idempotency-Key``（同一批数据重试复用同一幂等键）；某批失败时把
已成功批的 ``dedup_key`` 放进异常对象的 ``delivered_keys``，供入口层精确记账、
下次只补送失败批。
"""

from __future__ import annotations

import base64
import os
from typing import Any, Dict, List, Optional, Tuple

from ..core.errors import IntegrationError
from ..core.models import Expense, compute_dedup_key
from ..core.redact import redact_text, redact_url
from .base import (
    BaseIntegration,
    http_post_json,
    register,
    split_by_granularity,
)
from .custom_common import ensure_dict, expense_field_map, resolve_expense_field

#: 默认批大小
DEFAULT_BATCH_SIZE = 50
#: 默认超时（秒）
DEFAULT_TIMEOUT = 30.0
#: 默认请求方法
DEFAULT_METHOD = "POST"
#: 默认包装键
DEFAULT_WRAPPER_KEY = "items"

#: 无自定义映射时的默认字段映射
DEFAULT_FIELD_MAPPING: Dict[str, str] = {
    "voucher_date": "period",
    "period": "period",
    "granularity": "granularity",
    "record_type": "record_type",
    "account": "account",
    "vendor": "vendor",
    "category": "category",
    "item": "item",
    "amount": "amount_base",
    "currency": "base_currency",
    "original_amount": "amount",
    "original_currency": "currency",
    "transaction_id": "transaction_id",
}


def _positive_int(value: Any, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, number)


def _positive_timeout(value: Any, default: float) -> float:
    """超时必须是正数；非法配置抛 :class:`IntegrationError`。"""
    if value in (None, ""):
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise IntegrationError(
            f"[custom_webhook] timeout 必须是正数，收到: {value!r}"
        ) from exc
    if number <= 0:
        raise IntegrationError(
            f"[custom_webhook] timeout 必须大于 0，收到: {value!r}"
        )
    return number


def _auth_secret(options: Dict[str, Any], auth_type: str) -> Optional[str]:
    """取鉴权密钥：明文优先，其次显式声明的 ``auth_secret_env``。"""
    secret = options.get("auth_secret")
    if secret not in (None, ""):
        return str(secret)
    env_name = str(options.get("auth_secret_env") or "").strip()
    if env_name:
        value = os.environ.get(env_name)
        if value not in (None, ""):
            return value
        if auth_type not in ("none", ""):
            raise IntegrationError(
                f"[custom_webhook] auth_secret 绑定的环境变量 '{env_name}' 未设置"
            )
    return None


def build_custom_headers(
    options: Dict[str, Any], idempotency_key: str
) -> Dict[str, str]:
    """组装请求头（幂等键 + 可选鉴权），错误信息不回显密钥。"""
    headers: Dict[str, str] = {
        "Content-Type": "application/json",
        "X-CostHub-Idempotency-Key": idempotency_key,
    }
    auth_type = str(options.get("auth_type") or "none").strip().lower()
    if auth_type in ("", "none"):
        return headers
    secret = _auth_secret(options, auth_type)
    if not secret:
        raise IntegrationError(
            f"[custom_webhook] auth_type={auth_type} 需要配置 auth_secret"
        )
    if auth_type == "bearer":
        headers["Authorization"] = f"Bearer {secret}"
    elif auth_type == "header":
        header_name = str(options.get("auth_header_name") or "X-API-Key").strip()
        headers[header_name or "X-API-Key"] = secret
    elif auth_type == "basic":
        token = base64.b64encode(secret.encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
    else:
        raise IntegrationError(
            f"[custom_webhook] 不支持的 auth_type: {auth_type}"
            "（只支持 none/bearer/header/basic）"
        )
    return headers


@register("custom_webhook")
class CustomWebhookIntegration(BaseIntegration):
    """自定义 Webhook / 财务 API。"""

    name = "custom_webhook"
    label = "自定义 Webhook / 财务 API"
    required_options: List[str] = ["url"]
    delivery_mode = "append"
    description = "通过字段映射把费用推送到任意财务 API，按批幂等并支持部分失败重试。"
    config_schema = [
        {"key": "url", "label": "接口地址", "type": "url", "required": True,
         "group": "general"},
        {"key": "method", "label": "请求方法", "type": "select",
         "default": DEFAULT_METHOD, "options": ["POST", "PUT"], "group": "general"},
        {"key": "auth_type", "label": "鉴权方式", "type": "select",
         "default": "none", "options": ["none", "bearer", "header", "basic"],
         "group": "credential"},
        {"key": "auth_header_name", "label": "自定义鉴权头名称", "type": "string",
         "default": "X-API-Key", "group": "credential"},
        {"key": "auth_secret", "label": "鉴权密钥", "type": "secret",
         "env_fallback": True, "group": "credential"},
        {"key": "field_mapping", "label": "字段映射（输出字段 -> Expense 路径）",
         "type": "kv_map", "default": {}, "group": "general",
         "description": "如 {\"voucher_date\": \"period\", \"subject\": \"mapped_subject\"}"},
        {"key": "account_mapping", "label": "科目映射（费用分类 -> 会计科目）",
         "type": "kv_map", "default": {}, "group": "general"},
        {"key": "batch_size", "label": "每批条数", "type": "number",
         "default": DEFAULT_BATCH_SIZE, "group": "advanced"},
        {"key": "payload_wrapper_key", "label": "报文包装键",
         "type": "string", "default": DEFAULT_WRAPPER_KEY, "group": "advanced",
         "description": "如 items；留空时直接发送数组"},
        {"key": "timeout", "label": "超时（秒）", "type": "number",
         "default": DEFAULT_TIMEOUT, "group": "advanced"},
    ]

    def _mapped_item(self, expense: Expense) -> Dict[str, Any]:
        mapping = ensure_dict(self.opt("field_mapping"))
        if not mapping:
            mapping = DEFAULT_FIELD_MAPPING
        account_mapping = ensure_dict(self.opt("account_mapping"))
        field_map = expense_field_map(expense)
        return {
            str(out_key): resolve_expense_field(
                expense, source_path, account_mapping, field_map
            )
            for out_key, source_path in mapping.items()
        }

    def _batch_payload(self, batch: List[Expense]) -> Any:
        items = [self._mapped_item(expense) for expense in batch]
        wrapper = self.opt("payload_wrapper_key")
        wrapper_key = str(wrapper).strip() if wrapper is not None else DEFAULT_WRAPPER_KEY
        if wrapper_key:
            return {wrapper_key: items}
        return items

    def deliver(
        self,
        expenses: List[Expense],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """分批推送到配置的 HTTP 接口。

        空输入直接返回 ``ok=True`` 且不发请求；任意一批失败抛
        :class:`IntegrationError`，异常对象带 ``delivered_keys`` /
        ``failed_keys`` / ``report``，便于调用方精确记录部分成功。
        """
        self.validate(expenses)
        expenses = list(expenses or [])
        url = str(self.require("url"))
        method = str(self.opt("method") or DEFAULT_METHOD).strip().upper()
        if method not in ("POST", "PUT"):
            raise IntegrationError(
                f"[{self.name}] 不支持的 method: {method}（只支持 POST/PUT）"
            )
        timeout = _positive_timeout(
            self.opt("timeout", DEFAULT_TIMEOUT), DEFAULT_TIMEOUT
        )
        batch_size = _positive_int(
            self.opt("batch_size", DEFAULT_BATCH_SIZE), DEFAULT_BATCH_SIZE
        )

        if not expenses:
            return {
                "ok": True,
                "target": self.name,
                "count": 0,
                "batches": 0,
                "delivered_keys": [],
                "failed_keys": [],
                "idempotency_key": self.idempotency_key([]),
            }

        # 粒度纪律：先按粒度分桶，确保单个 HTTP 报文绝不混入 DAY + MONTH。
        chunks: List[Tuple[str, List[Expense]]] = []
        by_granularity = split_by_granularity(expenses)
        for gran in sorted(by_granularity):
            bucket = sorted(
                by_granularity[gran],
                key=lambda e: (
                    e.period or "",
                    e.account or "",
                    e.transaction_id or "",
                    e.dedup_key or "",
                ),
            )
            for i in range(0, len(bucket), batch_size):
                chunks.append((gran, bucket[i : i + batch_size]))
        delivered_keys: List[str] = []
        statuses: List[int] = []

        for index, (granularity, batch) in enumerate(chunks, start=1):
            keys = [
                e.dedup_key or compute_dedup_key(e)
                for e in batch
            ]
            key = self.idempotency_key(batch)
            payload = self._batch_payload(batch)
            headers = build_custom_headers(self.options, key)
            if granularity:
                headers["X-CostHub-Granularity"] = granularity
            try:
                status, _text = http_post_json(
                    url,
                    payload,
                    headers=headers,
                    method=method,
                    timeout=timeout,
                    context=f"[{self.name}]",
                )
            except IntegrationError as exc:
                failed_keys = [
                    e.dedup_key or compute_dedup_key(e)
                    for _gran, rest in chunks[index - 1 :]
                    for e in rest
                ]
                report = {
                    "ok": False,
                    "target": self.name,
                    "url": redact_url(url),
                    "method": method,
                    "count": len(delivered_keys),
                    "batches": len(chunks),
                    "failed_batch": index,
                    "granularity": granularity,
                    "delivered_keys": list(delivered_keys),
                    "failed_keys": failed_keys,
                    "message": redact_text(str(exc)),
                }
                exc.delivered_keys = list(delivered_keys)
                exc.failed_keys = list(failed_keys)
                exc.report = report
                raise
            statuses.append(status)
            delivered_keys.extend(keys)

        return {
            "ok": True,
            "target": self.name,
            "url": redact_url(url),
            "method": method,
            "count": len(delivered_keys),
            "batches": len(chunks),
            "statuses": statuses,
            "delivered_keys": delivered_keys,
            "failed_keys": [],
            "idempotency_key": self.idempotency_key(expenses),
        }


__all__ = [
    "CustomWebhookIntegration",
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_TIMEOUT",
    "DEFAULT_FIELD_MAPPING",
    "build_custom_headers",
]
