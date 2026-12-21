# -*- coding: utf-8 -*-
"""百炼（Model Studio）采集器。

数据来源：Model Studio OpenAPI 2026-02-10
    - GET /modelstudio/billing/overview  -> GetBillingOverview（某月总览）
    - GET /modelstudio/billing/trend     -> GetBillingTrend（日/月趋势）

这里是唯一一处调用百炼 OpenAPI 的地方，老脚本 bailian_billing.py 也改为
委托到这里，保证「命令行走一遍」和「看板入库」拿到的是同一份逻辑。
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from ..models import KEY_DETAIL_DIMENSION, UNSPECIFIED_LABELS, CostRecord
from .base import BaseCollector, CollectorError, register

try:
    from alibabacloud_tea_openapi import models as open_api_util_models
    from alibabacloud_modelstudio20260210 import models as ms_models
    from alibabacloud_modelstudio20260210.client import Client as MSClient
except ImportError:  # pragma: no cover
    open_api_util_models = None
    ms_models = None
    MSClient = None


SOURCE = "modelstudio"
ENDPOINT_TEMPLATE = "modelstudio.{region}.aliyuncs.com"

# ----------------------------------------------------------------- #
# 复合维度（Key 模型明细）
# ----------------------------------------------------------------- #
# 账单接口一次只能 groupBy 一个维度，但 filter 支持多维度组合。
# 所以「某把 Key 花了某笔模型调用费、其中多少是某个基础模型」这类归属关系，
# 只能靠 groupBy=API_KEY_ID -> filter API_KEY_ID -> filter API_KEY_ID+MAAS_TYPE
# 逐层下钻得到（详见 ModelStudioCollector._collect_key_detail）。
KEY_DETAIL_OTHERS = "DIMENSION_GROUP_OTHERS_VALUE"
KEY_DETAIL_SEPARATOR = "|"
MAX_DRILL_CALLS_DEFAULT = 60
# 对账容差：百炼金额是十进制字符串，逐层相加有浮点尾差，低于这个值不算差额
KEY_DETAIL_TOLERANCE = 1e-9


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


def _key_detail_record(
    date: str,
    granularity: str,
    parts: Dict[str, str],
    detail: Dict[str, Any],
) -> CostRecord:
    """复合维度明细 -> CostRecord。

    group_key 用「Key|业务类型|基础模型」拼成（唯一键的一部分），
    未细分到的层级留空；金额仍挂在已确认的层级上，不丢账。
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
    attrs: Dict[str, Any] = {
        "api_key": api_key,
        "api_key_name": key_name,
        "maas_type": maas,
        "maas_type_name": maas_name,
        "base_model": model,
        "base_model_name": model_name,
    }
    if detail.get("percentage") is not None:
        attrs["percentage"] = detail.get("percentage")
    return CostRecord(
        source=SOURCE,
        account="",
        date=date,
        granularity=granularity,
        dimension=KEY_DETAIL_DIMENSION,
        group_key=group_key,
        group_name=f"{key_name} · {maas_name} · {model_name}",
        amount=detail.get("amount"),
        pretax_amount=detail.get("pretaxAmount"),
        tax_amount=detail.get("taxAmount"),
        currency=detail.get("currency"),
        attrs=attrs,
    )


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
            # 缩写串结束（后面跟小写）或普通驼峰边界才插下划线
            if not prev_upper or next_lower:
                out.append("_")
        out.append(ch.lower())
    return "".join(out)


