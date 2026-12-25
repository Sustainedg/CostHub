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
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

from ..core.errors import ConnectorError, CredentialError
from ..core.redact import redact_text
from ..core.timewindow import split_date_span
from ..core.models import (
    KEY_DETAIL_DIMENSION,
    RECORD_TYPE_DETAIL,
    RECORD_TYPE_TOTAL,
    UNSPECIFIED_LABELS,
    RawRecord,
    normalize_dimensions,
)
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
    KEY_DETAIL_DIMENSION,
    "WORKSPACE_ID",
    "FEE_TYPE",
    "CHARGE_TYPE",
    "BUSINESS_REGION",
    "SERVICE_SITE",
    "ARTICLE_CODE",
]

# 复合维度（Key 模型明细）下钻常量
KEY_DETAIL_OTHERS = "DIMENSION_GROUP_OTHERS_VALUE"
KEY_DETAIL_SEPARATOR = "|"
MAX_DRILL_CALLS_DEFAULT = 60
# 对账容差：百炼金额是十进制字符串，逐层相加有浮点尾差，低于这个值不算差额
KEY_DETAIL_TOLERANCE = 1e-9


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _snake(name: str) -> str:
    """camelCase / PascalCase -> snake_case。

    连续大写按「缩写 + 单词」拆开：``APIKeyID`` -> ``api_key_id``。
    """
    out = []
    for i, ch in enumerate(name):
        if ch.isupper() and i:
            prev_upper = name[i - 1].isupper()
            next_lower = i + 1 < len(name) and name[i + 1].islower()
            if not prev_upper or next_lower:
                out.append("_")
        out.append(ch.lower())
    return "".join(out)


def _get(obj: Any, name: str, default: Any = None) -> Any:
    """兼容 dict 与 SDK 对象两种形态，camelCase / snake_case 都尝试读取。

    SDK 生成的模型用 snake_case 属性（如 ``result_by_time``），接口文档 / JSON
    是 camelCase（``resultByTime``）。两种都试，避免因命名风格把响应读成空。
    """
    if obj is None:
        return default
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        return obj.get(_snake(name), default)
    if hasattr(obj, name):
        return getattr(obj, name)
    snake = _snake(name)
    if hasattr(obj, snake):
        return getattr(obj, snake)
    return default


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
        raise CredentialError(f"{kind} 凭证解析失败: {redact_text(e)}") from e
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


def _to_period_bound(s: str, granularity: str, is_end: bool) -> str:
    """把 YYYY-MM-DD 归一化成接口要求的 timePeriod 边界格式。

    实测：
      - DAY   粒度：``yyyy-MM-dd``，如 2026-12-01
      - MONTH 粒度：``yyyy-MM``，如 2026-12；传 ``2026-12-01`` 会报
        ``Telemetry.InvalidParams: timePeriod.start format illegal``

    月粒度下边界按整月对齐：start 取当月 1 号、end 取当月最后一天，
    避免半月区间把月份截断。
    """
    d = _parse_date(s)
    if (granularity or "DAY").upper() == "MONTH":
        if is_end:
            d = date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])
        else:
            d = d.replace(day=1)
        return d.strftime("%Y-%m")
    return d.strftime("%Y-%m-%d")


def _fmt(d: date) -> str:
    return d.strftime("%Y-%m-%d")


def split_span(start: str, end: str, granularity: str, max_days: int = 31,
               max_months: int = 12) -> List[Tuple[str, str]]:
    """按接口跨度限制切分区间（转发到共享 :func:`core.timewindow.split_date_span`）。"""
    return split_date_span(
        start,
        end,
        granularity,
        max_days=max_days,
        max_months=max_months,
    )


def _group_by_period(data: Dict[str, Any]) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """把 trend 响应展平成：分组 key -> (period 日期 -> detail)。"""
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for period in data.get("resultByTime") or []:
        pdate = period.get("date")
        if not pdate:
            continue
        for d in period.get("details") or []:
            key = str(d.get("key") or "")
            if not key:
                continue
            out.setdefault(key, {})[pdate] = {
                "name": d.get("name"),
                "amount": d.get("amount"),
                "pretaxAmount": d.get("pretaxAmount"),
                "taxAmount": d.get("taxAmount"),
                "percentage": d.get("percentage"),
                "currency": period.get("currency"),
            }
    return out


