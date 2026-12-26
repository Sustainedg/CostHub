# -*- coding: utf-8 -*-
"""示例社区数据源插件：只依赖公开 SDK ``costhub.plugin_sdk``。

不访问网络，按请求日期区间生成确定性的天气 API 调用费用，用于演示
插件开发、安装、启用与通过 Hub 采集的全流程。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Iterable, List, Optional

from costhub.plugin_sdk import (
    BaseConnector,
    FACT_KIND_COST,
    RECORD_TYPE_DETAIL,
    RawRecord,
    TXN_SCOPE_ACCOUNT,
)


class WeatherCostConnector(BaseConnector):
    """按天生成确定性的天气 API 调用费用。"""

    name = "weather_cost"
    vendor = "saas"
    label = "天气 API 费用（演示插件）"
    description = "最小社区数据源插件（生成确定性的天气 API 费用）"
    requires_credentials = False
    default_category = "saas_subscription"
    txn_scope = TXN_SCOPE_ACCOUNT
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
            "label": "每日金额",
            "type": "number",
            "default": 12.5,
        },
        {
            "key": "item_name",
            "label": "费用项名称",
            "type": "string",
            "default": "天气 API 调用",
        },
    ]

    def collect(
        self,
        start: str,
        end: str,
        granularity: str = "DAY",
        dimensions: Optional[Iterable[str]] = None,
    ) -> List[RawRecord]:
        """生成 [start, end] 区间内每天一条的确定性原始记录。"""
        self.clear_warnings()
        gran = (granularity or "DAY").upper()
        start_date = date.fromisoformat((start or "2026-12-01")[:10])
        end_date = date.fromisoformat((end or start or "2026-12-01")[:10])
        if end_date < start_date:
            self.add_warning(
                f"结束日期 {end_date.isoformat()} 早于开始日期 {start_date.isoformat()}，已跳过"
            )
            return []
        try:
            amount = float(self.opt("daily_amount", 12.5))
        except (TypeError, ValueError):
            amount = 12.5
            self.add_warning("daily_amount 不是数字，已回退为 12.5")
        item_name = str(self.opt("item_name", "天气 API 调用") or "天气 API 调用")

        records: List[RawRecord] = []
        if gran == "MONTH":
            periods: List[str] = []
            year, month = start_date.year, start_date.month
            while (year, month) <= (end_date.year, end_date.month):
                periods.append(f"{year:04d}-{month:02d}-01")
                month += 1
                if month > 12:
                    month = 1
                    year += 1
        else:
            days = (end_date - start_date).days + 1
            periods = [
                (start_date + timedelta(days=offset)).isoformat()
                for offset in range(days)
            ]

        for period in periods:
            records.append(
                RawRecord(
                    connector=self.name,
                    vendor=self.vendor,
                    account=self.account,
                    occurred_at=f"{period}T00:00:00Z",
                    amount=round(amount, 6),
                    currency="CNY",
                    transaction_id=f"weather-{period}",
                    fee_type="usage",
                    item=item_name,
                    granularity=gran,
                    record_type=RECORD_TYPE_DETAIL,
                    kind=FACT_KIND_COST,
                    dimensions={"PROJECT": "demo-weather"},
                    raw={"source": "weather_cost", "period": period},
                )
            )
        return records
