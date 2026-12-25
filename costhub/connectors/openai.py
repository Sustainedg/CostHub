# -*- coding: utf-8 -*-
"""第一层连接器：OpenAI。

数据来源（Organization 级接口，需要 Admin/Owner 权限的 API Key）：
    - GET https://api.openai.com/v1/organization/costs
          账单金额（**计费口径的事实来源**），返回 ``data[]``，
          每条含 ``object="organization.costs.result"``、``amount{value,currency}``、
          ``line_item``、``project_id``、``organization_id``；翻页用 ``next_page``。
    - GET https://api.openai.com/v1/organization/usage/completions
    - GET https://api.openai.com/v1/organization/usage/embeddings
          用量明细（token 数、请求数），返回 ``data[].results[]``。

取数源由 ``options["source"]`` 选择：``"costs"``（默认）或 ``"usage"``。

关于金额单位：``/organization/costs`` 的 ``amount.value`` 是一个**十进制字符串**，
单位就是币种本身（``"12.34"`` 表示 12.34 美元），**不是**以分为单位的整数，
因此这里直接 ``float()``，**不做 /100** 处理。

本模块只负责把厂商响应翻译成 ``RawRecord``：金额、币种、时间、供应商名保持厂商原样。
"""

from __future__ import annotations

import json
import re
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ..core.errors import ConnectorError
from ..core.models import FACT_KIND_USAGE, RECORD_TYPE_DETAIL, RawRecord
from ..core.redact import redact_text
from . import _http
from ._http import request_json
from .base import BaseConnector, register

SOURCE = "openai"
VENDOR = "openai"

BASE_URL = "https://api.openai.com"
COSTS_PATH = "/v1/organization/costs"
USAGE_PATHS = {
    "completions": "/v1/organization/usage/completions",
    "embeddings": "/v1/organization/usage/embeddings",
}
USER_AGENT = "costhub/1.0 (+https://github.com/costhub)"
DEFAULT_TIMEOUT = 30
_DEFAULT_REQUEST_JSON = request_json

# 翻页上限（防御性，避免异常情况下无限翻页）
MAX_PAGES = 50

