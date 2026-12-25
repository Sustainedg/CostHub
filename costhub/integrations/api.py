# -*- coding: utf-8 -*-
"""第四层 · API 推送。

把统一费用以 JSON 报文 POST/PUT 给外部系统（财务中台、看板服务、自建接口…）。

报文格式::

    {
      "source": "costhub",
      "version": 1,
      "base_currency": "CNY",
      "sent_at": "2026-12-01T10:00:00+00:00",
      "idempotency_key": "<sha256>",
      "granularity": "DAY",
      "count": 3,
      "items": [ <expense.to_dict()>, ... ]
    }

**粒度隔离**：DAY 与 MONTH 是两套独立数据（架构 §3.2），把两套混在一个报文里
会让接收方一求和就翻倍。因此按粒度**拆成多个批次**发出去——每个报文只含
一种粒度，并在报文头写明 ``granularity``，接收方可以安全地各自汇总。

只依赖标准库 ``urllib.request``，不引入任何第三方 HTTP 库。
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..core.models import Expense
from ..core.redact import redact_url
from .base import (
    BaseIntegration,
    IntegrationError,
    http_post_json,
    register,
    split_by_granularity,
)

#: 报文里的协议版本
PAYLOAD_VERSION = 1

#: 默认批大小
DEFAULT_BATCH_SIZE = 500

#: 默认超时（秒）
DEFAULT_TIMEOUT = 30.0


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _now_iso() -> str:
    """当前 UTC 时间的 ISO8601 字符串。"""
    return datetime.now(timezone.utc).isoformat()


def _resolve_token(options: Dict[str, Any]) -> Optional[str]:
    """取 Bearer token：先看明文 ``token``，再看 ``token_env`` 指定的环境变量。"""
    token = options.get("token")
    if token:
        return str(token)
    env_name = options.get("token_env")
    if env_name:
        value = os.environ.get(str(env_name))
        if value:
            return value
    return None


def _resolve_api_key(options: Dict[str, Any]) -> Optional[str]:
    """取 ``X-API-Key``：明文 ``api_key`` 或 ``api_key_env`` 指定的环境变量。"""
    api_key = options.get("api_key")
    if api_key:
        return str(api_key)
    env_name = options.get("api_key_env")
    if env_name:
        value = os.environ.get(str(env_name))
        if value:
            return value
    return None


def _base_currency(expenses: List[Expense]) -> str:
    """这批费用的基准币种（取第一个非空的）。"""
    for expense in expenses:
        if expense.base_currency:
            return expense.base_currency
    return "CNY"


def _batch_size(options: Dict[str, Any]) -> int:
    """批大小，至少 1。"""
    try:
        size = int(options.get("batch_size") or DEFAULT_BATCH_SIZE)
    except (TypeError, ValueError):
        size = DEFAULT_BATCH_SIZE
    return max(1, size)


def build_headers(
    options: Dict[str, Any], idempotency_key: str
) -> Dict[str, str]:
    """组装 HTTP 请求头（含幂等键与可选鉴权）。"""
    headers: Dict[str, str] = {
        "Content-Type": "application/json",
        "Idempotency-Key": idempotency_key,
    }
    token = _resolve_token(options)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    api_key = _resolve_api_key(options)
    if api_key:
        headers["X-API-Key"] = api_key
    return headers


# --------------------------------------------------------------------------- #
# 业务出口
# --------------------------------------------------------------------------- #
@register("api")
class ApiIntegration(BaseIntegration):
    """API 推送。"""

    name = "api"
    label = "API"
    required_options: List[str] = ["url"]
    description = "把费用以 JSON 报文 POST/PUT 给外部系统，按粒度拆批。"
    config_schema = [
        {"key": "url", "label": "接口地址", "type": "url", "required": True,
         "group": "general"},
        {"key": "method", "label": "请求方法", "type": "select", "default": "POST",
         "options": ["POST", "PUT"], "group": "general"},
        {"key": "token", "label": "Bearer Token", "type": "secret",
         "env_fallback": True, "group": "credential"},
        {"key": "api_key", "label": "X-API-Key", "type": "secret",
         "env_fallback": True, "group": "credential"},
        {"key": "batch_size", "label": "批大小", "type": "number",
         "default": DEFAULT_BATCH_SIZE, "group": "advanced"},
        {"key": "timeout", "label": "超时（秒）", "type": "number",
         "default": DEFAULT_TIMEOUT, "group": "advanced"},
    ]

    # ------------------------------------------------------------------ #
    def deliver(
        self,
        expenses: List[Expense],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """把费用推送到一个 HTTP 接口。

        返回 ``{"ok":True,"target":"api","url":...,"count":N,"batches":K,
        "statuses":[...]}``（``url`` 已去掉查询串与用户信息，避免回显凭证）。

        不支持的 ``method`` 或非 2xx 响应抛 :class:`IntegrationError`。
        """
        self.validate(expenses)
        expenses = list(expenses or [])

        url = str(self.require("url"))
        # method 可以来自 options（配置里写死），也可以由本次调用的 context 覆盖。
        # 校验放在发请求之前，非法 method 一定要在这里就报出来，不能先连了网再发现。
        method = str((context or {}).get("method") or self.opt("method") or "POST").upper()
        if method not in ("POST", "PUT"):
            raise IntegrationError(
                f"[{self.name}] 不支持的 method: {method}（只支持 POST/PUT）"
            )
        timeout = float(self.opt("timeout", DEFAULT_TIMEOUT))
        size = _batch_size(self.options)
        base_currency = str(self.opt("base_currency") or _base_currency(expenses))

        # 按粒度拆批：每个报文只含一种粒度，接收方各自汇总不会翻倍。
        by_granularity = split_by_granularity(expenses)
        batches: List[List[Expense]] = []
        for key in sorted(by_granularity):
            items = by_granularity[key]
            batches.extend(
                items[i : i + size] for i in range(0, len(items), size)
            )
        if not batches:
            # 一条都没有时仍然发一个空报文（保持「每次调用必有请求」的行为）
            batches = [[]]

        statuses: List[int] = []
        sent = 0
        for batch in batches:
            key = self.idempotency_key(batch)
            gran = sorted({(e.granularity or "").upper() for e in batch})
            payload = {
                "source": "costhub",
                "version": PAYLOAD_VERSION,
                "base_currency": base_currency,
                "sent_at": _now_iso(),
                "idempotency_key": key,
                "granularity": gran[0] if len(gran) == 1 else "",
                "count": len(batch),
                "items": [e.to_dict() for e in batch],
            }
            status, _text = http_post_json(
                url,
                payload,
                headers=build_headers(self.options, key),
                method=method,
                timeout=timeout,
                context=f"[{self.name}]",
            )
            statuses.append(status)
            sent += len(batch)

        return {
            "ok": True,
            "target": self.name,
            "url": redact_url(url),
            "method": method,
            "count": sent,
            "batches": len(batches),
            "statuses": statuses,
            "idempotency_key": self.idempotency_key(expenses),
        }


__all__ = [
    "ApiIntegration",
    "PAYLOAD_VERSION",
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_TIMEOUT",
    "build_headers",
]
