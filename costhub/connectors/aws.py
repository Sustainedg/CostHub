# -*- coding: utf-8 -*-
"""第一层连接器：AWS Cost Explorer。

数据来源：
    - POST https://ce.us-east-1.amazonaws.com/
          Cost Explorer ``GetCostAndUsage``，body 大致是::

              {
                "TimePeriod": {"Start": "2026-01-01", "End": "2026-01-31"},
                "Granularity": "DAILY",
                "Metrics": ["UnblendedCost"],
                "GroupBy": [{"Type": "DIMENSION", "Key": "SERVICE"}],
                "NextPageToken": "..."
              }

      响应结构：``ResultsByTime[]`` -> ``TimePeriod{Start,End}`` + ``Groups[]``，
      每个 ``Groups[]`` 有 ``Keys[]``（与 GroupBy 顺序一一对应）与
      ``Metrics.UnblendedCost{Amount,Unit}``；翻页用 ``NextPageToken``。

鉴权：**手写 AWS Signature Version 4**（只用标准库 ``hmac``/``hashlib``，
不引入 boto3）。服务名 ``ce``，host ``ce.<region>.amazonaws.com``。

关于金额：Cost Explorer 的金额单位恒为 **USD**（``Unit`` 字段通常也是 ``USD``），
所以这里固定按 ``USD`` 落库，并在 ``raw`` 里保留原始 ``Amount`` 字符串。

关于粒度：``TimePeriod.End`` 在 AWS 侧是 **开区间**，
所以日粒度会传 ``end + 1 天``，月粒度会传「结束月的下个月 1 号」。

本模块只负责把厂商响应翻译成 ``RawRecord``：金额、币种、时间、供应商名保持厂商原样。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from ..core.errors import ConnectorError
from ..core.models import RECORD_TYPE_DETAIL, RawRecord
from ..core.redact import redact_text, redact_url
from .base import BaseConnector, register

SOURCE = "aws"
VENDOR = "aws"

DEFAULT_REGION = "us-east-1"
SERVICE = "ce"
ALGORITHM = "AWS4-HMAC-SHA256"
USER_AGENT = "costhub/1.0 (+https://github.com/costhub)"
DEFAULT_TIMEOUT = 60

# 允许按维度分组（Cost Explorer 支持的 DIMENSION key）
SUPPORTED_GROUP_BY = [
    "SERVICE",
    "LINKED_ACCOUNT",
    "REGION",
    "USAGE_TYPE",
    "OPERATION",
    "INSTANCE_TYPE",
]

# 翻页上限（防御性，避免异常情况下无限翻页）
MAX_PAGES = 50


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _parse_date(value: str) -> date:
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except (TypeError, ValueError) as exc:
        raise ValueError(f"日期格式应为 YYYY-MM-DD，收到: {value!r}") from exc


def _fmt(d: date) -> str:
    return d.strftime("%Y-%m-%d")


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


def normalize_group_by(dimensions: Optional[List[str]]) -> List[str]:
    """把用户传入的维度列表规整成 Cost Explorer 的 GroupBy key 列表。"""
    if not dimensions:
        return ["SERVICE"]
    out: List[str] = []
    for dim in dimensions:
        key = str(dim).strip().upper()
        if key in SUPPORTED_GROUP_BY and key not in out:
            out.append(key)
    return out or ["SERVICE"]


def build_time_period(start: str, end: str, granularity: str) -> Dict[str, str]:
    """构造 Cost Explorer 的 ``TimePeriod``（End 为开区间）。"""
    s = _parse_date(start)
    e = _parse_date(end)
    if e < s:
        raise ValueError(f"end({end}) 早于 start({start})")
    if (granularity or "DAY").upper() == "MONTH":
        first = s.replace(day=1)
        last = e.replace(day=1)
        nxt = _add_months(last, 1)
        return {"Start": _fmt(first), "End": _fmt(nxt)}
    return {"Start": _fmt(s), "End": _fmt(e + timedelta(days=1))}


def _add_months(d: date, months: int) -> date:
    """加若干月，返回目标月份的 **1 号**（用于构造开区间的 End）。"""
    idx = d.year * 12 + (d.month - 1) + months
    year, month = idx // 12, idx % 12 + 1
    return date(year, month, 1)


def derive_fee_type(group_values: List[str]) -> str:
    """根据分组值推断费用类型。

    以 ``Tax`` 开头的值（如 ``Tax`` / ``TaxFee``）-> ``tax``；
    含 ``Credit`` -> ``credit``；含 ``Refund`` -> ``refund``；含 ``Upfront`` -> ``prepaid``；
    其余 -> ``usage``。
    """
    values = [str(v) for v in group_values if v]
    for value in values:
        if value.lower().startswith("tax"):
            return "tax"
    for value in values:
        low = value.lower()
        if "credit" in low:
            return "credit"
        if "refund" in low:
            return "refund"
        if "upfront" in low:
            return "prepaid"
    return "usage"


# --------------------------------------------------------------------------- #
# AWS Signature Version 4
# --------------------------------------------------------------------------- #
def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def derive_signing_key(
    secret_access_key: str, date_stamp: str, region: str, service: str = SERVICE
) -> bytes:
    """SigV4 签名密钥派生：``AWS4<secret>`` -> date -> region -> service -> aws4_request。"""
    k_date = _hmac(f"AWS4{secret_access_key}".encode("utf-8"), date_stamp)
    k_region = _hmac(k_date, region)
    k_service = _hmac(k_region, service)
    return _hmac(k_service, "aws4_request")


def build_signed_headers(
    method: str,
    url: str,
    body: str,
    access_key_id: str,
    secret_access_key: str,
    region: str,
    session_token: Optional[str] = None,
    service: str = SERVICE,
    now: Optional[datetime] = None,
    extra_headers: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """生成带 SigV4 ``Authorization`` 头的请求头集合。

    ``extra_headers`` 用于补充业务头（如 Cost Explorer 的 ``X-Amz-Target``），
    这些头会一并参与签名。
    """
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    host = parts.netloc
    path = parts.path or "/"
    query = parts.query

    now = now or datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")

    payload_hash = _sha256_hex(body.encode("utf-8"))

    headers: Dict[str, str] = {
        # Cost Explorer 走的是 query 协议：body 是 JSON，但 Content-Type 是
        # x-amz-www-form-urlencoded（与 AWS SDK 的实际请求保持一致）。
        "content-type": "application/x-amz-www-form-urlencoded; charset=utf-8",
        "host": host,
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
    }
    if session_token:
        headers["x-amz-security-token"] = session_token
    for key, value in (extra_headers or {}).items():
        headers[str(key).lower()] = str(value)

    signed_headers = ";".join(sorted(headers.keys()))
    canonical_headers = "".join(
        f"{k}:{' '.join(str(headers[k]).split())}\n" for k in sorted(headers.keys())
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

    scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        [
            ALGORITHM,
            amz_date,
            scope,
            _sha256_hex(canonical_request.encode("utf-8")),
        ]
    )

    signing_key = derive_signing_key(secret_access_key, date_stamp, region, service)
    signature = hmac.new(
        signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    out = {k: headers[k] for k in headers}
    out["Authorization"] = (
        f"{ALGORITHM} Credential={access_key_id}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    out["User-Agent"] = USER_AGENT
    out["Accept"] = "application/json"
    return out


def post_json(
    url: str,
    headers: Dict[str, str],
    body: str,
    timeout: int = DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    """标准库 urllib 发 POST 并解析 JSON。失败一律抛 ConnectorError。

    错误信息里的 URL 经 ``redact_url`` 去掉查询串，响应体 / 异常文本经
    ``redact_text`` 脱敏，避免把签名参数或凭证写进日志。
    """
    safe_url = redact_url(url)
    request = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", "replace")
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
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConnectorError(f"响应不是合法 JSON {safe_url} -> {exc}") from exc


# --------------------------------------------------------------------------- #
# 纯解析函数（无网络，单元测试直接调）
# --------------------------------------------------------------------------- #
def parse_cost_explorer_response(
    payload: Dict[str, Any],
    account: str,
    granularity: str = "DAY",
    group_by: Optional[List[str]] = None,
    warnings: Optional[List[str]] = None,
) -> List[RawRecord]:
    """把 Cost Explorer 响应翻译成 RawRecord。

    每个 ``(时间桶, 分组)`` 产出一条明细记录：
      * ``amount`` = ``Groups[].Metrics.UnblendedCost.Amount``（字符串转 float）；
      * ``currency`` = ``Unit`` 字段，缺失时按 USD 兜底（Cost Explorer 只出 USD）；
      * ``item`` = 第一个分组值（例如服务名）；
      * ``dimensions`` = ``{维度名: 分组值}``，维度名按 GroupBy 顺序对应。

    缺少 ``TimePeriod.Start`` 的时间桶或缺少 ``UnblendedCost.Amount`` 的分组会
    跳过，并把桶序号 / 起始日期与 ``Keys`` 记进 ``warnings``（可定位到原始条目）。
    """
    records: List[RawRecord] = []
    if not isinstance(payload, dict):
        return records
    dims_order = list(group_by or ["SERVICE"])
    granularity = (granularity or "DAY").upper()

    for bucket_index, bucket in enumerate(payload.get("ResultsByTime") or [], start=1):
        if not isinstance(bucket, dict):
            if warnings is not None:
                warnings.append(f"AWS Cost Explorer 第 {bucket_index} 个时间桶不是对象，已跳过")
            continue
        period = bucket.get("TimePeriod") or {}
        start = period.get("Start")
        if not start:
            if warnings is not None:
                warnings.append(
                    f"AWS Cost Explorer 第 {bucket_index} 个时间桶缺少 TimePeriod.Start"
                    f"（TimePeriod={period!r}），已跳过"
                )
            continue
        occurred = str(start)[:7] if granularity == "MONTH" else str(start)

        for group_index, group in enumerate(bucket.get("Groups") or [], start=1):
            if not isinstance(group, dict):
                if warnings is not None:
                    warnings.append(
                        f"AWS Cost Explorer 时间桶 {start} 第 {group_index} 组不是对象，已跳过"
                    )
                continue
            keys = [str(k) for k in (group.get("Keys") or [])]
            metrics = group.get("Metrics") or {}
            unblended = metrics.get("UnblendedCost") or {}
            raw_amount = unblended.get("Amount")
            amount = _to_float(raw_amount)
            if amount is None:
                if warnings is not None:
                    warnings.append(
                        f"AWS Cost Explorer 时间桶 {start} 第 {group_index} 组"
                        f"（Keys={keys!r}）缺少或无法解析 UnblendedCost.Amount"
                        f"（{raw_amount!r}），已跳过"
                    )
                continue
            blended = metrics.get("BlendedCost") or {}
            currency = (
                unblended.get("Unit")
                or blended.get("Unit")
                or "USD"  # Cost Explorer 的计价币种恒为 USD
            )

            dims: Dict[str, Any] = {}
            for idx, value in enumerate(keys):
                name = dims_order[idx] if idx < len(dims_order) else f"KEY_{idx}"
                dims[name] = value

            records.append(
                RawRecord(
                    connector=SOURCE,
                    vendor=VENDOR,
                    account=account,
                    occurred_at=occurred,
                    amount=amount,
                    currency=currency,
                    transaction_id=None,  # Cost Explorer 没有逐行发票号
                    fee_type=derive_fee_type(keys),
                    category=None,
                    item=keys[0] if keys else "AWS 用量",
                    granularity=granularity,
                    record_type=RECORD_TYPE_DETAIL,
                    dimensions=dims,
                    raw={"TimePeriod": period, "Keys": keys, "Metrics": metrics},
                )
            )
    return records


# --------------------------------------------------------------------------- #
# 连接器实现
# --------------------------------------------------------------------------- #
@register(SOURCE)
class AWSConnector(BaseConnector):
    """AWS Cost Explorer 连接器。"""

    name = SOURCE
    vendor = VENDOR
    label = "AWS"
    supports_dimensions = True
    default_options = {"region": DEFAULT_REGION, "timeout": DEFAULT_TIMEOUT}
    default_dimensions = ["SERVICE"]
    credential_fields = ["access_key_id", "access_key_secret", "session_token"]
    default_access_key_env = "AWS_ACCESS_KEY_ID"
    default_access_key_secret_env = "AWS_SECRET_ACCESS_KEY"
    default_session_token_env = "AWS_SESSION_TOKEN"
    capabilities = {
        "granularities": ["DAY", "MONTH"],
        "emits_total": False,
        "record_kinds": ["cost"],
        "data_start_date": None,
    }
    vendor_aliases = {
        "aws": "aws",
        "AWS": "aws",
        "Amazon Web Services": "aws",
        "amazon": "aws",
    }
    dimension_catalog = [
        {"code": "SERVICE", "name": "服务"},
        {"code": "LINKED_ACCOUNT", "name": "关联账号"},
        {"code": "REGION", "name": "地域"},
        {"code": "USAGE_TYPE", "name": "用量类型"},
        {"code": "OPERATION", "name": "操作"},
        {"code": "INSTANCE_TYPE", "name": "实例类型"},
    ]
    default_category = "cloud_infra"

    def __init__(self, account: str, options: Optional[Dict[str, Any]] = None):
        super().__init__(account, options)
        self.region = str(self.opt("region") or DEFAULT_REGION)
        self.endpoint = self.opt("endpoint") or f"https://ce.{self.region}.amazonaws.com/"
        self.timeout = int(self.opt("timeout") or DEFAULT_TIMEOUT)
        self.metrics = self.opt("metrics") or ["UnblendedCost"]
        self._creds: Optional[Dict[str, str]] = None

    # ------------------------------------------------------------------ #
    @property
    def creds(self) -> Dict[str, str]:
        """惰性解析 AWS 凭证三元组（只在真正发请求时才要求配置）。"""
        if self._creds is None:
            self._creds = {
                "access_key_id": self.resolve_secret(
                    "access_key_id", "aws_access_key_id"
                )
                or "",
                "secret_access_key": self.resolve_secret(
                    "access_key_secret", "aws_secret_access_key"
                )
                or "",
                "session_token": self.resolve_secret(
                    "session_token", "aws_session_token", required=False
                ),
            }
        return self._creds

    # ------------------------------------------------------------------ #
    def build_body(
        self,
        start: str,
        end: str,
        granularity: str,
        group_by: List[str],
        next_page_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """构造 GetCostAndUsage 请求体。"""
        body: Dict[str, Any] = {
            "TimePeriod": build_time_period(start, end, granularity),
            "Granularity": "MONTHLY" if granularity.upper() == "MONTH" else "DAILY",
            "Metrics": list(self.metrics),
            "GroupBy": [{"Type": "DIMENSION", "Key": k} for k in group_by],
        }
        if next_page_token:
            body["NextPageToken"] = next_page_token
        return body

    # ------------------------------------------------------------------ #
    def fetch(
        self,
        start: str,
        end: str,
        granularity: str,
        group_by: List[str],
    ) -> List[Dict[str, Any]]:
        """调用 Cost Explorer 并翻页，返回所有 ``ResultsByTime`` 桶。"""
        creds = self.creds
        token: Optional[str] = None
        buckets: List[Dict[str, Any]] = []
        pages = 0
        while pages < MAX_PAGES:
            body = self.build_body(start, end, granularity, group_by, token)
            payload_text = json.dumps(body, ensure_ascii=False)
            headers = build_signed_headers(
                method="POST",
                url=self.endpoint,
                body=payload_text,
                access_key_id=creds["access_key_id"],
                secret_access_key=creds["secret_access_key"],
                region=self.region,
                session_token=creds.get("session_token"),
                service=SERVICE,
            )
            payload = post_json(self.endpoint, headers, payload_text, timeout=self.timeout)
            for bucket in payload.get("ResultsByTime") or []:
                if isinstance(bucket, dict):
                    buckets.append(bucket)
            token = payload.get("NextPageToken")
            pages += 1
            if not token:
                break
        return buckets

    # ------------------------------------------------------------------ #
    def collect(
        self,
        start: str,
        end: str,
        granularity: str = "DAY",
        dimensions: Optional[List[str]] = None,
    ) -> List[RawRecord]:
        """采集原始记录。``dimensions`` 传 Cost Explorer 的维度名（默认 SERVICE）。

        被跳过的异常时间桶 / 分组会记进 ``warnings``（可定位到时间桶与 Keys）。
        """
        granularity = (granularity or "DAY").upper()
        self.clear_warnings()
        group_by = normalize_group_by(dimensions)
        try:
            buckets = self.fetch(start, end, granularity, group_by)
        except ConnectorError as exc:
            raise ConnectorError(
                f"AWS Cost Explorer 拉取失败 [{start}~{end} {granularity}] -> {exc}"
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise ConnectorError(
                f"AWS Cost Explorer 拉取失败 [{start}~{end} {granularity}] -> {exc}"
            ) from exc
        return parse_cost_explorer_response(
            {"ResultsByTime": buckets},
            self.account,
            granularity=granularity,
            group_by=group_by,
            warnings=self._warnings,
        )


__all__ = [
    "AWSConnector",
    "SOURCE",
    "VENDOR",
    "parse_cost_explorer_response",
    "build_signed_headers",
    "derive_signing_key",
    "build_time_period",
    "normalize_group_by",
    "derive_fee_type",
]
