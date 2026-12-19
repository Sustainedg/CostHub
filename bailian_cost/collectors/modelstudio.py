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
import sys
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from ..models import CostRecord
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
    """时间范围内的账单趋势。start/end 形如 '2026-12-01'。"""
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