def _get(obj: Any, name: str, default: Any = None) -> Any:
    """兼容 dict 与 SDK 对象两种形态。

    SDK 生成的模型用的是 **snake_case** 属性名（如 ``result_by_time``、
    ``cost_totals``），而接口文档/JSON 里是 camelCase（``resultByTime``）。
    这里两种都试，避免因命名风格不同把整份响应读成空。
    """
    if obj is None:
        return default
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        snake = _snake(name)
        return obj.get(snake, default)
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

    实测（2026-12 用真实账号验证）：
      - DAY   粒度：``yyyy-MM-dd``，如 2026-12-01
      - MONTH 粒度：``yyyy-MM``，如 2026-12；传 ``2026-12-01`` 会报
        ``Telemetry.InvalidParams: timePeriod.start format illegal``

    月粒度下边界按整月对齐：start 取当月 1 号、end 取当月最后一天，
    避免用户传了半月区间导致月份被截断。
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
):
    """创建 Model Studio 客户端。

    cred 为空时走官方默认凭证链：
      环境变量 -> aliyun CLI profile(~/.aliyun/config.json) -> SDK credentials.ini
      -> ECS RAM Role -> ALIBABA_CLOUD_CREDENTIALS_URI
    （注意：这条链里没有「扫码登录」，它是纯无头凭证链。）
    """
    if MSClient is None:  # pragma: no cover
        raise CollectorError(
            "缺少依赖，请执行: pip install -r requirements.txt "
            "(alibabacloud_modelstudio20260210 / alibabacloud_credentials)"
        )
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
        except ImportError:  # pragma: no cover
            raise CollectorError(
                "缺少依赖 alibabacloud_credentials，请执行 pip install -r requirements.txt"
            )
        config.credential = CredentialClient()
    return MSClient(config)


