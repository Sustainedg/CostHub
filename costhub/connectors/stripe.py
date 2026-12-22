# -*- coding: utf-8 -*-
"""第一层连接器：Stripe 用量与账单。

数据来源：
    - GET https://api.stripe.com/v1/invoices
          发票列表（**本连接器的账单主来源**）。响应 ``data[]`` 每条含：
          ``id``（发票号）、``created``（unix 秒）、``currency``、``total``、``subtotal``、
          ``tax``、``status``，以及 ``lines.data[]``（每行含 ``id``、``amount``、``currency``、
          ``description``、``quantity``、``period.start/end``、
          ``pricing.pricing_details.price_id``）。
          翻页：``has_more`` + ``starting_after``。

为什么用发票而不是 meter events：
    ``/v1/billing/meter_events`` 需要开启 Stripe 的 **metered billing（按量计费）** 功能，
    并额外用 ``/v1/billing/meter_event_summaries`` 汇总，不是所有账号都有。
    发票行天然带着一个真实、稳定的交易标识（``发票号:行号``），因此以发票为主路径。

金额单位：Stripe 发票行上的 ``amount`` 是 **最小货币单位**（比如美元的分），
需要换算成主单位。这里按币种的「小数位数」换算：
零小数位币种（JPY/KRW/CLP/VND/...）不除，其余一律除以 100。

本模块只负责把厂商响应翻译成 ``RawRecord``：金额、币种、时间、供应商名保持厂商原样。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from ..core.errors import ConnectorError
from ..core.models import RECORD_TYPE_DETAIL, RawRecord
from ..core.redact import redact_text, redact_url
from .base import BaseConnector, register

SOURCE = "stripe"
VENDOR = "stripe"

BASE_URL = "https://api.stripe.com"
INVOICES_PATH = "/v1/invoices"
USER_AGENT = "costhub/1.0 (+https://github.com/costhub)"
DEFAULT_TIMEOUT = 30

# 翻页上限（防御性，避免异常情况下无限翻页）
MAX_PAGES = 50

# 零小数位币种：Stripe 的 amount 就是主单位，不需要换算
_MAJOR_EXPONENT: Dict[str, int] = {
    "jpy": 0,
    "krw": 0,
    "vnd": 0,
    "clp": 0,
    "bif": 0,
    "djf": 0,
    "gnf": 0,
    "kmf": 0,
    "mga": 0,
    "pyg": 0,
    "rwf": 0,
    "ugx": 0,
    "vuv": 0,
    "xaf": 0,
    "xof": 0,
    "xpf": 0,
}

# 其余币种一律按两位小数处理（除以 100）
_DEFAULT_MAJOR_EXPONENT = 2


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def major_exponent(currency: Optional[str]) -> int:
    """返回币种的小数位数（零小数位币种为 0，其余为 2）。"""
    if not currency:
        return _DEFAULT_MAJOR_EXPONENT
    return _MAJOR_EXPONENT.get(str(currency).strip().lower(), _DEFAULT_MAJOR_EXPONENT)


def to_major_amount(amount_minor: Any, currency: Optional[str]) -> Optional[float]:
    """把最小货币单位金额换算成主单位金额。"""
    if amount_minor is None or isinstance(amount_minor, bool):
        return None
    try:
        value = float(amount_minor)
    except (TypeError, ValueError):
        return None
    return value / (10 ** major_exponent(currency))


def unix_to_date(ts: Any) -> Optional[str]:
    """unix 秒 -> ``YYYY-MM-DD``（UTC）。"""
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _to_float(value: Any) -> Optional[float]:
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


def http_get_json(
    url: str,
    headers: Dict[str, str],
    timeout: int = DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    """标准库 urllib 发 GET 并解析 JSON。失败一律抛 ConnectorError。

    错误信息里的 URL 经 ``redact_url`` 去掉查询串，响应体 / 异常文本经
    ``redact_text`` 脱敏，避免把查询串或凭证写进日志。
    """
    safe_url = redact_url(url)
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = redact_text(exc.read().decode("utf-8", "replace"))[:500]
        except Exception:  # noqa: BLE001
            detail = ""
        raise ConnectorError(
            f"HTTP {exc.code} {safe_url} -> {detail or redact_text(exc.reason)}"
        ) from exc
    except urllib.error.URLError as exc:
        raise ConnectorError(
            f"网络请求失败 {safe_url} -> {redact_text(exc.reason)}"
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise ConnectorError(f"网络请求失败 {safe_url} -> {redact_text(exc)}") from exc
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise ConnectorError(f"响应不是合法 JSON {safe_url} -> {exc}") from exc


# --------------------------------------------------------------------------- #
# 纯解析函数（无网络，单元测试直接调）
# --------------------------------------------------------------------------- #
def parse_invoice_response(
    payload: Dict[str, Any],
    account: str,
    warnings: Optional[List[str]] = None,
) -> List[RawRecord]:
    """把 Stripe 发票列表响应翻译成 RawRecord。

    **每条发票行产出一条记录**：
      * ``transaction_id`` = ``发票号:行号``（Stripe 发票行在账号内全局唯一且稳定）；
      * ``occurred_at`` 取发票的 ``created``（unix 秒）转 ``YYYY-MM-DD``（UTC）；
      * ``amount`` = 行 ``amount`` 按币种小数位数换算成主单位；
      * ``fee_type``：带 ``period`` 的行是订阅（``subscription``），否则是 ``usage``；
        描述里出现 refund / credit 时分别为 ``refund`` / ``credit``。

    结构异常、时间无法解析或金额缺失的发票 / 行会跳过，并在 ``warnings``
    里记录发票号与行号（可定位到原始条目），不会静默丢弃。
    """
    records: List[RawRecord] = []
    if not isinstance(payload, dict):
        return records

    for inv_index, invoice in enumerate(payload.get("data") or [], start=1):
        if not isinstance(invoice, dict):
            if warnings is not None:
                warnings.append(f"Stripe 发票第 {inv_index} 条不是对象，已跳过")
            continue
        invoice_id = invoice.get("id")
        locator = invoice_id or f"第 {inv_index} 条"
        occurred = unix_to_date(invoice.get("created"))
        if not occurred:
            if warnings is not None:
                warnings.append(
                    f"Stripe 发票 {locator} 缺少或无法解析 created"
                    f"（{invoice.get('created')!r}），已跳过"
                )
            continue
        invoice_currency = invoice.get("currency")
        lines = invoice.get("lines") or {}
        if isinstance(lines, dict):
            line_items = lines.get("data") or []
        else:
            line_items = lines or []

        for line_index, line in enumerate(line_items, start=1):
            if not isinstance(line, dict):
                if warnings is not None:
                    warnings.append(
                        f"Stripe 发票 {locator} 第 {line_index} 行不是对象，已跳过"
                    )
                continue
            line_id = line.get("id")
            currency = line.get("currency") or invoice_currency
            amount = to_major_amount(line.get("amount"), currency)
            if amount is None:
                if warnings is not None:
                    warnings.append(
                        f"Stripe 发票 {locator} 第 {line_index} 行"
                        f"缺少或无法解析 amount（{line.get('amount')!r}），已跳过"
                    )
                continue

            description = line.get("description") or ""
            period = line.get("period") or {}
            pricing = line.get("pricing") or {}
            details = pricing.get("pricing_details") or {}
            price_id = details.get("price_id") or line.get("price_id")

            dims: Dict[str, Any] = {}
            if invoice_id:
                dims["INVOICE_ID"] = invoice_id
            if line_id:
                dims["LINE_ID"] = line_id
            if price_id:
                dims["PRICE_ID"] = price_id
            subscription = (
                line.get("subscription")
                or invoice.get("subscription")
                or (line.get("parent") or {}).get("subscription_item_details", {}).get("subscription")
            )
            if subscription:
                dims["SUBSCRIPTION_ID"] = subscription
            product = (
                (line.get("price") or {}).get("product")
                or (line.get("pricing") or {}).get("price_details", {}).get("product")
                or line.get("product")
            )
            if isinstance(product, dict):
                product = product.get("id") or product.get("name")
            if product:
                dims["PRODUCT"] = product

            desc_low = str(description).lower()
            if "refund" in desc_low:
                fee_type = "refund"
            elif "credit" in desc_low:
                fee_type = "credit"
            elif period:
                fee_type = "subscription"
            else:
                fee_type = "usage"

            records.append(
                RawRecord(
                    connector=SOURCE,
                    vendor=VENDOR,
                    account=account,
                    occurred_at=occurred,
                    amount=amount,
                    currency=currency,
                    tax_amount=None,  # 发票级税额无法可靠摊到行上，放进 raw
                    pretax_amount=None,
                    transaction_id=f"{invoice_id}:{line_id}" if invoice_id or line_id else None,
                    fee_type=fee_type,
                    category=None,
                    item=str(description) if description else "Stripe 账单行",
                    quantity=_to_float(line.get("quantity")),
                    unit="件",
                    granularity="DAY",
                    record_type=RECORD_TYPE_DETAIL,
                    dimensions=dims,
                    raw={
                        "invoice": {
                            "id": invoice_id,
                            "created": invoice.get("created"),
                            "currency": invoice_currency,
                            "total": invoice.get("total"),
                            "subtotal": invoice.get("subtotal"),
                            "tax": invoice.get("tax"),
                            "status": invoice.get("status"),
                            "period": invoice.get("period"),
                        },
                        "line": line,
                    },
                )
            )
    return records


# --------------------------------------------------------------------------- #
# 连接器实现
# --------------------------------------------------------------------------- #
@register(SOURCE)
class StripeConnector(BaseConnector):
    """Stripe 发票连接器。"""

    name = SOURCE
    vendor = VENDOR
    label = "Stripe"
    supports_dimensions = False
    default_options = {
        "base_url": BASE_URL,
        "page_size": 100,
        "timeout": DEFAULT_TIMEOUT,
    }
    credential_fields = ["api_key"]
    default_api_key_env = "STRIPE_API_KEY"
    capabilities = {
        "granularities": ["DAY", "MONTH"],
        "emits_total": False,
        "record_kinds": ["cost"],
        "data_start_date": None,
    }
    vendor_aliases = {
        "stripe": "stripe",
        "Stripe": "stripe",
    }
    dimension_catalog = [
        {"code": "INVOICE_STATUS", "name": "发票状态"},
        {"code": "PRICE_ID", "name": "价格 ID"},
    ]
    default_category = "payment"

    def __init__(self, account: str, options: Optional[Dict[str, Any]] = None):
        super().__init__(account, options)
        self.base_url = (self.opt("base_url") or BASE_URL).rstrip("/")
        self.timeout = int(self.opt("timeout") or DEFAULT_TIMEOUT)
        self.page_size = int(self.opt("page_size") or 100)
        self.status = self.opt("status")  # 可选：只拉某个状态的发票
        self._api_key: Optional[str] = None

    # ------------------------------------------------------------------ #
    @property
    def api_key(self) -> str:
        """惰性解析 Stripe API Key（只在真正发请求时才要求配置）。"""
        if self._api_key is None:
            self._api_key = self.resolve_secret(
                "api_key", "secret_key", "stripe_api_key"
            ) or ""
        return self._api_key

    # ------------------------------------------------------------------ #
    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }

    # ------------------------------------------------------------------ #
    def fetch_invoices(self) -> List[Dict[str, Any]]:
        """拉取并翻页发票列表，返回所有发票对象。"""
        params: List[Tuple[str, Any]] = [("limit", self.page_size)]
        if self.status:
            params.append(("status", self.status))
        url = f"{self.base_url}{INVOICES_PATH}?{urllib.parse.urlencode(params)}"

        invoices: List[Dict[str, Any]] = []
        pages = 0
        while url and pages < MAX_PAGES:
            payload = http_get_json(url, self._headers(), timeout=self.timeout)
            for invoice in payload.get("data") or []:
                if isinstance(invoice, dict):
                    invoices.append(invoice)
            if not payload.get("has_more"):
                break
            last = invoices[-1].get("id") if invoices else None
            if not last:
                break
            nxt = urllib.parse.urlsplit(url)
            query = urllib.parse.parse_qsl(nxt.query)
            query = [(k, v) for k, v in query if k != "starting_after"]
            query.append(("starting_after", last))
            url = urllib.parse.urlunsplit(
                (nxt.scheme, nxt.netloc, nxt.path, urllib.parse.urlencode(query), nxt.fragment)
            )
            pages += 1
        return invoices

    # ------------------------------------------------------------------ #
    def collect(
        self,
        start: str,
        end: str,
        granularity: str = "DAY",
        dimensions: Optional[List[str]] = None,
    ) -> List[RawRecord]:
        """采集原始记录（按发票行拆分）；被跳过的发票 / 行记进 ``warnings``。"""
        self.clear_warnings()
        try:
            invoices = self.fetch_invoices()
        except ConnectorError as exc:
            raise ConnectorError(
                f"Stripe 发票拉取失败 [{start}~{end}] -> {exc}"
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise ConnectorError(
                f"Stripe 发票拉取失败 [{start}~{end}] -> {exc}"
            ) from exc
        return parse_invoice_response(
            {"data": invoices}, self.account, warnings=self._warnings
        )


__all__ = [
    "StripeConnector",
    "SOURCE",
    "VENDOR",
    "parse_invoice_response",
    "major_exponent",
    "to_major_amount",
]
