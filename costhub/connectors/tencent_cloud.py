# -*- coding: utf-8 -*-
"""第一层连接器：腾讯云账单（Billing OpenAPI）。

数据来源：
    - POST ``https://billing.tencentcloudapi.com/``
          ``Action=DescribeBillDetail&Version=2018-07-09``（``Service=billing``）；
    - 按自然月查询：``MONTH`` 传 ``Month=YYYY-MM``，``DAY`` 传单月内
      ``BeginTime`` / ``EndTime``；连接器把 ``[start, end]`` 自动拆成单月区间；
    - 分页：``Limit=300``、``Offset`` 递增，并透传 ``Context`` 游标，复用
      ``connectors/_http.py`` 的退避重试与翻页上限告警。

鉴权：**纯标准库实现腾讯云 TC3-HMAC-SHA256**，独立纯函数
:func:`build_tc3_headers` 便于单测，不引入厂商 SDK。

``transaction_id`` 以 ``TransactionId`` 为前缀，并把粒度、日期、币种、
组件内容与厂商维度的稳定摘要拼进交易号，避免 DAY/MONTH 或多条明细撞键。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, quote, urlsplit

from ..core.errors import ConnectorError, CredentialError
from ..core.models import RECORD_TYPE_DETAIL, RawRecord
from ..core.redact import redact_text
from ..core.timewindow import split_month_windows
from . import _http
from ._http import request_json
from .base import BaseConnector, register

SOURCE = "tencent_cloud"
VENDOR = "tencent_cloud"

DEFAULT_REGION = "ap-guangzhou"
DEFAULT_ENDPOINT = "https://billing.tencentcloudapi.com/"
DEFAULT_PAGE_SIZE = 300
DEFAULT_TIMEOUT = 30
DEFAULT_CURRENCY = "CNY"
DEFAULT_AMOUNT_FIELD = "Cost"
ALLOWED_AMOUNT_FIELDS = ("Cost", "CashPayAmount")
SERVICE = "billing"
ACTION = "DescribeBillDetail"
VERSION = "2018-07-09"
ALGORITHM = "TC3-HMAC-SHA256"
USER_AGENT = "costhub/1.0 (+https://github.com/costhub)"
MAX_PAGES = 50
COMPONENT_HASH_PREFIX_LEN = 12
NEED_RECORD_NUM = 1


def _env(name: Optional[str]) -> Optional[str]:
    """读取环境变量；名称为空时返回 None。"""
    return os.environ.get(name) if name else None


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _to_float(value: Any) -> Optional[float]:
    """把金额字符串/数字转成 float；缺失或非法返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _to_int(value: Any) -> Optional[int]:
    """把分页总数转成 int；缺失或非法返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _normalize_day(value: Any) -> Optional[str]:
    """把厂商时间归一成 ``YYYY-MM-DD``；无法解析返回 None。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    match = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", text)
    if match:
        y, m, d = (int(p) for p in match.groups())
    else:
        compact = re.match(r"^(\d{4})(\d{2})(\d{2})", text)
        if not compact:
            return None
        y, m, d = (int(p) for p in compact.groups())
    try:
        return date(y, m, d).strftime("%Y-%m-%d")
    except ValueError:
        return None


def map_pay_mode(value: Any) -> Optional[str]:
    """把腾讯云 ``PayMode`` 映射成统一费用类型（未知值小写保留）。"""
    text = str(value or "").strip()
    if not text:
        return None
    compact = re.sub(r"[^a-z0-9]+", "", text.lower())
    if compact == "prepay":
        return "prepaid"
    if compact == "postpay":
        return "postpaid"
    return text.lower()


def _first_value(item: Dict[str, Any], *keys: str) -> Any:
    """按顺序取第一个非空字段值；都缺失返回 None。"""
    for key in keys:
        value = item.get(key)
        if value is not None and str(value).strip() != "":
            return value
    return None


def _canonical_query(query: str) -> str:
    """按 TC3 规则规范化查询串（逐项 URI 编码后按键值排序）。"""
    pairs = parse_qsl(query or "", keep_blank_values=True)
    encoded = sorted(
        (
            quote(str(k), safe="-_.~"),
            quote(str(v), safe="-_.~"),
        )
        for k, v in pairs
    )
    return "&".join(f"{k}={v}" for k, v in encoded)


