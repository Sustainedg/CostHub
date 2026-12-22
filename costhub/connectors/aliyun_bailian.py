# -*- coding: utf-8 -*-
"""第一层连接器：阿里云百炼（Model Studio）。

数据来源：Model Studio OpenAPI 2026-02-10
    - GET /modelstudio/billing/overview  -> GetBillingOverview（某月总览）
    - GET /modelstudio/billing/trend     -> GetBillingTrend（日/月趋势）

本模块只负责把厂商响应翻译成 ``RawRecord``：
金额、币种、时间、供应商名都保持厂商原样，交由第二层统一口径。
"""

from __future__ import annotations

import calendar
import os
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from ..core.errors import ConnectorError, CredentialError
from ..core.models import RECORD_TYPE_DETAIL, RECORD_TYPE_TOTAL, RawRecord
from .base import BaseConnector, register

# 可选依赖只在真正调用 SDK 时加载（见 _load_sdk），模块导入阶段不碰第三方包。
open_api_util_models: Any = None
ms_models: Any = None
MSClient: Any = None
_SDK_LOADED = False


def _load_sdk():
    """按需加载阿里云 SDK；缺少依赖时抛 :class:`ConnectorError`。"""
    global open_api_util_models, ms_models, MSClient, _SDK_LOADED
    if _SDK_LOADED:
        return open_api_util_models, ms_models, MSClient
    try:
        from alibabacloud_tea_openapi import models as _open_api_models
        from alibabacloud_modelstudio20260210 import models as _ms_models
        from alibabacloud_modelstudio20260210.client import Client as _MSClient
    except ImportError as e:  # pragma: no cover
        raise ConnectorError(
            "缺少依赖，请执行: pip install -r requirements-aliyun.txt "
            "(alibabacloud_modelstudio20260210 / alibabacloud_credentials)"
        ) from e
    open_api_util_models = _open_api_models
    ms_models = _ms_models
    MSClient = _MSClient
    _SDK_LOADED = True
    return open_api_util_models, ms_models, MSClient


SOURCE = "aliyun_bailian"
VENDOR = "aliyun_bailian"
ENDPOINT_TEMPLATE = "modelstudio.{region}.aliyuncs.com"
ALIYUN_AK_ENV = "ALIBABA_CLOUD_ACCESS_KEY_ID"
ALIYUN_SK_ENV = "ALIBABA_CLOUD_ACCESS_KEY_SECRET"
ALIYUN_TOKEN_ENV = "ALIBABA_CLOUD_SECURITY_TOKEN"

