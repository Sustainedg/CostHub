# -*- coding: utf-8 -*-
"""第一层连接器：火山引擎账单（Billing OpenAPI）。

数据来源：
    - POST ``https://billing.volcengineapi.com/``
          ``Action=ListBillDetail&Version=2022-01-01``（``Service=billing``）；
    - 请求体按自然月查询（``BillPeriod=YYYY-MM``），连接器把 ``[start, end]``
      自动拆成逐月请求；
    - 粒度映射：``DAY`` -> ``GroupPeriod=1``，``MONTH`` -> ``GroupPeriod=0``；
    - 翻页：``Limit=300``、``Offset`` 递增，复用 ``connectors/_http.py`` 的
      ``request_json`` 与 ``paginate``。

鉴权：**纯标准库实现 Volc-SigV4（HMAC-SHA256）**，独立纯函数
:func:`build_volc_signed_headers` 便于单测，不引入厂商 SDK。

本模块只负责把厂商响应翻译成 ``RawRecord``：金额、币种、时间、供应商名保持
厂商原样；缺失/非法行通过 ``add_warning()`` 留下可定位说明。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from ..core.errors import ConnectorError, CredentialError
from ..core.models import RECORD_TYPE_DETAIL, RawRecord
from ..core.redact import redact_text
from ..core.timewindow import split_month_windows
from . import _http
from ._http import request_json
from .base import BaseConnector, register

SOURCE = "volcengine"
VENDOR = "volcengine"

DEFAULT_REGION = "cn-beijing"
DEFAULT_ENDPOINT = "https://billing.volcengineapi.com/"
DEFAULT_PAGE_SIZE = 300
DEFAULT_TIMEOUT = 30
SERVICE = "billing"
ACTION = "ListBillDetail"
VERSION = "2022-01-01"
ALGORITHM = "HMAC-SHA256"
USER_AGENT = "costhub/1.0 (+https://github.com/costhub)"
MAX_PAGES = 50
TXN_SCOPE_HASH_PREFIX_LEN = 12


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


def map_billing_mode(value: Any) -> Optional[str]:
    """把火山引擎 ``BillingMode`` 映射成统一费用类型（未知值小写保留）。"""
    text = str(value or "").strip()
    if not text:
        return None
    compact = re.sub(r"[^a-z0-9]+", "", text.lower())
    if compact == "prepaid":
        return "prepaid"
    if compact == "postpaid":
        return "postpaid"
    return text.lower()


def _first_value(item: Dict[str, Any], *keys: str) -> Any:
    """按顺序取第一个非空字段值；都缺失返回 None。"""
    for key in keys:
        value = item.get(key)
        if value is not None and str(value).strip() != "":
            return value
    return None


def _env(name: Optional[str]) -> Optional[str]:
    """读取环境变量；名称为空时返回 None。"""
    return os.environ.get(name) if name else None


def build_volc_transaction_id(
    bill_id: Any,
    granularity: str,
    occurred_at: str,
    currency: str,
    item: str,
    dimensions: Dict[str, Any],
    element: Any = None,
) -> Optional[str]:
    """构造限定到稳定业务范围的火山引擎交易编号。

    原始 ``BillID`` 仍完整保留在 ``raw`` 中；这里把 ``granularity`` /
    ``occurred_at`` / ``currency`` 与计费项、厂商维度摘要拼进交易号，
    使同一 BillID 在 DAY/MONTH、跨日期、跨币种或不同明细行下互不撞键。
    重复采集同一批数据得到完全相同的编号；BillID 缺失时返回 None，
    由 L2 使用 ``synthesize_transaction_id()`` 合成。
    """
    if bill_id is None or str(bill_id).strip() == "":
        return None
    base = str(bill_id).strip()
    gran = str(granularity or "DAY").upper()
    occurred = str(occurred_at or "").strip()
    currency_norm = str(currency or "").strip().upper()
    scope = {
        "granularity": gran,
        "occurred_at": occurred,
        "currency": currency_norm,
        "item": str(item or ""),
        "element": str(element or ""),
        "dimensions": dimensions or {},
    }
    fingerprint = json.dumps(
        scope, ensure_ascii=False, sort_keys=True, default=str
    )
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[
        :TXN_SCOPE_HASH_PREFIX_LEN
    ]
    return f"{base}:{gran}:{occurred}:{currency_norm}:{digest}"


def _canonical_query(query: str) -> str:
    """按 Volc-SigV4 规则规范化查询串（逐项 URI 编码后按键值排序）。"""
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
# Volc-SigV4 签名（纯标准库）
# --------------------------------------------------------------------------- #
def derive_volc_signing_key(
    secret_access_key: str,
    date_stamp: str,
    region: str,
    service: str = SERVICE,
) -> bytes:
    """派生 Volc-SigV4 签名密钥：日 -> 地域 -> 服务 -> ``request``。"""
    k_date = _hmac_sha256(secret_access_key.encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "request")


def build_volc_signed_headers(
    method: str,
    url: str,
    body: str,
    access_key_id: str,
    access_key_secret: str,
    region: str = DEFAULT_REGION,
    service: str = SERVICE,
    now: Optional[datetime] = None,
    extra_headers: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """生成带 Volc-SigV4 ``Authorization`` 头的请求头集合。

    传入固定 ``now``（UTC）即可得到确定性的签名，便于单测校验。
    """
    parts = urlsplit(url)
    host = parts.netloc
    path = parts.path or "/"
    query = _canonical_query(parts.query)

    now = now or datetime.now(timezone.utc)
    x_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")

    payload = body.encode("utf-8") if isinstance(body, str) else bytes(body or b"")
    payload_hash = _sha256_hex(payload)

    headers: Dict[str, str] = {
        "content-type": "application/json; charset=utf-8",
        "host": host,
        "x-content-sha256": payload_hash,
        "x-date": x_date,
    }
    for key, value in (extra_headers or {}).items():
        headers[str(key).lower()] = str(value)

    sorted_keys = sorted(headers.keys())
    signed_headers = ";".join(sorted_keys)
    canonical_headers = "".join(
        f"{key}:{' '.join(str(headers[key]).split())}\n" for key in sorted_keys
    )
    canonical_request = "\n".join(
        [
            method.upper(),
            path,
            query,
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )

    scope = f"{date_stamp}/{region}/{service}/request"
    string_to_sign = "\n".join(
        [
            ALGORITHM,
            x_date,
            scope,
            _sha256_hex(canonical_request.encode("utf-8")),
        ]
    )
    signing_key = derive_volc_signing_key(
        access_key_secret, date_stamp, region, service
    )
    signature = hmac.new(
        signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    out = {key: headers[key] for key in sorted_keys}
    out["Authorization"] = (
        f"{ALGORITHM} Credential={access_key_id}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    out["User-Agent"] = USER_AGENT
    out["Accept"] = "application/json"
    return out


# --------------------------------------------------------------------------- #
# 响应解析（纯函数，无网络）
# --------------------------------------------------------------------------- #
def _raise_for_api_error(payload: Any) -> None:
    """火山引擎响应里带错误结构时抛 :class:`ConnectorError`。"""
    if not isinstance(payload, dict):
        return
    meta = payload.get("ResponseMetadata")
    error = meta.get("Error") if isinstance(meta, dict) else None
    if not error:
        error = payload.get("Error")
    if isinstance(error, dict) and error:
        code = error.get("Code") or error.get("code") or ""
        message = error.get("Message") or error.get("message") or ""
        raise ConnectorError(
            f"火山引擎返回错误: {code} {redact_text(message)}".strip()
        )


def extract_bill_page(payload: Any) -> Tuple[List[Dict[str, Any]], Optional[int]]:
    """从 ``ListBillDetail`` 响应中取出 ``(items, total)``。"""
    if not isinstance(payload, dict):
        return [], None
    result = payload.get("Result")
    if isinstance(result, list):
        return [row for row in result if isinstance(row, dict)], None
    if not isinstance(result, dict):
        result = payload
    items = (
        result.get("List")
        or result.get("list")
        or result.get("Items")
        or result.get("items")
        or []
    )
    if not isinstance(items, list):
        items = []
    total = _to_int(
        result.get(
            "Total",
            result.get("total", result.get("TotalCount")),
        )
    )
    return [row for row in items if isinstance(row, dict)], total


def parse_volcengine_items(
    items: List[Dict[str, Any]],
    account: str,
    month: str,
    granularity: str = "DAY",
    start: Optional[str] = None,
    end: Optional[str] = None,
    default_currency: str = "CNY",
    warnings: Optional[List[str]] = None,
) -> List[RawRecord]:
    """把 ``ListBillDetail`` 条目列表翻译成 ``RawRecord``。

    ``DAY`` 取 ``ExpenseDate`` / ``ExpenseBeginTime`` 并过滤越界日期；
    ``MONTH`` 取 ``BillPeriod``（缺省回退当前请求月份）。金额优先
    ``PayableAmount``，缺失时回退 ``AfterDiscountAmount``；缺失/非法行跳过并
    写入 ``warnings``（带月份、条目序号与 BillID）。
    """
    records: List[RawRecord] = []
    gran = (granularity or "DAY").upper()
    for index, item in enumerate(items or [], start=1):
        if not isinstance(item, dict):
            if warnings is not None:
                warnings.append(
                    f"火山引擎账单 {month} 第 {index} 条不是对象，已跳过"
                )
            continue
        bill_id = _first_value(item, "BillID", "BillId")
        locator = f"火山引擎账单 {month} 第 {index} 条（BillID={bill_id!r}）"

        if gran == "MONTH":
            raw_period = str(item.get("BillPeriod") or month or "").strip()
            match = re.match(r"^(\d{4})-(\d{2})", raw_period)
            if not match:
                if warnings is not None:
                    warnings.append(
                        f"{locator} BillPeriod={raw_period!r} 格式非法，已跳过"
                    )
                continue
            occurred = f"{match.group(1)}-{match.group(2)}"
        else:
            raw_date = _first_value(item, "ExpenseDate", "ExpenseBeginTime")
            occurred = _normalize_day(raw_date)
            if occurred is None:
                if warnings is not None:
                    warnings.append(
                        f"{locator} 缺少或无法解析 ExpenseDate/ExpenseBeginTime"
                        f"（{raw_date!r}），已跳过"
                    )
                continue
            if start and occurred < start:
                continue
            if end and occurred > end:
                continue

        raw_amount = item.get("PayableAmount")
        if raw_amount is None or str(raw_amount).strip() == "":
            raw_amount = item.get("AfterDiscountAmount")
        amount = _to_float(raw_amount)
        if amount is None:
            if warnings is not None:
                warnings.append(
                    f"{locator} 缺少或无法解析 PayableAmount/AfterDiscountAmount"
                    f"（{raw_amount!r}），已跳过"
                )
            continue

        dimensions: Dict[str, Any] = {}
        dim_sources = {
            "PRODUCT": ("Product",),
            "PRODUCT_NAME": ("ProductZh", "ProductName", "Product"),
            "PROJECT": ("Project", "ProjectName"),
            "REGION": ("Region",),
            "INSTANCE_ID": ("InstanceID", "InstanceId"),
            "BILLING_MODE": ("BillingMode",),
            "BILL_CATEGORY": ("BillCategory",),
        }
        for dim_key, field_names in dim_sources.items():
            value = _first_value(item, *field_names)
            if value is not None:
                dimensions[dim_key] = value

        item_name = (
            _first_value(item, "ProductZh", "Product", "Element")
            or dimensions.get("PRODUCT_NAME")
            or ""
        )
        currency = str(item.get("Currency") or default_currency or "CNY")
        transaction_id = build_volc_transaction_id(
            bill_id,
            gran,
            occurred,
            currency,
            str(item_name) if item_name is not None else "",
            dimensions,
            element=item.get("Element"),
        )
        records.append(
            RawRecord(
                connector=SOURCE,
                vendor=VENDOR,
                account=account,
                occurred_at=occurred,
                amount=amount,
                currency=currency,
                transaction_id=transaction_id,
                fee_type=map_billing_mode(item.get("BillingMode")),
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
class VolcengineConnector(BaseConnector):
    """火山引擎账单连接器。"""

    name = SOURCE
    vendor = VENDOR
    label = "火山引擎"
    supports_dimensions = True
    default_options = {
        "region": DEFAULT_REGION,
        "endpoint": DEFAULT_ENDPOINT,
        "page_size": DEFAULT_PAGE_SIZE,
        "timeout": DEFAULT_TIMEOUT,
    }
    description = "火山引擎账单明细（ListBillDetail），支持按日 / 按月与多维度归集。"
    config_schema = [
        {"key": "region", "label": "地域", "type": "string", "default": DEFAULT_REGION,
         "placeholder": DEFAULT_REGION, "group": "general"},
        {"key": "endpoint", "label": "接口地址", "type": "url", "default": DEFAULT_ENDPOINT,
         "group": "advanced"},
        {"key": "page_size", "label": "每页条数", "type": "number",
         "default": DEFAULT_PAGE_SIZE, "group": "advanced"},
        {"key": "timeout", "label": "超时（秒）", "type": "number",
         "default": DEFAULT_TIMEOUT, "group": "advanced"},
    ]
    default_dimensions = ["PRODUCT", "PROJECT", "REGION"]
    credential_fields = ["access_key_id", "access_key_secret"]
    credential_modes = [
        {"mode": "ak_env", "label": "环境变量（access_key_id_env / access_key_secret_env）"},
        {"mode": "ak", "label": "直接填写 AccessKey（不推荐）"},
    ]
    txn_scope = "account"
    full_snapshot = True
    dimension_mapping = {
        "PRODUCT": "service",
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
        "volcengine": "volcengine",
        "Volcengine": "volcengine",
        "火山引擎": "volcengine",
        "火山": "volcengine",
    }
    dimension_catalog = [
        {"code": "PRODUCT", "name": "产品"},
        {"code": "PRODUCT_NAME", "name": "产品名称"},
        {"code": "PROJECT", "name": "项目"},
        {"code": "REGION", "name": "地域"},
        {"code": "INSTANCE_ID", "name": "实例 ID"},
        {"code": "BILLING_MODE", "name": "计费模式"},
        {"code": "BILL_CATEGORY", "name": "账单分类"},
    ]
    default_category = "cloud_infra"

    def __init__(self, account: str, options: Optional[Dict[str, Any]] = None):
        super().__init__(account, options)
        self.region = str(self.opt("region") or DEFAULT_REGION)
        self.endpoint = str(self.opt("endpoint") or DEFAULT_ENDPOINT)
        self.page_size = max(1, int(self.opt("page_size") or DEFAULT_PAGE_SIZE))
        self.timeout = int(self.opt("timeout") or DEFAULT_TIMEOUT)
        self._creds: Optional[Dict[str, str]] = None

    @classmethod
    def resolve_credentials(
        cls, spec: Dict[str, Any], name: str = ""
    ) -> Dict[str, Any]:
        """解析火山引擎 AK/SK 凭证；只在账号显式配置时读取环境变量。

        支持明文 ``access_key_id`` / ``access_key_secret``，或显式环境变量名
        ``access_key_id_env`` / ``access_key_secret_env``（例如分别指向
        ``VOLCENGINE_ACCESS_KEY_ID`` / ``VOLCENGINE_ACCESS_KEY_SECRET``）。
        不会静默回落默认环境变量凭证链。
        """
        spec = spec or {}
        label = f"账号 '{name}'" if name else "账号"
        ak = spec.get("access_key_id")
        sk = spec.get("access_key_secret")
        if ak and sk:
            return {
                "access_key_id": str(ak),
                "access_key_secret": str(sk),
                "source": f"{label} 的 access_key_id/access_key_secret（明文，不推荐）",
            }
        ak_env = spec.get("access_key_id_env")
        sk_env = spec.get("access_key_secret_env")
        if ak_env or sk_env:
            if not (ak_env and sk_env):
                raise CredentialError(
                    f"{label} 的火山引擎凭证环境变量配置不完整："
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
            f"{label} 没有可用的火山引擎凭证。请在账号配置里显式配置 "
            f"access_key_id / access_key_secret，或 "
            f"access_key_id_env=VOLCENGINE_ACCESS_KEY_ID 与 "
            f"access_key_secret_env=VOLCENGINE_ACCESS_KEY_SECRET 指向环境变量。"
            f"不会静默读取默认环境变量。"
        )

    @property
    def creds(self) -> Dict[str, str]:
        """惰性解析火山引擎 AK/SK（只在真正发请求时才要求配置）。"""
        if self._creds is None:
            self._creds = {
                "access_key_id": self.resolve_secret("access_key_id") or "",
                "access_key_secret": self.resolve_secret("access_key_secret") or "",
            }
        return self._creds

    def request_url(self) -> str:
        """构造带 ``Action`` / ``Version`` 的请求 URL。"""
        sep = "&" if "?" in self.endpoint else "?"
        return f"{self.endpoint}{sep}{urlencode({'Action': ACTION, 'Version': VERSION})}"

    def build_body(
        self,
        month: str,
        granularity: str,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """构造 ``ListBillDetail`` 请求体。"""
        gran = (granularity or "DAY").upper()
        return {
            "BillPeriod": month,
            "GroupPeriod": 1 if gran == "DAY" else 0,
            "Limit": self.page_size,
            "Offset": int(offset),
        }

    def _fetch_month(
        self, month: str, granularity: str
    ) -> List[Dict[str, Any]]:
        """拉取单个自然月的全部账单条目（自动翻页）。"""
        creds = self.creds
        url = self.request_url()

        def fetch_page(cursor: Any):
            offset = int(cursor or 0)
            body = self.build_body(month, granularity, offset)
            body_text = json.dumps(body, ensure_ascii=False)
            headers = build_volc_signed_headers(
                method="POST",
                url=url,
                body=body_text,
                access_key_id=creds["access_key_id"],
                access_key_secret=creds["access_key_secret"],
                region=self.region,
                service=SERVICE,
            )
            payload = request_json(
                "POST",
                url,
                headers=headers,
                body=body_text,
                timeout=self.timeout,
            )
            _raise_for_api_error(payload)
            items, total = extract_bill_page(payload)
            next_cursor: Optional[int] = None
            if items:
                consumed = offset + len(items)
                if total is not None:
                    if consumed < total:
                        next_cursor = consumed
                elif len(items) >= self.page_size:
                    next_cursor = consumed
            return items, next_cursor

        def on_truncate(cursor: Any = None) -> None:
            self.add_warning(
                f"火山引擎账单 {month} 翻页超过上限 {MAX_PAGES} 页"
                f"（Offset 游标 {cursor}），后续数据被截断"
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
            raise ConnectorError(f"火山引擎账单采集窗口非法: {redact_text(exc)}") from exc

        records: List[RawRecord] = []
        for month, window_start, window_end in windows:
            try:
                items = self._fetch_month(month, gran)
            except ConnectorError as exc:
                raise ConnectorError(
                    f"火山引擎账单拉取失败 [{month}] -> {exc}"
                ) from (exc.__cause__ or exc)
            except Exception as exc:  # noqa: BLE001 - 统一转译为 ConnectorError
                raise ConnectorError(
                    f"火山引擎账单拉取失败 [{month}] -> {redact_text(exc)}"
                ) from exc
            records.extend(
                parse_volcengine_items(
                    items,
                    self.account,
                    month,
                    granularity=gran,
                    start=window_start,
                    end=window_end,
                    warnings=self._warnings,
                )
            )
        return records


__all__ = [
    "VolcengineConnector",
    "SOURCE",
    "VENDOR",
    "build_volc_signed_headers",
    "derive_volc_signing_key",
    "extract_bill_page",
    "parse_volcengine_items",
    "map_billing_mode",
]