def _hmac_sha256(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- #
# TC3-HMAC-SHA256 签名（纯标准库）
# --------------------------------------------------------------------------- #
def derive_tc3_signing_key(
    secret_key: str,
    date_stamp: str,
    service: str = SERVICE,
) -> bytes:
    """派生 TC3 签名密钥：``TC3 + SecretKey`` -> 日期 -> 服务 -> ``tc3_request``。"""
    secret_date = _hmac_sha256(("TC3" + secret_key).encode("utf-8"), date_stamp)
    secret_service = _hmac_sha256(secret_date, service)
    return _hmac_sha256(secret_service, "tc3_request")


def build_tc3_headers(
    method: str,
    url: str,
    body: str,
    access_key_id: str,
    secret_access_key: str,
    action: str = ACTION,
    version: str = VERSION,
    region: str = DEFAULT_REGION,
    service: str = SERVICE,
    timestamp: Optional[int] = None,
    now: Optional[datetime] = None,
) -> Dict[str, str]:
    """生成带 TC3 ``Authorization`` 头的请求头集合。

    传入固定 ``timestamp``（UTC 秒）或固定 ``now`` 即可得到确定性签名。
    """
    parts = urlsplit(url)
    host = parts.netloc
    canonical_uri = parts.path or "/"
    canonical_query = _canonical_query(parts.query)
    if timestamp is None:
        if now is not None:
            timestamp = int(now.timestamp())
        else:
            timestamp = int(datetime.now(timezone.utc).timestamp())
    timestamp = int(timestamp)
    date_stamp = datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d")

    content_type = "application/json; charset=utf-8"
    canonical_headers = (
        f"content-type:{content_type}\n"
        f"host:{host}\n"
    )
    signed_headers = "content-type;host"
    payload_bytes = body.encode("utf-8") if isinstance(body, str) else bytes(body or b"")
    hashed_payload = _sha256_hex(payload_bytes)
    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            canonical_query,
            canonical_headers,
            signed_headers,
            hashed_payload,
        ]
    )
    scope = f"{date_stamp}/{service}/tc3_request"
    string_to_sign = "\n".join(
        [
            ALGORITHM,
            str(timestamp),
            scope,
            _sha256_hex(canonical_request.encode("utf-8")),
        ]
    )
    signing_key = derive_tc3_signing_key(secret_access_key, date_stamp, service)
    signature = hmac.new(
        signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    headers = {
        "Content-Type": content_type,
        "Host": host,
        "X-TC-Action": action,
        "X-TC-Version": version,
        "X-TC-Timestamp": str(timestamp),
        "Authorization": (
            f"{ALGORITHM} Credential={access_key_id}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if region:
        headers["X-TC-Region"] = str(region)
    return headers


# --------------------------------------------------------------------------- #
# 响应解析（纯函数，无网络）
# --------------------------------------------------------------------------- #
def _response_body(payload: Any) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    response = payload.get("Response")
    return response if isinstance(response, dict) else payload


def _raise_for_api_error(payload: Any) -> None:
    """腾讯云响应里带 ``Response.Error`` 时抛 :class:`ConnectorError`。"""
    response = _response_body(payload)
    error = response.get("Error")
    if isinstance(error, dict) and error:
        code = error.get("Code") or ""
        message = error.get("Message") or ""
        raise ConnectorError(
            f"腾讯云返回错误: {code} {redact_text(message)}".strip()
        )


def extract_bill_page(payload: Any) -> Tuple[List[Dict[str, Any]], Optional[int], str]:
    """从 ``DescribeBillDetail`` 响应中取出 ``(items, total, context)``。"""
    response = _response_body(payload)
    items = (
        response.get("DetailSet")
        or response.get("DetailList")
        or response.get("List")
        or []
    )
    if not isinstance(items, list):
        items = []
    total = _to_int(
        response.get(
            "Total",
            response.get("total", response.get("TotalCount")),
        )
    )
    context = str(response.get("Context") or "").strip()
    return [row for row in items if isinstance(row, dict)], total, context


def build_component_transaction_id(
    item: Dict[str, Any],
    dimensions: Dict[str, Any],
    granularity: str = "DAY",
    occurred_at: str = "",
    currency: str = DEFAULT_CURRENCY,
) -> Optional[str]:
    """生成限定到稳定业务范围的腾讯云交易编号。

    原始 ``TransactionId`` 仍完整保留在 ``raw`` 中；这里把 ``granularity`` /
    ``occurred_at`` / ``currency``、组件内容（``ComponentSet``，含 0 或 1 条）
    与厂商维度一起哈希进交易号。这样同一 TransactionId 在 DAY/MONTH、跨日期、
    跨币种或被拆成多条明细时都不会撞键；重复采集结果稳定。TransactionId
    缺失时返回 None，由 L2 使用 ``synthesize_transaction_id()`` 合成。
    """
    raw_txn = _first_value(item, "TransactionId", "TransactionID")
    if raw_txn is None or str(raw_txn).strip() == "":
        return None
    txn = str(raw_txn).strip()
    raw_components = item.get("ComponentSet") or item.get("ComponentList") or []
    if not isinstance(raw_components, list):
        raw_components = []
    descriptors: List[Any] = []
    for comp in raw_components:
        if isinstance(comp, dict):
            descriptors.append(
                {
                    key: comp.get(key)
                    for key in (
                        "ComponentCode",
                        "ComponentName",
                        "ComponentType",
                        "Amount",
                    )
                }
            )
        else:
            descriptors.append(str(comp))
    gran = str(granularity or "DAY").upper()
    occurred = str(occurred_at or "").strip()
    currency_norm = str(currency or DEFAULT_CURRENCY or "").strip().upper()
    fingerprint = json.dumps(
        {
            "granularity": gran,
            "occurred_at": occurred,
            "currency": currency_norm,
            "components": descriptors,
            "dimensions": dimensions or {},
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[
        :COMPONENT_HASH_PREFIX_LEN
    ]
    return f"{txn}:{gran}:{occurred}:{currency_norm}:{digest}"


def parse_tencent_items(
    items: List[Dict[str, Any]],
    account: str,
    month: str,
    granularity: str = "DAY",
    start: Optional[str] = None,
    end: Optional[str] = None,
    amount_field: str = DEFAULT_AMOUNT_FIELD,
    currency: str = DEFAULT_CURRENCY,
    warnings: Optional[List[str]] = None,
) -> List[RawRecord]:
    """把 ``DescribeBillDetail`` 条目列表翻译成 ``RawRecord``。

    ``DAY`` 取 ``BeginTime`` 的日期部分并过滤越界日期；``MONTH`` 取请求月份
    ``YYYY-MM``。金额按 ``amount_field``（``Cost`` / ``CashPayAmount``）读取，
    ``currency`` 使用配置值。缺失/非法行跳过并写入 ``warnings``。
    """
    records: List[RawRecord] = []
    gran = (granularity or "DAY").upper()
    field_name = str(amount_field or DEFAULT_AMOUNT_FIELD)
    for index, item in enumerate(items or [], start=1):
        if not isinstance(item, dict):
            if warnings is not None:
                warnings.append(
                    f"腾讯云账单 {month} 第 {index} 条不是对象，已跳过"
                )
            continue
        txn_raw = _first_value(item, "TransactionId", "TransactionID")
        begin_raw = item.get("BeginTime")
        locator = (
            f"腾讯云账单 {month} 第 {index} 条"
            f"（TransactionId={txn_raw!r}, BeginTime={begin_raw!r}）"
        )

        if gran == "MONTH":
            occurred = str(month or "").strip()[:7]
        else:
            occurred = _normalize_day(begin_raw)
            if occurred is None:
                if warnings is not None:
                    warnings.append(
                        f"{locator} 缺少或无法解析 BeginTime，已跳过"
                    )
                continue
            if start and occurred < start:
                continue
            if end and occurred > end:
                continue

        raw_amount = item.get(field_name)
        amount = _to_float(raw_amount)
        if amount is None:
            if warnings is not None:
                warnings.append(
                    f"{locator} 缺少或无法解析 {field_name}（{raw_amount!r}），已跳过"
                )
            continue

        dimensions: Dict[str, Any] = {}
        dim_sources = {
            "BUSINESS_CODE": ("BusinessCode",),
            "PRODUCT_CODE": ("ProductCode",),
            "PROJECT": ("ProjectName", "ProjectId", "Project"),
            "REGION": ("Region",),
            "INSTANCE_ID": ("ResourceId", "InstanceId", "InstanceID"),
            "PAY_MODE": ("PayMode",),
            "ACTION_TYPE": ("ActionType",),
        }
        for dim_key, field_names in dim_sources.items():
            value = _first_value(item, *field_names)
            if value is not None:
                dimensions[dim_key] = value

        item_name = (
            _first_value(item, "ProductCodeName", "BusinessCodeName", "BusinessCode")
            or ""
        )
        record_currency = str(currency or DEFAULT_CURRENCY)
        records.append(
            RawRecord(
                connector=SOURCE,
                vendor=VENDOR,
                account=account,
                occurred_at=occurred,
                amount=amount,
                currency=record_currency,
                transaction_id=build_component_transaction_id(
                    item,
                    dimensions,
                    granularity=gran,
                    occurred_at=occurred,
                    currency=record_currency,
                ),
                fee_type=map_pay_mode(item.get("PayMode")),
                category=None,
                item=str(item_name) if item_name is not None else "",
                granularity=gran,
                record_type=RECORD_TYPE_DETAIL,
                dimensions=dimensions,
                raw=dict(item),
            )
        )
    return records


# --------------------------------------------------------------------------- #
# 连接器实现
# --------------------------------------------------------------------------- #
@register(SOURCE)
class TencentCloudConnector(BaseConnector):
    """腾讯云账单连接器。"""

    name = SOURCE
    vendor = VENDOR
    label = "腾讯云"
    supports_dimensions = True
    default_options = {
        "region": DEFAULT_REGION,
        "endpoint": DEFAULT_ENDPOINT,
        "amount_field": DEFAULT_AMOUNT_FIELD,
        "currency": DEFAULT_CURRENCY,
        "page_size": DEFAULT_PAGE_SIZE,
        "timeout": DEFAULT_TIMEOUT,
    }
    description = "腾讯云账单明细（DescribeBillDetail），支持按日 / 按月与多维度归集。"
    config_schema = [
        {"key": "region", "label": "地域", "type": "string", "default": DEFAULT_REGION,
         "placeholder": DEFAULT_REGION, "group": "general"},
        {"key": "amount_field", "label": "金额字段", "type": "select",
         "default": DEFAULT_AMOUNT_FIELD, "options": list(ALLOWED_AMOUNT_FIELDS),
         "group": "general"},
        {"key": "currency", "label": "币种", "type": "string",
         "default": DEFAULT_CURRENCY, "group": "general"},
        {"key": "endpoint", "label": "接口地址", "type": "url", "default": DEFAULT_ENDPOINT,
         "group": "advanced"},
        {"key": "page_size", "label": "每页条数", "type": "number",
         "default": DEFAULT_PAGE_SIZE, "group": "advanced"},
        {"key": "timeout", "label": "超时（秒）", "type": "number",
         "default": DEFAULT_TIMEOUT, "group": "advanced"},
    ]
    default_dimensions = ["BUSINESS_CODE", "PRODUCT_CODE", "PROJECT", "REGION"]
    credential_fields = ["access_key_id", "access_key_secret"]
    credential_modes = [
        {"mode": "ak_env", "label": "环境变量（access_key_id_env / access_key_secret_env）"},
        {"mode": "ak", "label": "直接填写 SecretId / SecretKey（不推荐）"},
    ]
    txn_scope = "account"
    full_snapshot = True
    dimension_mapping = {
        "BUSINESS_CODE": "service",
        "PRODUCT_CODE": "sku",
        "PROJECT": "project",
        "REGION": "region",
        "INSTANCE_ID": "instance",
    }
    capabilities = {
        "granularities": ["DAY", "MONTH"],
        "emits_total": False,
        "record_kinds": ["cost"],
        "fact_kinds": ["cost"],
        "data_start_date": None,
    }
    vendor_aliases = {
        "tencent_cloud": "tencent_cloud",
        "tencentcloud": "tencent_cloud",
        "Tencent Cloud": "tencent_cloud",
        "腾讯云": "tencent_cloud",
        "腾讯": "tencent_cloud",
    }
    dimension_catalog = [
        {"code": "BUSINESS_CODE", "name": "业务代码"},
        {"code": "PRODUCT_CODE", "name": "产品代码"},
        {"code": "PROJECT", "name": "项目"},
        {"code": "REGION", "name": "地域"},
        {"code": "INSTANCE_ID", "name": "实例 ID"},
        {"code": "PAY_MODE", "name": "付费模式"},
        {"code": "ACTION_TYPE", "name": "操作类型"},
    ]
    default_category = "cloud_infra"

    def __init__(self, account: str, options: Optional[Dict[str, Any]] = None):
        super().__init__(account, options)
        self.region = str(self.opt("region") or DEFAULT_REGION)
        self.endpoint = str(self.opt("endpoint") or DEFAULT_ENDPOINT)
        self.amount_field = str(self.opt("amount_field") or DEFAULT_AMOUNT_FIELD)
        if self.amount_field not in ALLOWED_AMOUNT_FIELDS:
            self.amount_field = DEFAULT_AMOUNT_FIELD
        self.currency = str(self.opt("currency") or DEFAULT_CURRENCY)
        self.page_size = max(1, int(self.opt("page_size") or DEFAULT_PAGE_SIZE))
        self.timeout = int(self.opt("timeout") or DEFAULT_TIMEOUT)
        self._creds: Optional[Dict[str, str]] = None

    @classmethod
    def resolve_credentials(
        cls, spec: Dict[str, Any], name: str = ""
    ) -> Dict[str, Any]:
        """解析腾讯云 SecretId / SecretKey 凭证（兼容 ``secret_id`` / ``secret_key``）。

        支持明文 ``access_key_id``/``access_key_secret``（或 ``secret_id`` /
        ``secret_key``），也支持显式环境变量名 ``access_key_id_env`` /
        ``access_key_secret_env``（或 ``secret_id_env`` / ``secret_key_env``）。
        只在账号显式声明环境变量名时读取环境变量，不静默回落默认凭证链。
        """
        spec = spec or {}
        label = f"账号 '{name}'" if name else "账号"
        ak = spec.get("access_key_id") or spec.get("secret_id")
        sk = spec.get("access_key_secret") or spec.get("secret_key")
        if ak and sk:
            return {
                "access_key_id": str(ak),
                "access_key_secret": str(sk),
                "source": f"{label} 的 access_key_id/access_key_secret（明文，不推荐）",
            }

        ak_env = spec.get("access_key_id_env") or spec.get("secret_id_env")
        sk_env = spec.get("access_key_secret_env") or spec.get("secret_key_env")
        if ak_env or sk_env:
            if not (ak_env and sk_env):
                raise CredentialError(
                    f"{label} 的腾讯云凭证环境变量配置不完整："
                    f"access_key_id_env 与 access_key_secret_env 需同时显式声明"
                )
            env_ak = _env(str(ak_env))
            env_sk = _env(str(sk_env))
            if env_ak and env_sk:
                return {
                    "access_key_id": env_ak,
                    "access_key_secret": env_sk,
                    "source": f"环境变量 {ak_env} / {sk_env}",
                }

        raise CredentialError(
            f"{label} 没有可用的腾讯云凭证。请在账号配置里显式配置 "
            f"access_key_id / access_key_secret（或 secret_id / secret_key），"
            f"或 access_key_id_env / access_key_secret_env 指向环境变量。"
            f"不会静默读取默认环境变量。"
        )

    @property
    def creds(self) -> Dict[str, str]:
        """惰性解析腾讯云 AK/SK（只在真正发请求时才要求配置）。"""
        if self._creds is None:
            self._creds = {
                "access_key_id": self.resolve_secret(
                    "access_key_id", "secret_id"
                )
                or "",
                "access_key_secret": self.resolve_secret(
                    "access_key_secret", "secret_key"
                )
                or "",
            }
        return self._creds

    def build_body(
        self,
        month: str,
        window_start: str,
        window_end: str,
        granularity: str,
        offset: int = 0,
        context: str = "",
    ) -> Dict[str, Any]:
        """构造 ``DescribeBillDetail`` 请求体。"""
        gran = (granularity or "DAY").upper()
        body: Dict[str, Any] = {
            "Limit": self.page_size,
            "Offset": int(offset),
            "NeedRecordNum": NEED_RECORD_NUM,
        }
        if gran == "MONTH":
            body["Month"] = month
        else:
            body["BeginTime"] = f"{window_start} 00:00:00"
            body["EndTime"] = f"{window_end} 23:59:59"
        if context:
            body["Context"] = context
        return body

    def _fetch_window(
        self,
        month: str,
        window_start: str,
        window_end: str,
        granularity: str,
    ) -> List[Dict[str, Any]]:
        """拉取单个月份窗口内的全部账单条目（自动翻页 / 透传 Context）。"""
        creds = self.creds

        def fetch_page(cursor: Any):
            if isinstance(cursor, dict):
                offset = int(cursor.get("offset") or 0)
                context = str(cursor.get("context") or "")
            else:
                offset = int(cursor or 0)
                context = ""
            body = self.build_body(
                month, window_start, window_end, granularity, offset, context
            )
            body_text = json.dumps(body, ensure_ascii=False)
            headers = build_tc3_headers(
                method="POST",
                url=self.endpoint,
                body=body_text,
                access_key_id=creds["access_key_id"],
                secret_access_key=creds["access_key_secret"],
                action=ACTION,
                version=VERSION,
                region=self.region,
                service=SERVICE,
            )
            payload = request_json(
                "POST",
                self.endpoint,
                headers=headers,
                body=body_text,
                timeout=self.timeout,
            )
            _raise_for_api_error(payload)
            items, total, next_context = extract_bill_page(payload)
            next_cursor: Optional[Dict[str, Any]] = None
            if items:
                consumed = offset + len(items)
                if total is not None:
                    has_more = consumed < total
                else:
                    has_more = len(items) >= self.page_size
                if has_more:
                    next_cursor = {
                        "offset": consumed,
                        "context": next_context,
                    }
            return items, next_cursor

        def on_truncate(cursor: Any = None) -> None:
            self.add_warning(
                f"腾讯云账单 {month} 翻页超过上限 {MAX_PAGES} 页"
                f"（游标 {cursor}），后续数据被截断"
            )

        return _http.paginate(fetch_page, max_pages=MAX_PAGES, on_truncate=on_truncate)

    def collect(
        self,
        start: str,
        end: str,
        granularity: str = "DAY",
        dimensions: Optional[List[str]] = None,
    ) -> List[RawRecord]:
        """采集 ``[start, end]`` 的账单明细，按自然月拆分请求。"""
        gran = (granularity or "DAY").upper()
        self.clear_warnings()
        try:
            windows = split_month_windows(start, end)
        except ValueError as exc:
            raise ConnectorError(f"腾讯云账单采集窗口非法: {redact_text(exc)}") from exc

        records: List[RawRecord] = []
        for month, window_start, window_end in windows:
            try:
                items = self._fetch_window(
                    month, window_start, window_end, gran
                )
            except ConnectorError as exc:
                raise ConnectorError(
                    f"腾讯云账单拉取失败 [{month}] -> {exc}"
                ) from (exc.__cause__ or exc)
            except Exception as exc:  # noqa: BLE001 - 统一转译为 ConnectorError
                raise ConnectorError(
                    f"腾讯云账单拉取失败 [{month}] -> {redact_text(exc)}"
                ) from exc
            records.extend(
                parse_tencent_items(
                    items,
                    self.account,
                    month,
                    granularity=gran,
                    start=window_start,
                    end=window_end,
                    amount_field=self.amount_field,
                    currency=self.currency,
                    warnings=self._warnings,
                )
            )
        return records


__all__ = [
    "TencentCloudConnector",
    "SOURCE",
    "VENDOR",
    "build_tc3_headers",
    "derive_tc3_signing_key",
    "extract_bill_page",
    "parse_tencent_items",
    "build_component_transaction_id",
    "map_pay_mode",
]
