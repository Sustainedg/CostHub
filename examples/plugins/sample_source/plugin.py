# -*- coding: utf-8 -*-
"""示例数据源插件：不访问网络，按请求区间生成确定性的示例费用。

仅依赖公开 SDK ``costhub.plugin_sdk``，可直接作为社区数据源插件的模板。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional

from costhub.plugin_sdk import (
    BaseConnector,
    FACT_KIND_COST,
    RECORD_TYPE_DETAIL,
    RawRecord,
    TXN_SCOPE_ACCOUNT,
)


def _parse_date(value: Any, fallback: str) -> date:
    text = str(value or "").strip() or fallback
    return date.fromisoformat(text[:10])


def _iter_months(start: date, end: date) -> List[date]:
    out: List[date] = []
    year, month = start.year, start.month
    limit = end.year * 12 + end.month
    while year * 12 + month <= limit:
        out.append(date(year, month, 1))
        month += 1
        if month > 12:
            month = 1
            year += 1
    return out


class SampleSourceConnector(BaseConnector):
    """按天 / 按月生成确定性示例费用的数据源。"""

    name = "sample_source"
    vendor = "saas"
    label = "示例数据源"
    description = "最小可用数据源插件（生成示例订阅费用）"
    requires_credentials = False
    default_category = "saas_subscription"
    txn_scope = TXN_SCOPE_ACCOUNT
    full_snapshot = True
    capabilities = {
        "granularities": ["DAY", "MONTH"],
        "emits_total": False,
        "fact_kinds": [FACT_KIND_COST],
        "record_kinds": [FACT_KIND_COST],
    }
    default_dimensions: List[str] = []
    config_schema = [
        {
            "key": "daily_amount",
            "label": "每日示例金额",
            "type": "number",
            "default": 10,
        },
        {
            "key": "item_name",
            "label": "费用项名称",
            "type": "string",
            "default": "示例订阅",
        },
        {
            "key": "billing_cycle",
            "label": "计费周期",
            "type": "select",
            "default": "monthly",
            "options": [
                {"value": "monthly", "label": "包月订阅"},
                {"value": "usage", "label": "按量计费"},
            ],
        },
    ]

    def collect(
        self,
        start: str,
        end: str,
        granularity: str = "DAY",
        dimensions: Optional[Iterable[str]] = None,
    ) -> List[RawRecord]:
        self.clear_warnings()
        gran = (granularity or "DAY").upper()
        if gran not in ("DAY", "MONTH"):
            gran = "DAY"
        start_date = _parse_date(start, "2026-12-01")
        end_date = _parse_date(end, "2026-12-02")
        if end_date < start_date:
            self.add_warning(
                f"结束日期 {end_date.isoformat()} 早于开始日期 "
                f"{start_date.isoformat()}，已跳过"
            )
            return []
        try:
            amount = float(self.opt("daily_amount", 10))
        except (TypeError, ValueError):
            amount = 10.0
            self.add_warning("daily_amount 不是数字，已回退为 10")
        item_name = str(self.opt("item_name", "示例订阅") or "示例订阅")
        cycle = str(self.opt("billing_cycle", "monthly") or "monthly")
        fee_type = "subscription" if cycle == "monthly" else "usage"

        records: List[RawRecord] = []
        if gran == "MONTH":
            periods = [
                month.strftime("%Y-%m-01")
                for month in _iter_months(start_date, end_date)
            ]
        else:
            days = (end_date - start_date).days + 1
            if days > 366:
                self.add_warning("示例数据源单次最多生成 366 天，超出部分已截断")
                days = 366
            periods = [
                (start_date + timedelta(days=offset)).isoformat()
                for offset in range(days)
            ]
        for period in periods:
            dimensions_data: Dict[str, Any] = {"PROJECT": "demo-project"}
            records.append(
                RawRecord(
                    connector=self.name,
                    vendor=self.vendor,
                    account=self.account,
                    occurred_at=(
                        f"{period}T00:00:00Z" if gran == "DAY" else period
                    ),
                    amount=round(amount, 6),
                    currency="CNY",
                    transaction_id=f"sample-{gran.lower()}-{period}",
                    fee_type=fee_type,
                    category="saas_subscription",
                    item=item_name,
                    granularity=gran,
                    record_type=RECORD_TYPE_DETAIL,
                    kind=FACT_KIND_COST,
                    dimensions=dimensions_data,
                    raw={"source": "sample_source", "period": period},
                )
            )
        return records