def _detail_name(periods: Dict[str, Dict[str, Any]]) -> Optional[str]:
    """取某分组在各周期里出现的展示名（优先非空 name）。"""
    for d in periods.values():
        if d.get("name"):
            return d.get("name")
    return None


def _period_amounts(data: Dict[str, Any]) -> Dict[str, Optional[float]]:
    """period 日期 -> 该周期合计金额（对账基准）。"""
    out: Dict[str, Optional[float]] = {}
    for period in data.get("resultByTime") or []:
        pdate = period.get("date")
        if pdate:
            out[pdate] = period.get("amount")
    return out


def _key_detail_raw(
    date: str,
    granularity: str,
    parts: Dict[str, str],
    detail: Dict[str, Any],
) -> RawRecord:
    """复合维度明细 -> RawRecord。

    身份字段只放稳定 ID（``key|maas|model`` 与各层 ID），展示名放在 ``raw``，
    避免展示名刷新导致去重键漂移。
    """
    api_key = parts.get("key") or ""
    maas = parts.get("maas_type") or ""
    model = parts.get("base_model") or ""
    maas_name = (
        parts.get("maas_type_name") or maas or UNSPECIFIED_LABELS["maas_type"]
    )
    model_name = (
        parts.get("base_model_name") or model or UNSPECIFIED_LABELS["base_model"]
    )
    key_name = parts.get("key_name") or api_key or UNSPECIFIED_LABELS["api_key"]
    group_key = KEY_DETAIL_SEPARATOR.join([api_key, maas, model])
    group_name = f"{key_name} · {maas_name} · {model_name}"
    return RawRecord(
        connector=SOURCE,
        vendor=VENDOR,
        account="",
        occurred_at=date,
        amount=detail.get("amount"),
        pretax_amount=detail.get("pretaxAmount"),
        tax_amount=detail.get("taxAmount"),
        currency=detail.get("currency"),
        item=group_name,
        granularity=granularity,
        record_type=RECORD_TYPE_DETAIL,
        dimensions={
            KEY_DETAIL_DIMENSION: group_key,
            "API_KEY_ID": api_key,
            "MAAS_TYPE": maas,
            "BASE_MODEL": model,
        },
        raw={
            "source": "key_detail",
            "group_key": group_key,
            "api_key": api_key,
            "api_key_name": key_name,
            "maas_type": maas,
            "maas_type_name": maas_name,
            "base_model": model,
            "base_model_name": model_name,
            "percentage": detail.get("percentage"),
        },
    )


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #
def build_client(
    region: str = "cn-beijing",
    endpoint: Optional[str] = None,
    cred: Optional[Dict[str, Any]] = None,
) -> Any:
    """创建 Model Studio 客户端。

    凭证必须由账号配置显式提供（AK/SK、profile 或 credentials.ini 解析后的结果），
    不再静默回落到 SDK 默认凭证链。
    """
    _load_sdk()
    if not cred or not cred.get("access_key_id"):
        raise ConnectorError(
            "未配置阿里云凭证：请在 accounts.json 里为该账号显式配置 "
            "ak_env/sk_env、access_key_id/access_key_secret、profile 或 credentials_file"
        )
    config = open_api_util_models.Config(region_id=region)
    config.endpoint = endpoint or ENDPOINT_TEMPLATE.format(region=region)
    config.access_key_id = cred["access_key_id"]
    config.access_key_secret = cred["access_key_secret"]
    if cred.get("security_token"):
        config.security_token = cred["security_token"]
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
    """时间范围内的账单趋势。start/end 传 'YYYY-MM-DD' 即可。

    ``granularity`` 支持 ``DAY`` / ``MONTH``；内部按粒度把边界归一化成接口
    要求的格式（DAY -> yyyy-MM-dd，MONTH -> yyyy-MM）。返回普通字典，
    每个周期含 ``date`` / ``amount`` / ``details``。异常原样抛出。
    """
    _load_sdk()
    period_start = _to_period_bound(start, granularity, is_end=False)
    period_end = _to_period_bound(end, granularity, is_end=True)
    req = ms_models.GetBillingTrendRequest(
        granularity=granularity,
        time_period=ms_models.GetBillingTrendRequestTimePeriod(
            start=period_start, end=period_end
        ),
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
        # 回显实际发给接口的边界（MONTH 为 yyyy-MM），便于排查格式问题
        "timePeriod": {"start": period_start, "end": period_end},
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
        "max_drill_calls": MAX_DRILL_CALLS_DEFAULT,
    }
    description = "阿里云百炼账单，可按 API Key / 模型等维度分组。"
    config_schema = [
        {"key": "region", "label": "地域", "type": "string", "default": "cn-beijing",
         "placeholder": "cn-beijing", "group": "general"},
        {"key": "endpoint", "label": "接口地址", "type": "url", "default": None,
         "description": "留空按地域自动生成", "group": "advanced"},
        {"key": "locale", "label": "语言", "type": "string", "default": "zh-CN",
         "group": "advanced"},
        {"key": "top_num", "label": "Top N", "type": "number", "default": 20,
         "group": "advanced"},
    ]
    default_dimensions = [KEY_DETAIL_DIMENSION]
    credential_fields = [
        "access_key_id",
        "access_key_secret",
        "security_token",
        "profile",
    ]
    #: 交易号全局唯一；按窗口返回全量快照（重算后旧行需被 superseded）。
    txn_scope = "global"
    full_snapshot = True
    #: 厂商维度 -> 规范属性（供 L2 生成 Expense.attributes，业务账本使用）。
    dimension_mapping = {
        "API_KEY_ID": "api_key",
        "BASE_MODEL": "model",
        "MAAS_TYPE": "service",
        "WORKSPACE_ID": "workspace",
        "BUSINESS_REGION": "region",
    }
    #: 设置页可用凭证模式：环境变量(ak_env/sk_env) / CLI profile / ini / 明文 AK。
    credential_modes = [
        {"mode": "env", "label": "环境变量（推荐）"},
        {"mode": "profile", "label": "aliyun CLI profile"},
        {"mode": "ini", "label": "credentials.ini 文件"},
        {"mode": "ak", "label": "直接填写 AccessKey（不推荐）"},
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
        {"code": KEY_DETAIL_DIMENSION, "name": "Key 模型明细"},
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
        self.max_drill_calls = int(
            self.opt("max_drill_calls") or MAX_DRILL_CALLS_DEFAULT
        )
        self.include_history = bool(self.opt("include_history"))
        self._client = None

    # ------------------------------------------------------------------ #
    @classmethod
    def resolve_credentials(
        cls, spec: Dict[str, Any], name: str = ""
    ) -> Dict[str, Any]:
        """阿里云专属凭证链（明文 -> 显式环境变量 -> aliyun CLI profile -> SDK ini）。

        环境变量只在账号显式写了 ``ak_env`` / ``sk_env`` 时读取，不再静默
        回落到 ``ALIBABA_CLOUD_ACCESS_KEY_ID`` 默认凭证链。
        """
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
        if ak_env or sk_env:
            a_env = ak_env or ALIYUN_AK_ENV
            s_env = sk_env or ALIYUN_SK_ENV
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
                raise CredentialError(
                    f"导入 aliyun CLI 凭证模块失败: {redact_text(e)}"
                ) from e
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
                raise CredentialError(
                    f"导入 SDK 凭证模块失败: {redact_text(e)}"
                ) from e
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
            f"  d) 配置 credentials_file（SDK 的 credentials.ini）。\n"
            f"注意：不会静默使用 {ALIYUN_AK_ENV} 等默认凭证链，"
            f"用环境变量就要显式写 ak_env/sk_env。"
        )

    # ------------------------------------------------------------------ #
    def requested_dimensions(
        self, dimensions: Optional[List[str]] = None
    ) -> List[str]:
        """解析本次维度，并把旧版三维度自动合并成复合维度 API_KEY_DETAIL。"""
        dims: List[str] = []
        if isinstance(dimensions, str):
            dims = [dimensions]
        else:
            dims = list(dimensions or [])
        if not dims:
            return normalize_dimensions(super().requested_dimensions(dimensions))
        return normalize_dimensions(dims)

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
        dims = self.requested_dimensions(dimensions) or [KEY_DETAIL_DIMENSION]
        filters = self.opt("filters")

        self._warnings = []
        records: List[RawRecord] = []
        for dim in dims:
            if dim == KEY_DETAIL_DIMENSION:
                records.extend(
                    self._collect_key_detail(start, end, granularity, filters)
                )
                continue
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
                        f"百炼账单拉取失败 [{cs}~{ce} {granularity} {dim}]: "
                        f"{redact_text(e)}"
                    ) from e
                records.extend(
                    self.to_raw_records(data, dim, granularity, warnings=self._warnings)
                )
        return records

    # ------------------------------------------------------------------ #
    def _collect_key_detail(
        self,
        start: str,
        end: str,
        granularity: str,
        filters: Optional[List[Tuple[str, List[str]]]] = None,
    ) -> List[RawRecord]:
        """复合维度：一条明细同时带「API Key + 业务类型 + 基础模型」。

        接口一次只能 groupBy 一个维度，但 filter 支持多维度组合，所以归属关系
        只能逐层下钻：API_KEY_ID -> filter 后 MAAS_TYPE -> filter 后 BASE_MODEL。
        下钻请求数用 ``max_drill_calls`` 兜底；超限按已知层级落库，金额不丢。
        """
        base_filters = list(filters or [])
        records: List[RawRecord] = []
        chunks = split_span(
            start,
            end,
            granularity,
            max_days=self.max_span_days,
            max_months=self.max_span_months,
        )
        for cs, ce in chunks:
            records.extend(
                self._key_detail_chunk(cs, ce, granularity, base_filters)
            )
        return records

    # ------------------------------------------------------------------ #
    def _key_detail_chunk(
        self,
        chunk_start: str,
        chunk_end: str,
        granularity: str,
        filters: List[Tuple[str, List[str]]],
    ) -> List[RawRecord]:
        """采集一个跨度分片内的复合维度明细。"""
        out: List[RawRecord] = []
        calls = [0]

        def fetch(
            group_by: str, extra: Optional[List[Tuple[str, List[str]]]] = None
        ) -> Dict[str, Any]:
            calls[0] += 1
            try:
                return self._fetch_trend(
                    chunk_start,
                    chunk_end,
                    granularity,
                    group_by,
                    filters=(filters + list(extra or [])),
                )
            except Exception as e:  # noqa: BLE001
                raise ConnectorError(
                    f"百炼账单下钻失败 [{chunk_start}~{chunk_end} {granularity} "
                    f"{group_by}]: {redact_text(e)}"
                ) from e

        # ---- 1. 顶层：按 API Key 分组，同时拿到周期合计 ---- #
        top = fetch("API_KEY_ID")
        for period in top.get("resultByTime") or []:
            pdate = period.get("date")
            if not pdate:
                continue
            out.append(
                RawRecord(
                    connector=SOURCE,
                    vendor=VENDOR,
                    account="",
                    occurred_at=pdate,
                    amount=period.get("amount"),
                    pretax_amount=period.get("pretaxAmount"),
                    tax_amount=period.get("taxAmount"),
                    currency=period.get("currency"),
                    item="合计",
                    granularity=granularity,
                    record_type=RECORD_TYPE_TOTAL,
                    dimensions={"PERIOD_TOTAL": "TOTAL"},
                    raw={"period": period.get("period"), "source": "key_detail_total"},
                )
            )
        key_periods = _group_by_period(top)
        expected = _period_amounts(top)

        # ---- 2. 逐 Key 下钻：Key -> 业务类型 -> 基础模型 ---- #
        for key, periods in key_periods.items():
            parts = {"key": key, "key_name": _detail_name(periods)}
            if key == KEY_DETAIL_OTHERS or calls[0] >= self.max_drill_calls:
                for pdate, detail in periods.items():
                    out.append(_key_detail_raw(pdate, granularity, parts, detail))
                continue

            sub = fetch("MAAS_TYPE", [("API_KEY_ID", [key])])
            maas_periods = _group_by_period(sub)
            if not maas_periods:
                for pdate, detail in periods.items():
                    out.append(_key_detail_raw(pdate, granularity, parts, detail))
                continue

            for maas, m_periods in maas_periods.items():
                maas_parts = dict(parts)
                maas_parts["maas_type"] = maas
                maas_parts["maas_type_name"] = _detail_name(m_periods)
                if maas == KEY_DETAIL_OTHERS or calls[0] >= self.max_drill_calls:
                    for pdate, detail in m_periods.items():
                        out.append(
                            _key_detail_raw(pdate, granularity, maas_parts, detail)
                        )
                    continue

                leaf = fetch(
                    "BASE_MODEL",
                    [("API_KEY_ID", [key]), ("MAAS_TYPE", [maas])],
                )
                model_periods = _group_by_period(leaf)
                if not model_periods:
                    for pdate, detail in m_periods.items():
                        out.append(
                            _key_detail_raw(pdate, granularity, maas_parts, detail)
                        )
                    continue

                for model, model_detail in model_periods.items():
                    model_parts = dict(maas_parts)
                    model_parts["base_model"] = model
                    model_parts["base_model_name"] = _detail_name(model_detail)
                    for pdate, detail in model_detail.items():
                        out.append(
                            _key_detail_raw(pdate, granularity, model_parts, detail)
                        )

        # ---- 3. 对账：明细之和与顶层合计的差额，记一条「未拆分」兜底 ---- #
        out.extend(self._reconcile_key_detail(out, expected, granularity))
        return out

    # ------------------------------------------------------------------ #
    @staticmethod
    def _reconcile_key_detail(
        records: List[RawRecord],
        expected: Dict[str, Optional[float]],
        granularity: str,
    ) -> List[RawRecord]:
        """把下钻明细与顶层合计的差额补成「未拆分」记录，防止悄悄少钱。"""
        actual: Dict[str, float] = {}
        for record in records:
            if record.record_type != RECORD_TYPE_DETAIL:
                continue
            if KEY_DETAIL_DIMENSION not in (record.dimensions or {}):
                continue
            date_key = record.occurred_at
            actual[date_key] = actual.get(date_key, 0.0) + float(record.amount or 0.0)
        extra: List[RawRecord] = []
        for pdate, total in expected.items():
            if total is None:
                continue
            diff = round(float(total) - actual.get(pdate, 0.0), 9)
            if diff <= KEY_DETAIL_TOLERANCE:
                continue
            extra.append(
                _key_detail_raw(
                    pdate,
                    granularity,
                    {"key": "", "key_name": UNSPECIFIED_LABELS["amount"]},
                    {
                        "amount": diff,
                        "currency": None,
                        "percentage": None,
                    },
                )
            )
        return extra

    # ------------------------------------------------------------------ #
    def _fetch_trend(
        self,
        start: str,
        end: str,
        granularity: str,
        group_by: str,
        filters: Optional[List[Tuple[str, List[str]]]] = None,
    ) -> Dict[str, Any]:
        """薄封装：调用账单趋势接口（测试时可替换本方法）。"""
        return fetch_trend(
            self.client,
            start=start,
            end=end,
            granularity=granularity,
            group_by=group_by,
            top_num=self.top_num,
            locale=self.locale,
            region_id=self.region,
            dimensions=filters,
            include_history=self.include_history,
        )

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
            raise ConnectorError(
                f"百炼账单总览拉取失败 [{month}]: {redact_text(e)}"
            ) from e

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