DEFAULT_DIMENSIONS = [
    "MAAS_TYPE",
    "BASE_MODEL",
    "API_KEY_ID",
    "WORKSPACE_ID",
    "FEE_TYPE",
    "CHARGE_TYPE",
    "BUSINESS_REGION",
    "SERVICE_SITE",
    "ARTICLE_CODE",
]


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _get(obj: Any, name: str, default: Any = None) -> Any:
    """兼容 SDK 对象（属性）与 dict 两种形态。"""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _f(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _env(name: Optional[str]) -> Optional[str]:
    """读取环境变量；名称为空时返回 None。"""
    return os.environ.get(name) if name else None


def _from_provider(provider: Any, kind: str) -> Dict[str, Any]:
    """从 alibabacloud_credentials 的 provider 取凭证。"""
    try:
        cred = provider.get_credentials()
    except Exception as e:  # CredentialException 等
        raise CredentialError(f"{kind} 凭证解析失败: {e}") from e
    ak = cred.get_access_key_id()
    sk = cred.get_access_key_secret()
    if not ak or not sk:
        raise CredentialError(f"{kind} 凭证解析失败：未取到 AccessKey")
    return {
        "access_key_id": ak,
        "access_key_secret": sk,
        "security_token": cred.get_security_token(),
        "source": kind,
    }


def _period_to_date(period: Optional[str], granularity: str) -> Optional[str]:
    """接口的 period：DAY->yyyyMMdd，MONTH->yyyyMM。

    统一成 YYYY-MM-DD；MONTH 归到当月 1 号，保证日/月两种粒度能直接对比。
    """
    if not period:
        return None
    p = str(period)
    if granularity.upper() == "MONTH":
        if len(p) >= 6:
            return f"{p[:4]}-{p[4:6]}-01"
        return None
    if len(p) == 8:
        return f"{p[:4]}-{p[4:6]}-{p[6:8]}"
    return None


def _parse_date(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


def _fmt(d: date) -> str:
    return d.strftime("%Y-%m-%d")


def split_span(start: str, end: str, granularity: str, max_days: int = 31,
               max_months: int = 12) -> List[Tuple[str, str]]:
    """按接口跨度限制切分区间。

    日粒度单次 <= max_days 天；月粒度单次 <= max_months 个月。
    """
    s, e = _parse_date(start), _parse_date(end)
    if e < s:
        raise ValueError(f"end({end}) 早于 start({start})")
    chunks: List[Tuple[str, str]] = []
    if granularity.upper() == "MONTH":
        cur = s.replace(day=1)
        while cur <= e:
            # 每一段最多覆盖 max_months 个月（用「月序号」算，跨年安全）
            idx = cur.year * 12 + (cur.month - 1) + (max_months - 1)
            y, m = idx // 12, idx % 12 + 1
            chunk_end = date(y, m, calendar.monthrange(y, m)[1])
            if chunk_end > e:
                chunk_end = e
            chunks.append((_fmt(cur), _fmt(chunk_end)))
            nxt = y * 12 + (m - 1) + 1
            cur = date(nxt // 12, nxt % 12 + 1, 1)
        return chunks

    cur = s
    while cur <= e:
        chunk_end = min(cur + timedelta(days=max_days - 1), e)
        chunks.append((_fmt(cur), _fmt(chunk_end)))
        cur = chunk_end + timedelta(days=1)
    return chunks


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #
def build_client(
    region: str = "cn-beijing",
    endpoint: Optional[str] = None,
    cred: Optional[Dict[str, Any]] = None,
) -> Any:
    """创建 Model Studio 客户端。

    cred 为空时走官方默认凭证链：
      环境变量 -> aliyun CLI profile(~/.aliyun/config.json) -> SDK credentials.ini
      -> ECS RAM Role -> ALIBABA_CLOUD_CREDENTIALS_URI
    （注意：这条链里没有「扫码登录」，它是纯无头凭证链。）
    """
    _load_sdk()
    config = open_api_util_models.Config(region_id=region)
    config.endpoint = endpoint or ENDPOINT_TEMPLATE.format(region=region)
    if cred and cred.get("access_key_id"):
        config.access_key_id = cred["access_key_id"]
        config.access_key_secret = cred["access_key_secret"]
        if cred.get("security_token"):
            config.security_token = cred["security_token"]
    else:
        try:
            from alibabacloud_credentials.client import Client as CredentialClient
        except ImportError as e:  # pragma: no cover
            raise ConnectorError(
                "缺少依赖 alibabacloud_credentials，请执行: "
                "pip install -r requirements-aliyun.txt"
            ) from e
        config.credential = CredentialClient()
    return MSClient(config)


def _filter(dimensions: Optional[List[Tuple[str, List[str]]]]):
    """构造 SDK 的过滤条件；缺少 SDK 时抛 :class:`ConnectorError`。"""
    _load_sdk()
    if not dimensions:
        return None
    dims = [
        ms_models.GetBillingTrendRequestFilterDimensions(
            code=code, values=values, select_type="IN"
        )
        for code, values in dimensions
    ]
    return ms_models.GetBillingTrendRequestFilter(dimensions=dims)


# --------------------------------------------------------------------------- #
# 原始接口封装（供 CLI 直出 JSON 用）
# --------------------------------------------------------------------------- #
def fetch_overview(
    client: Any,
    month: str,
    group_by: str = "MAAS_TYPE",
    top_num: int = 20,
    locale: str = "zh-CN",
    region_id: Optional[str] = None,
    dimensions: Optional[List[Tuple[str, List[str]]]] = None,
) -> Dict[str, Any]:
    """某月账单总览。month 形如 '2026-12'。

    返回普通字典（``groups`` 里的 ``percentage`` 仅作展示，保留在原始响应里）。
    SDK 调用失败时异常原样抛出，由调用方包装成 ``ConnectorError``。
    """
    _load_sdk()
    req = ms_models.GetBillingOverviewRequest(
        bill_month=month,
        group_by=[ms_models.GetBillingOverviewRequestGroupBy(code=group_by)],
        filter=_filter(dimensions),
        top_num=top_num,
        zero_filter=False,
        locale=locale,
        region_id=region_id,
    )
    resp = client.get_billing_overview(req)
    body = _get(resp, "body", resp)
    data = _get(body, "data") or {}
    groups = []
    for g in _get(data, "groups") or []:
        groups.append(
            {
                "key": _get(g, "key"),
                "name": _get(g, "name"),
                "amount": _f(_get(g, "amount")),
                "pretaxAmount": _f(_get(g, "pretaxAmount")),
                "taxAmount": _f(_get(g, "taxAmount")),
                "percentage": _get(g, "percentage"),
                "articleCodes": _get(g, "articleCodes") or [],
            }
        )
    return {
        "billMonth": month,
        "groupBy": group_by,
        "currency": _get(data, "currency"),
        "totalAmount": _f(_get(data, "totalAmount")),
        "pretaxAmount": _f(_get(data, "pretaxAmount")),
        "taxAmount": _f(_get(data, "taxAmount")),
        "groups": groups,
    }


def fetch_trend(
    client: Any,
    start: str,
    end: str,
    granularity: str = "DAY",
    group_by: str = "MAAS_TYPE",
    top_num: int = 20,
    locale: str = "zh-CN",
    region_id: Optional[str] = None,
    dimensions: Optional[List[Tuple[str, List[str]]]] = None,
    include_history: bool = False,
) -> Dict[str, Any]:
    """时间范围内的账单趋势。start/end 形如 '2026-12-01'。

    ``granularity`` 支持 ``DAY`` / ``MONTH``；返回普通字典，
    每个周期含 ``date`` / ``amount`` / ``details``。异常原样抛出。
    """
    _load_sdk()
    req = ms_models.GetBillingTrendRequest(
        granularity=granularity,
        time_period=ms_models.GetBillingTrendRequestTimePeriod(start=start, end=end),
        group_by=[ms_models.GetBillingTrendRequestGroupBy(code=group_by)],
        filter=_filter(dimensions),
        top_num=top_num,
        zero_filter=False,
        locale=locale,
        region_id=region_id,
        include_history_period=True if include_history else None,
    )
    resp = client.get_billing_trend(req)
    body = _get(resp, "body", resp)
    data = _get(body, "data") or {}
    totals = _get(data, "costTotals") or {}
    rows: List[Dict[str, Any]] = []
    for item in _get(data, "resultByTime") or []:
        period = _get(item, "period")
        t = _get(item, "total") or {}
        details = []
        for d in _get(item, "periodDetails") or []:
            details.append(
                {
                    "key": _get(d, "key"),
                    "name": _get(d, "name"),
                    "amount": _f(_get(d, "amount")),
                    "pretaxAmount": _f(_get(d, "pretaxAmount")),
                    "taxAmount": _f(_get(d, "taxAmount")),
                    "percentage": _get(d, "percentage"),
                }
            )
        rows.append(
            {
                "period": period,
                "date": _period_to_date(period, granularity),
                "amount": _f(_get(t, "amount")),
                "pretaxAmount": _f(_get(t, "pretaxAmount")),
                "taxAmount": _f(_get(t, "taxAmount")),
                "currency": _get(t, "currency"),
                "details": details,
            }
        )
    return {
        "granularity": granularity,
        "timePeriod": {"start": start, "end": end},
        "groupBy": group_by,
        "costTotals": {
            "amount": _f(_get(totals, "amount")),
            "pretaxAmount": _f(_get(totals, "pretaxAmount")),
            "taxAmount": _f(_get(totals, "taxAmount")),
            "currency": _get(totals, "currency"),
        },
        "resultByTime": rows,
    }


# --------------------------------------------------------------------------- #
# 连接器实现
# --------------------------------------------------------------------------- #
@register(SOURCE)
class AliyunBailianConnector(BaseConnector):
    """把百炼账单拉取并翻译成 RawRecord。"""

    name = SOURCE
    vendor = VENDOR
    label = "阿里云百炼"
    supports_dimensions = True
    default_options = {
        "region": "cn-beijing",
        "endpoint": None,
        "locale": "zh-CN",
        "top_num": 20,
        "max_span_days": 31,
        "max_span_months": 12,
    }
    default_dimensions = ["MAAS_TYPE", "BASE_MODEL", "API_KEY_ID"]
    credential_fields = [
        "access_key_id",
        "access_key_secret",
        "security_token",
        "profile",
    ]
    capabilities = {
        "granularities": ["DAY", "MONTH"],
        "emits_total": True,
        "record_kinds": ["cost"],
        "data_start_date": "2026-04-01",
        "dimension_grouping": "single",
    }
    vendor_aliases = {
        "aliyun_bailian": "aliyun_bailian",
        "modelstudio": "aliyun_bailian",
        "aliyun": "aliyun_bailian",
        "dashscope": "aliyun_bailian",
        "阿里云百炼": "aliyun_bailian",
        "百炼": "aliyun_bailian",
    }
    dimension_catalog = [
        {"code": "MAAS_TYPE", "name": "业务类型"},
        {"code": "BASE_MODEL", "name": "基础模型"},
        {"code": "API_KEY_ID", "name": "API Key"},
        {"code": "WORKSPACE_ID", "name": "业务空间"},
        {"code": "FEE_TYPE", "name": "费用类型"},
        {"code": "CHARGE_TYPE", "name": "付费方式"},
        {"code": "BUSINESS_REGION", "name": "地域"},
        {"code": "SERVICE_SITE", "name": "服务站点"},
        {"code": "ARTICLE_CODE", "name": "商品 Code"},
        {"code": "LINE_ITEM", "name": "账单条目"},
        {"code": "PROJECT", "name": "项目"},
    ]
    default_category = "ai_inference"

    def __init__(self, account: str, options: Optional[Dict[str, Any]] = None):
        super().__init__(account, options)
        self.region = self.opt("region") or "cn-beijing"
        self.endpoint = self.opt("endpoint") or ENDPOINT_TEMPLATE.format(region=self.region)
        self.locale = self.opt("locale") or "zh-CN"
        self.top_num = int(self.opt("top_num") or 20)
        self.max_span_days = int(self.opt("max_span_days") or 31)
        self.max_span_months = int(self.opt("max_span_months") or 12)
        self.include_history = bool(self.opt("include_history"))
        self._client = None

    # ------------------------------------------------------------------ #
    @classmethod
    def resolve_credentials(
        cls, spec: Dict[str, Any], name: str = ""
    ) -> Dict[str, Any]:
        """阿里云专属凭证链（明文 -> 环境变量 -> aliyun CLI profile -> SDK ini）。"""
        spec = spec or {}
        label = f"账号 '{name}'" if name else "账号"

        ak = spec.get("access_key_id")
        sk = spec.get("access_key_secret")
        if ak and sk:
            return {
                "access_key_id": ak,
                "access_key_secret": sk,
                "security_token": spec.get("security_token"),
                "source": f"{label} 的 access_key_id/access_key_secret（明文，不推荐）",
            }

        ak_env = spec.get("ak_env")
        sk_env = spec.get("sk_env")
        candidates = []
        if ak_env:
            candidates.append((ak_env, sk_env or ALIYUN_SK_ENV))
        candidates.append((ALIYUN_AK_ENV, ALIYUN_SK_ENV))
        for a_env, s_env in candidates:
            env_ak = _env(a_env)
            env_sk = _env(s_env)
            if env_ak and env_sk:
                return {
                    "access_key_id": env_ak,
                    "access_key_secret": env_sk,
                    "security_token": _env(spec.get("token_env") or ALIYUN_TOKEN_ENV),
                    "source": f"环境变量 {a_env} / {s_env}",
                }

        profile = spec.get("profile")
        if profile:
            try:
                from alibabacloud_credentials.provider.cli_profile import (
                    CLIProfileCredentialsProvider,
                )
            except Exception as e:
                raise CredentialError(f"导入 aliyun CLI 凭证模块失败: {e}") from e
            provider = CLIProfileCredentialsProvider(
                profile_name=profile,
                profile_file=spec.get("aliyun_config_file"),
            )
            return _from_provider(provider, f"aliyun CLI profile '{profile}'")

        ini_file = spec.get("credentials_file")
        if ini_file:
            try:
                from alibabacloud_credentials.provider.profile import (
                    ProfileCredentialsProvider,
                )
            except Exception as e:
                raise CredentialError(f"导入 SDK 凭证模块失败: {e}") from e
            provider = ProfileCredentialsProvider(
                profile_file=ini_file,
                profile_name=spec.get("profile_name") or profile,
            )
            return _from_provider(
                provider,
                f"credentials.ini '{spec.get('profile_name') or profile}'",
            )

        raise CredentialError(
            f"{label} 没有可用的阿里云凭证。请任选其一：\n"
            f"  a) 配置 ak_env/sk_env 指向的环境变量并 export；\n"
            f"  b) 配置 access_key_id/access_key_secret（不推荐，会进版本库）；\n"
            f"  c) 配置 profile（aliyun CLI 的 ~/.aliyun/config.json 里的 profile 名）；\n"
            f"  d) 配置 credentials_file（SDK 的 credentials.ini）。"
        )

    # ------------------------------------------------------------------ #
    @property
    def client(self) -> Any:
        """惰性创建并缓存 SDK 客户端（只在真正发起请求时才要求依赖/凭证）。"""
        if self._client is None:
            cred = self.opt("credentials") or self.opt("credential")
            self._client = build_client(
                region=self.region, endpoint=self.endpoint, cred=cred
            )
        return self._client

    # ------------------------------------------------------------------ #
    def collect(
        self,
        start: str,
        end: str,
        granularity: str = "DAY",
        dimensions: Optional[List[str]] = None,
    ) -> List[RawRecord]:
        """采集一个或多个维度；跨度过大时自动按接口限制切分。

        接口调用失败抛 ``ConnectorError``；返回中缺少日期的周期会被跳过并记进
        ``warnings``（可定位到原始 period）。
        """
        granularity = (granularity or "DAY").upper()
        dims = self.requested_dimensions(dimensions) or ["MAAS_TYPE"]
        filters = self.opt("filters")

        self._warnings = []
        records: List[RawRecord] = []
        for dim in dims:
            chunks = split_span(
                start, end, granularity,
                max_days=self.max_span_days,
                max_months=self.max_span_months,
            )
            for cs, ce in chunks:
                try:
                    data = fetch_trend(
                        self.client,
                        start=cs,
                        end=ce,
                        granularity=granularity,
                        group_by=dim,
                        top_num=self.top_num,
                        locale=self.locale,
                        region_id=self.region,
                        dimensions=filters,
                        include_history=self.include_history,
                    )
                except Exception as e:  # noqa: BLE001
                    raise ConnectorError(
                        f"百炼账单拉取失败 [{cs}~{ce} {granularity} {dim}]: {e}"
                    ) from e
                records.extend(
                    self.to_raw_records(data, dim, granularity, warnings=self._warnings)
                )
        return records

    # ------------------------------------------------------------------ #
    def collect_month_overview(self, month: str, dimension: str = "MAAS_TYPE") -> List[RawRecord]:
        """用 overview 接口拿某月账单总览（对账用）。"""
        try:
            data = fetch_overview(
                self.client,
                month=month,
                group_by=dimension,
                top_num=self.top_num,
                locale=self.locale,
                region_id=self.region,
                dimensions=self.opt("filters"),
            )
        except Exception as e:  # noqa: BLE001
            raise ConnectorError(f"百炼账单总览拉取失败 [{month}]: {e}") from e

        out: List[RawRecord] = []
        month_date = f"{month}-01"
        for g in data["groups"]:
            out.append(
                RawRecord(
                    connector=SOURCE,
                    vendor=VENDOR,
                    account=self.account,
                    occurred_at=month_date,
                    amount=g.get("amount"),
                    pretax_amount=g.get("pretaxAmount"),
                    tax_amount=g.get("taxAmount"),
                    currency=data.get("currency"),
                    fee_type=None,
                    item=str(g.get("name") or g.get("key") or ""),
                    granularity="MONTH",
                    record_type=RECORD_TYPE_DETAIL,
                    dimensions={
                        dimension: str(g.get("key") or ""),
                    },
                    raw={"source": "overview", "bill_month": month, **g},
                )
            )
        return out

    # ------------------------------------------------------------------ #
    @staticmethod
    def to_raw_records(
        data: Dict[str, Any],
        dimension: str,
        granularity: str,
        warnings: Optional[List[str]] = None,
    ) -> List[RawRecord]:
        """厂商响应 -> RawRecord。

        每个周期产出两类行：
          * ``record_type='total'``  —— 周期合计，是「总额」的唯一来源；
          * ``record_type='detail'`` —— 周期内按业务维度拆出的明细。

        用显式的 record_type 区分「合计行」和「明细行」，
        下游不需要再靠 dimension=='TOTAL' 这种约定去猜。

        ``percentage`` 只是展示型占比（会随账单刷新变化），**不放进**
        ``dimensions``（否则会污染身份哈希）；它仍保留在 ``raw`` 里。
        缺日期的周期跳过并写进 ``warnings``。
        """
        records: List[RawRecord] = []
        for index, period in enumerate(data.get("resultByTime") or [], start=1):
            pdate = period.get("date")
            if not pdate:
                if warnings is not None:
                    warnings.append(
                        f"百炼趋势第 {index} 个周期缺少日期"
                        f"（period={period.get('period')!r}, granularity={granularity}），已跳过"
                    )
                continue
            details = period.get("details") or []
            total_amount = period.get("amount")
            if total_amount is None:
                total_amount = sum(d.get("amount") or 0 for d in details) or None

            records.append(
                RawRecord(
                    connector=SOURCE,
                    vendor=VENDOR,
                    account="",
                    occurred_at=pdate,
                    amount=total_amount,
                    pretax_amount=period.get("pretaxAmount"),
                    tax_amount=period.get("taxAmount"),
                    currency=period.get("currency"),
                    item="合计",
                    granularity=granularity,
                    record_type=RECORD_TYPE_TOTAL,
                    dimensions={"PERIOD_TOTAL": "TOTAL"},
                    raw={"period": period.get("period"), "source": "trend"},
                )
            )
            for d in details:
                key = str(d.get("key") or "")
                records.append(
                    RawRecord(
                        connector=SOURCE,
                        vendor=VENDOR,
                        account="",
                        occurred_at=pdate,
                        amount=d.get("amount"),
                        pretax_amount=d.get("pretaxAmount"),
                        tax_amount=d.get("taxAmount"),
                        currency=period.get("currency"),
                        item=str(d.get("name") or key),
                        granularity=granularity,
                        record_type=RECORD_TYPE_DETAIL,
                        dimensions={
                            dimension: key,
                        },
                        raw={"period": period.get("period"), "source": "trend", **d},
                    )
                )
        return records


__all__ = [
    "AliyunBailianConnector",
    "SOURCE",
    "VENDOR",
    "resolve_aliyun_credentials",
    "split_span",
    "build_client",
    "fetch_overview",
    "fetch_trend",
]


def resolve_aliyun_credentials(
    spec: Dict[str, Any], name: str = ""
) -> Dict[str, Any]:
    """模块级别名：委托给 ``AliyunBailianConnector.resolve_credentials``。"""
    return AliyunBailianConnector.resolve_credentials(spec, name)