# costs 接口的 type -> 统一费用类型
COST_TYPE_TO_FEE_TYPE = {
    "usage": "usage",
    "credits": "credit",
    "credit": "credit",
    "tax": "tax",
    "refund": "refund",
}


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def date_to_unix(value: str, end_of_day: bool = False) -> int:
    """``YYYY-MM-DD`` -> unix 秒（UTC）。``end_of_day`` 取当天 23:59:59。"""
    try:
        base = datetime.strptime(value.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except (AttributeError, ValueError) as exc:
        raise ValueError(f"日期格式应为 YYYY-MM-DD，收到: {value!r}") from exc
    if end_of_day:
        base = base.replace(hour=23, minute=59, second=59)
    return int(base.timestamp())


def unix_to_date(ts: Any) -> Optional[str]:
    """unix 秒 -> ``YYYY-MM-DD``（UTC）。"""
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def parse_line_item(line_item: Optional[str]) -> Dict[str, str]:
    """解析 costs 接口的 ``line_item`` 字符串。

    形如 ``model_name:gpt-4o,project_id:proj_x,type:usage``，
    也可能只有其中一两个片段，返回 ``{"model_name": ..., "project_id": ..., "type": ...}``。
    """
    out: Dict[str, str] = {}
    if not line_item:
        return out
    for part in str(line_item).split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        key, _, value = part.partition(":")
        key = key.strip()
        if key:
            out[key] = value.strip()
    return out


def map_fee_type(cost_type: Optional[str]) -> str:
    """把 costs 接口的 ``type`` 映射到统一费用类型，认不出来就是 ``unknown``。"""
    if not cost_type:
        return "unknown"
    return COST_TYPE_TO_FEE_TYPE.get(str(cost_type).strip().lower(), "unknown")


def _to_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    match = re.search(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _call_request_json(*args: Any, **kwargs: Any) -> Any:
    fn = request_json
    if fn is not _DEFAULT_REQUEST_JSON:
        return fn(*args, **kwargs)
    return _http.request_json(*args, **kwargs)


def http_get_json(
    url: str,
    headers: Dict[str, str],
    timeout: int = DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    """兼容旧调用点的薄包装，实际请求交给 :mod:`connectors._http`。"""
    return _call_request_json("GET", url, headers=headers, timeout=timeout)


# --------------------------------------------------------------------------- #
# 纯解析函数（无网络，单元测试直接调）
# --------------------------------------------------------------------------- #
def parse_costs_response(
    payload: Dict[str, Any],
    account: str,
    fallback_date: Optional[str] = None,
    granularity: str = "DAY",
    warnings: Optional[List[str]] = None,
) -> List[RawRecord]:
    """把 ``/v1/organization/costs`` 响应翻译成 RawRecord。

    每条 ``data[]`` 产出一条明细记录：
      * ``amount.value`` 直接按十进制字符串转 float（**不除以 100**）；
      * ``line_item`` 解析进 ``dimensions``（model / project / type 等）；
      * ``item`` 取模型名；
      * ``fee_type`` 由 ``line_item`` 里的 ``type`` 映射。

    金额缺失 / 无法解析或日期缺失的条目会跳过，并把条目序号与 id 记进
    ``warnings``（可定位到原始条目）。
    """
    records: List[RawRecord] = []
    if not isinstance(payload, dict):
        return records
    for index, entry in enumerate(payload.get("data") or [], start=1):
        if not isinstance(entry, dict):
            if warnings is not None:
                warnings.append(f"OpenAI costs 第 {index} 条不是对象，已跳过")
            continue
        entry_id = entry.get("id") or entry.get("object_id")
        locator = f"第 {index} 条（id={entry_id!r}）" if entry_id else f"第 {index} 条"
        line_item = entry.get("line_item")
        fields = parse_line_item(line_item)
        amount_block = entry.get("amount") or {}
        if not isinstance(amount_block, dict):
            amount_block = {}

        value = _to_float(amount_block.get("value"))
        if value is None:
            if warnings is not None:
                warnings.append(
                    f"OpenAI costs {locator} 缺少或无法解析 amount.value"
                    f"（{amount_block.get('value')!r}），已跳过"
                )
            continue

        # 币种：amount.currency 优先；只有当 currency 字段本身缺失时才兜底 USD，
        # 字段存在但为 null 时保持 None（不替厂商做决定）。
        if "currency" in amount_block:
            currency = amount_block.get("currency")
        else:
            currency = "USD"

        model = fields.get("model_name") or fields.get("model")
        cost_type = fields.get("type")

        dims: Dict[str, Any] = {}
        for key, val in fields.items():
            if val:
                dims[key.upper()] = val
        if entry.get("project_id"):
            dims.setdefault("PROJECT_ID", entry["project_id"])
        if entry.get("organization_id"):
            dims.setdefault("ORGANIZATION_ID", entry["organization_id"])

        occurred = unix_to_date(entry.get("start_time")) or fallback_date
        if not occurred:
            if warnings is not None:
                warnings.append(
                    f"OpenAI costs {locator} 缺少或无法解析 start_time"
                    f"（{entry.get('start_time')!r}）且无 fallback_date，已跳过"
                )
            continue

        records.append(
            RawRecord(
                connector=SOURCE,
                vendor=VENDOR,
                account=account,
                occurred_at=occurred,
                amount=value,
                currency=currency,
                transaction_id=entry.get("id") or entry.get("object_id"),
                fee_type=map_fee_type(cost_type),
                category=None,
                item=str(model) if model else (str(line_item) if line_item else "OpenAI 费用"),
                granularity=granularity,
                record_type=RECORD_TYPE_DETAIL,
                dimensions=dims,
                raw=dict(entry),
            )
        )
    return records


def parse_usage_response(
    payload: Dict[str, Any],
    account: str,
    endpoint: str = "completions",
    granularity: str = "DAY",
    warnings: Optional[List[str]] = None,
) -> List[RawRecord]:
    """把 ``/v1/organization/usage/<endpoint>`` 响应翻译成 RawRecord。

    结构：``data[]`` 是时间桶（``start_time`` / ``end_time``），
    每个桶里的 ``results[]`` 是一条按 group_by 聚合后的用量。

    注意：usage 接口 **不返回金额**，只有 token 数与请求数，
    所以 ``amount`` 为 ``None``（金额口径交给第二层 / costs 接口）。
    结构异常或时间桶缺少 ``start_time`` 的条目会跳过并记进 ``warnings``。
    """
    records: List[RawRecord] = []
    if not isinstance(payload, dict):
        return records
    for bucket_index, bucket in enumerate(payload.get("data") or [], start=1):
        if not isinstance(bucket, dict):
            if warnings is not None:
                warnings.append(f"OpenAI usage 第 {bucket_index} 个时间桶不是对象，已跳过")
            continue
        bucket_date = unix_to_date(bucket.get("start_time"))
        if not bucket_date and warnings is not None:
            warnings.append(
                f"OpenAI usage 第 {bucket_index} 个时间桶缺少或无法解析 start_time"
                f"（{bucket.get('start_time')!r}），该桶条目已跳过"
            )
        results = bucket.get("results") or []
        if not isinstance(results, list):
            results = []
        for item_index, item in enumerate(results, start=1):
            if not isinstance(item, dict):
                if warnings is not None:
                    warnings.append(
                        f"OpenAI usage 第 {bucket_index} 个时间桶第 {item_index} 条不是对象，已跳过"
                    )
                continue
            occurred = bucket_date
            if not occurred:
                continue

            model = item.get("model") or item.get("model_name")
            input_tokens = _to_float(item.get("input_tokens"))
            output_tokens = _to_float(item.get("output_tokens"))
            total_tokens = _to_float(item.get("total_tokens"))
            if total_tokens is None:
                parts = [t for t in (input_tokens, output_tokens) if t is not None]
                total_tokens = sum(parts) if parts else None
            requests = _to_float(item.get("num_model_requests"))

            dims: Dict[str, Any] = {}
            for key in (
                "model",
                "project_id",
                "api_key_id",
                "user_id",
                "admin_api_key_id",
            ):
                val = item.get(key)
                if val:
                    dims[key.upper()] = val
            # group_by 有时是字典，摊平成独立维度（dimensions 只放标量）
            group_by = item.get("group_by")
            if isinstance(group_by, dict):
                for gkey, gval in group_by.items():
                    if gval is not None:
                        dims[str(gkey).upper()] = gval
            elif group_by:
                dims["GROUP_BY"] = str(group_by)

            records.append(
                RawRecord(
                    connector=SOURCE,
                    vendor=VENDOR,
                    account=account,
                    occurred_at=occurred,
                    amount=None,
                    currency=None,
                    transaction_id=item.get("id"),
                    fee_type="usage",
                    category=None,
                    item=str(model) if model else f"OpenAI {endpoint} 用量",
                    quantity=total_tokens,
                    unit="tokens",
                    granularity=granularity,
                    record_type=RECORD_TYPE_DETAIL,
                    kind=FACT_KIND_USAGE,
                    dimensions=dims,
                    raw={"bucket_start_time": bucket.get("start_time"),
                         "bucket_end_time": bucket.get("end_time"),
                         "num_model_requests": requests,
                         **item},
                )
            )
    return records


# --------------------------------------------------------------------------- #
# 连接器实现
# --------------------------------------------------------------------------- #
@register(SOURCE)
class OpenAIConnector(BaseConnector):
    """OpenAI 连接器（组织级 costs / usage 接口）。"""

    name = SOURCE
    vendor = VENDOR
    label = "OpenAI"
    supports_dimensions = True
    default_options = {
        "base_url": BASE_URL,
        "source": "costs",
        "bucket_width": "1d",
        "limit": 180,
        "timeout": DEFAULT_TIMEOUT,
    }
    description = "OpenAI 组织级费用与用量（costs / usage 接口）。"
    config_schema = [
        {"key": "base_url", "label": "接口地址", "type": "url", "default": BASE_URL,
         "group": "general"},
        {"key": "source", "label": "取数来源", "type": "select", "default": "costs",
         "options": ["costs", "usage"], "group": "general"},
        {"key": "bucket_width", "label": "时间桶", "type": "string", "default": "1d",
         "group": "advanced"},
        {"key": "limit", "label": "每页条数", "type": "number", "default": 180,
         "group": "advanced"},
        {"key": "timeout", "label": "超时（秒）", "type": "number", "default": DEFAULT_TIMEOUT,
         "group": "advanced"},
    ]
    credential_fields = ["api_key", "organization_id"]
    txn_scope = "global"
    full_snapshot = False
    dimension_mapping = {
        "MODEL": "model",
        "PROJECT_ID": "project",
        "API_KEY_ID": "api_key",
    }
    credential_modes = [
        {"mode": "api_key_env", "label": "环境变量（api_key_env）"},
        {"mode": "api_key", "label": "直接填写 API Key（不推荐）"},
    ]
    capabilities = {
        "granularities": ["DAY", "MONTH"],
        "emits_total": False,
        "record_kinds": ["cost", "usage"],
        "data_start_date": None,
    }
    vendor_aliases = {
        "openai": "openai",
        "OpenAI": "openai",
        "azure_openai": "openai",
        "AzureOpenAI": "openai",
    }
    dimension_catalog = [
        {"code": "MODEL", "name": "模型"},
        {"code": "PROJECT_ID", "name": "项目"},
        {"code": "API_KEY_ID", "name": "API Key"},
        {"code": "USER_ID", "name": "用户"},
        {"code": "ORGANIZATION_ID", "name": "组织"},
    ]
    default_category = "ai_inference"

    def __init__(self, account: str, options: Optional[Dict[str, Any]] = None):
        super().__init__(account, options)
        self.base_url = (self.opt("base_url") or BASE_URL).rstrip("/")
        self.source = (self.opt("source") or "costs").strip().lower()
        self.bucket_width = self.opt("bucket_width") or "1d"
        self.limit = int(self.opt("limit") or 180)
        self.timeout = int(self.opt("timeout") or DEFAULT_TIMEOUT)
        self.organization_id = self.opt("organization_id")
        self._api_key: Optional[str] = None

    # ------------------------------------------------------------------ #
    @property
    def api_key(self) -> str:
        """惰性解析 OpenAI API Key（只在真正发请求时才要求配置）。"""
        if self._api_key is None:
            self._api_key = self.resolve_secret(
                "api_key", "openai_api_key", "token"
            ) or ""
        return self._api_key

    # ------------------------------------------------------------------ #
    def _headers(self) -> Dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if self.organization_id:
            headers["OpenAI-Organization"] = str(self.organization_id)
        return headers

    # ------------------------------------------------------------------ #
    def fetch_costs(self, start: str, end: str) -> List[Dict[str, Any]]:
        """拉取并翻页 costs 接口，返回所有 ``data[]`` 条目。"""
        query = urllib.parse.urlencode(
            {
                "start_time": date_to_unix(start),
                "end_time": date_to_unix(end, end_of_day=True),
                "bucket_width": self.bucket_width,
                "limit": self.limit,
            }
        )
        url = f"{self.base_url}{COSTS_PATH}?{query}"

        def fetch_page(cursor: Any):
            page_url = cursor or url
            payload = http_get_json(page_url, self._headers(), timeout=self.timeout)
            entries = [
                entry
                for entry in (payload.get("data") or [])
                if isinstance(entry, dict)
            ]
            return entries, payload.get("next_page")

        return _http.paginate(
            fetch_page,
            max_pages=MAX_PAGES,
            on_truncate=lambda _cursor: self.add_warning(
                f"OpenAI costs 翻页达到上限 {MAX_PAGES} 页，"
                f"区间 {start}~{end} 的剩余页已截断，结果可能不完整"
            ),
        )

    # ------------------------------------------------------------------ #
    def fetch_usage(self, start: str, end: str, endpoint: str) -> List[Dict[str, Any]]:
        """拉取并翻页 usage 接口，返回所有时间桶。"""
        path = USAGE_PATHS.get(endpoint)
        if not path:
            raise ConnectorError(f"未知的 OpenAI usage 接口: {endpoint}")
        query = urllib.parse.urlencode(
            [
                ("start_time", date_to_unix(start)),
                ("end_time", date_to_unix(end, end_of_day=True)),
                ("bucket_width", self.bucket_width),
                ("group_by[]", "model"),
                ("group_by[]", "api_key"),
                ("limit", self.limit),
            ]
        )
        url = f"{self.base_url}{path}?{query}"

        def fetch_page(cursor: Any):
            page_url = cursor or url
            payload = http_get_json(page_url, self._headers(), timeout=self.timeout)
            page_buckets = [
                bucket
                for bucket in (payload.get("data") or [])
                if isinstance(bucket, dict)
            ]
            return page_buckets, payload.get("next_page")

        return _http.paginate(
            fetch_page,
            max_pages=MAX_PAGES,
            on_truncate=lambda _cursor: self.add_warning(
                f"OpenAI usage({endpoint}) 翻页达到上限 {MAX_PAGES} 页，"
                f"区间 {start}~{end} 的剩余页已截断，结果可能不完整"
            ),
        )

    # ------------------------------------------------------------------ #
    def collect(
        self,
        start: str,
        end: str,
        granularity: str = "DAY",
        dimensions: Optional[List[str]] = None,
    ) -> List[RawRecord]:
        """采集原始记录。``options["source"]`` 决定走 costs 还是 usage。

        被跳过的坏条目会记进 ``warnings``（可定位到桶序号 / 条目 id）。
        """
        granularity = (granularity or "DAY").upper()
        self.clear_warnings()
        try:
            if self.source == "usage":
                endpoints = self.opt("usage_endpoints") or ["completions", "embeddings"]
                if isinstance(endpoints, str):
                    endpoints = [endpoints]
                records: List[RawRecord] = []
                for endpoint in endpoints:
                    buckets = self.fetch_usage(start, end, str(endpoint))
                    records.extend(
                        parse_usage_response(
                            {"data": buckets},
                            self.account,
                            endpoint=str(endpoint),
                            granularity=granularity,
                            warnings=self._warnings,
                        )
                    )
                return records

            rows = self.fetch_costs(start, end)
            return parse_costs_response(
                {"data": rows},
                self.account,
                fallback_date=start,
                granularity=granularity,
                warnings=self._warnings,
            )
        except ConnectorError as exc:
            raise ConnectorError(
                f"OpenAI 数据拉取失败 [{start}~{end} source={self.source}] -> {exc}"
            ) from (exc.__cause__ or exc)
        except Exception as exc:  # noqa: BLE001
            raise ConnectorError(
                f"OpenAI 数据拉取失败 [{start}~{end} source={self.source}] -> {redact_text(exc)}"
            ) from exc


__all__ = [
    "OpenAIConnector",
    "SOURCE",
    "VENDOR",
    "parse_costs_response",
    "parse_usage_response",
    "parse_line_item",
    "map_fee_type",
    "date_to_unix",
    "unix_to_date",
]