def _filter(dimensions: Optional[List[Tuple[str, List[str]]]]):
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
    client,
    month: str,
    group_by: str = "MAAS_TYPE",
    top_num: int = 20,
    locale: str = "zh-CN",
    region_id: Optional[str] = None,
    dimensions: Optional[List[Tuple[str, List[str]]]] = None,
) -> Dict[str, Any]:
    """某月账单总览。month 形如 '2026-12'。"""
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
    client,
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

    内部会按粒度归一化成接口要求的格式：DAY -> yyyy-MM-dd，MONTH -> yyyy-MM。
    """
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
# 采集器实现
# --------------------------------------------------------------------------- #
@register(SOURCE)
class ModelStudioCollector(BaseCollector):
    """把百炼账单拉取并归一化成 CostRecord。"""

    name = SOURCE

    def __init__(self, account: str, options: Optional[Dict[str, Any]] = None):
        super().__init__(account, options)
        self.region = self.options.get("region") or "cn-beijing"
        self.endpoint = self.options.get("endpoint") or ENDPOINT_TEMPLATE.format(region=self.region)
        self.locale = self.options.get("locale") or "zh-CN"
        self.top_num = int(self.options.get("top_num") or 20)
        self.max_span_days = int(self.options.get("max_span_days") or 31)
        self.max_span_months = int(self.options.get("max_span_months") or 12)
        self.include_history = bool(self.options.get("include_history"))
        # 复合维度下钻的请求预算：1 + Key 数 + (Key x 业务类型) 对数
        self.max_drill_calls = int(
            self.options.get("max_drill_calls") or MAX_DRILL_CALLS_DEFAULT
        )
        self._client = None

    # ------------------------------------------------------------------ #
    @property
    def client(self):
        if self._client is None:
            cred = self.options.get("credential")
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
        dimension: Optional[str] = None,
    ) -> List[CostRecord]:
        """采集一个维度的数据；跨度过大时自动按接口限制切分。"""
        dimension = dimension or self.options.get("dimension") or "MAAS_TYPE"
        granularity = (granularity or "DAY").upper()
        filters = self.options.get("filters")

        if dimension == KEY_DETAIL_DIMENSION:
            return self._collect_key_detail(start, end, granularity, filters)

        records: List[CostRecord] = []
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
                    group_by=dimension,
                    top_num=self.top_num,
                    locale=self.locale,
                    region_id=self.region,
                    dimensions=filters,
                    include_history=self.include_history,
                )
            except Exception as e:  # noqa: BLE001
                raise CollectorError(
                    f"百炼账单拉取失败 [{cs}~{ce} {granularity} {dimension}]: {e}"
                ) from e
            records.extend(self._normalize(data, dimension, granularity))
        return records

    # ------------------------------------------------------------------ #
    def _collect_key_detail(
        self,
        start: str,
        end: str,
        granularity: str,
        filters: Optional[List[Tuple[str, List[str]]]] = None,
    ) -> List[CostRecord]:
        """复合维度：一条明细同时带「API Key + 业务类型 + 基础模型」。

        百炼接口一次只能 groupBy 一个维度，但 filter 支持多维度组合，
        所以归属关系只能靠逐层下钻问出来：
          1) groupBy=API_KEY_ID                              -> 每个 Key 的金额
          2) filter API_KEY_ID=Key, groupBy=MAAS_TYPE       -> 该 Key 下的业务类型
          3) filter API_KEY_ID=Key + MAAS_TYPE=类型,
             groupBy=BASE_MODEL                              -> 该 Key + 业务类型下的基础模型
        第 3 步的金额才是真正归属于「某把 Key 的某次模型调用里的某个模型」的钱。

        下钻请求数 = 1 + Key 数 + (Key x 业务类型) 对数，Key 多时请求量会涨，
        因此用 max_drill_calls 兜底；超限的 Key 按已知层级落库（标记未细分），
        保证钱不丢。
        """
        base_filters = list(filters or [])
        records: List[CostRecord] = []
        chunks = split_span(
            start, end, granularity,
            max_days=self.max_span_days,
            max_months=self.max_span_months,
        )
        for cs, ce in chunks:
            records.extend(self._key_detail_chunk(cs, ce, granularity, base_filters))
        return records

    # ------------------------------------------------------------------ #
    def _key_detail_chunk(
        self,
        chunk_start: str,
        chunk_end: str,
        granularity: str,
        filters: List[Tuple[str, List[str]]],
    ) -> List[CostRecord]:
        """采集一个跨度分片内的复合维度明细。"""
        out: List[CostRecord] = []
        calls = [0]

        def fetch(
            group_by: str, extra: Optional[List[Tuple[str, List[str]]]] = None
        ) -> Dict[str, Any]:
            calls[0] += 1
            try:
                return self._fetch_trend(
                    chunk_start, chunk_end, granularity, group_by,
                    filters=(filters + list(extra or [])),
                )
            except Exception as e:  # noqa: BLE001
                raise CollectorError(
                    f"百炼账单下钻失败 [{chunk_start}~{chunk_end} {granularity} "
                    f"{group_by}]: {e}"
                ) from e

        # ---- 1. 顶层：按 API Key 分组，同时拿到周期合计 ---- #
        top = fetch("API_KEY_ID")
        for period in top.get("resultByTime") or []:
            pdate = period.get("date")
            if not pdate:
                continue
            out.append(
                CostRecord(
                    source=SOURCE,
                    account="",
                    date=pdate,
                    granularity=granularity,
                    dimension="TOTAL",
                    group_key="TOTAL",
                    group_name="合计",
                    amount=period.get("amount"),
                    pretax_amount=period.get("pretaxAmount"),
                    tax_amount=period.get("taxAmount"),
                    currency=period.get("currency"),
                )
            )
        key_periods = _group_by_period(top)

        # 顶层金额是「各 Key 之和」的对照基准：下钻结果少一块钱都要补出来。
        # 下钻只会漏（TopN 截断 / 请求预算用尽 / 接口不给某层明细），不会多算。
        expected = _period_amounts(top)

        # ---- 2. 逐 Key 下钻：Key -> 业务类型 -> 基础模型 ---- #
        for key, periods in key_periods.items():
            parts = {"key": key, "key_name": _detail_name(periods)}
            if key == KEY_DETAIL_OTHERS or calls[0] >= self.max_drill_calls:
                # TopN 溢出桶 / 请求预算用尽：停在 Key 层级落库，不丢账
                for pdate, detail in periods.items():
                    out.append(_key_detail_record(pdate, granularity, parts, detail))
                continue

            sub = fetch("MAAS_TYPE", [("API_KEY_ID", [key])])
            maas_periods = _group_by_period(sub)
            if not maas_periods:
                for pdate, detail in periods.items():
                    out.append(_key_detail_record(pdate, granularity, parts, detail))
                continue

            # 注意：不能按「period 是否被覆盖」判断是否补记录 —— 同一个 Key 在
            # 同一天可能拆出多个业务类型，覆盖判断会把其中一个吞掉。
            # 唯一键是 (…, group_key)，group_key 已含 Key|类型|模型，天然不冲突。
            for maas, m_periods in maas_periods.items():
                maas_parts = dict(parts)
                maas_parts["maas_type"] = maas
                maas_parts["maas_type_name"] = _detail_name(m_periods)
                if maas == KEY_DETAIL_OTHERS or calls[0] >= self.max_drill_calls:
                    for pdate, detail in m_periods.items():
                        out.append(
                            _key_detail_record(pdate, granularity, maas_parts, detail)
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
                            _key_detail_record(pdate, granularity, maas_parts, detail)
                        )
                    continue

                for model, model_detail in model_periods.items():
                    model_parts = dict(maas_parts)
                    model_parts["base_model"] = model
                    model_parts["base_model_name"] = _detail_name(model_detail)
                    for pdate, detail in model_detail.items():
                        out.append(
                            _key_detail_record(pdate, granularity, model_parts, detail)
                        )

        # ---- 3. 对账：明细之和与顶层合计的差额，记一条「未拆分」兜底 ---- #
        out.extend(self._reconcile_key_detail(out, expected, granularity))
        return out

    # ------------------------------------------------------------------ #
    @staticmethod
    def _reconcile_key_detail(
        records: List[CostRecord],
        expected: Dict[str, Optional[float]],
        granularity: str,
    ) -> List[CostRecord]:
        """把下钻明细与顶层合计的差额补成「未拆分」记录。

        没有这一步，TopN 截断/预算用尽会让明细悄悄少钱，而且没人发现。
        差额记在 (Key 空|类型 空|模型 空) 这一组，看板上一眼能看出「有未拆分金额」。
        """
        actual: Dict[str, float] = {}
        for r in records:
            if r.dimension != KEY_DETAIL_DIMENSION:
                continue
            actual[r.date] = actual.get(r.date, 0.0) + (r.amount or 0.0)
        extra: List[CostRecord] = []
        for pdate, total in expected.items():
            if total is None:
                continue
            diff = round(total - actual.get(pdate, 0.0), 9)
            if diff <= KEY_DETAIL_TOLERANCE:
                continue
            extra.append(
                _key_detail_record(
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
    def collect_month_overview(
        self, month: str, dimension: str = "MAAS_TYPE"
    ) -> List[CostRecord]:
        """用 overview 接口拿某月账单总览（对账用）。"""
        try:
            data = fetch_overview(
                self.client,
                month=month,
                group_by=dimension,
                top_num=self.top_num,
                locale=self.locale,
                region_id=self.region,
                dimensions=self.options.get("filters"),
            )
        except Exception as e:  # noqa: BLE001
            raise CollectorError(f"百炼账单总览拉取失败 [{month}]: {e}") from e

        out: List[CostRecord] = []
        month_date = f"{month}-01"
        for g in data["groups"]:
            out.append(
                CostRecord(
                    source=SOURCE,
                    account=self.account,
                    date=month_date,
                    granularity="MONTH",
                    dimension=dimension,
                    group_key=str(g.get("key") or ""),
                    group_name=g.get("name"),
                    amount=g.get("amount"),
                    pretax_amount=g.get("pretaxAmount"),
                    tax_amount=g.get("taxAmount"),
                    currency=data.get("currency"),
                    bill_month=month,
                    attrs={"percentage": g.get("percentage")},
                )
            )
        return out

    # ------------------------------------------------------------------ #
    @staticmethod
    def _normalize(
        data: Dict[str, Any], dimension: str, granularity: str
    ) -> List[CostRecord]:
        records: List[CostRecord] = []
        for period in data.get("resultByTime") or []:
            pdate = period.get("date")
            if not pdate:
                continue
            details = period.get("details") or []
            # 周期合计：统一记一条 dimension='TOTAL' 的记录。
            # 这样「总额」永远有唯一来源，不会因为采集了多个维度而重复累加。
            total_amount = period.get("amount")
            if total_amount is None:
                total_amount = sum(d.get("amount") or 0 for d in details) or None
            records.append(
                CostRecord(
                    source=SOURCE,
                    account="",
                    date=pdate,
                    granularity=granularity,
                    dimension="TOTAL",
                    group_key="TOTAL",
                    group_name="合计",
                    amount=total_amount,
                    pretax_amount=period.get("pretaxAmount"),
                    tax_amount=period.get("taxAmount"),
                    currency=period.get("currency"),
                )
            )
            for d in details:
                records.append(
                    CostRecord(
                        source=SOURCE,
                        account="",
                        date=pdate,
                        granularity=granularity,
                        dimension=dimension,
                        group_key=str(d.get("key") or ""),
                        group_name=d.get("name"),
                        amount=d.get("amount"),
                        pretax_amount=d.get("pretaxAmount"),
                        tax_amount=d.get("taxAmount"),
                        currency=period.get("currency"),
                        attrs={"percentage": d.get("percentage")},
                    )
                )
        return records
