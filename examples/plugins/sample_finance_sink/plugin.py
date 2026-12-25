# -*- coding: utf-8 -*-
"""示例财务出口插件：把 Expense 列表写成确定性的 JSON 快照。

仅依赖 ``costhub.plugin_sdk`` 与标准库，演示第四层插件的最小实现。
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

from costhub.plugin_sdk import (
    BaseIntegration,
    Expense,
    IntegrationError,
    pick_granularity,
)


def _row(expense: Expense) -> Dict[str, Any]:
    return {
        "dedup_key": expense.dedup_key,
        "transaction_id": expense.transaction_id,
        "period": expense.period,
        "granularity": expense.granularity,
        "record_type": expense.record_type,
        "account": expense.account,
        "source": expense.source,
        "vendor": expense.vendor,
        "category": expense.category,
        "item": expense.item,
        "amount": expense.amount,
        "currency": expense.currency,
        "amount_base": expense.amount_base,
        "base_currency": expense.base_currency,
        "attributes": dict(expense.attributes or {}),
    }


class SampleFinanceSinkIntegration(BaseIntegration):
    """把费用写成 JSON 快照，重复投递同一批数据产物一致。"""

    name = "sample_finance_sink"
    label = "示例财务出口"
    description = "最小可用财务出口插件（JSON 快照）"
    required_options = ["path"]
    delivery_mode = "snapshot"
    plugin_api_version = 1
    config_schema = [
        {
            "key": "path",
            "label": "输出 JSON 路径",
            "type": "string",
            "required": True,
            "default": "out/sample_finance.json",
        },
        {
            "key": "include_total",
            "label": "包含合计行",
            "type": "boolean",
            "default": False,
        },
        {
            "key": "granularity",
            "label": "导出粒度",
            "type": "select",
            "default": "",
            "options": [
                {"value": "", "label": "不限制（逐行保留原粒度）"},
                {"value": "DAY", "label": "仅日数据 (DAY)"},
                {"value": "MONTH", "label": "仅月数据 (MONTH)"},
            ],
        },
    ]

    def deliver(
        self,
        expenses: List[Expense],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        path = str(self.require("path") or "").strip()
        include_total = bool(self.opt("include_total", False))
        selected = [
            e
            for e in (expenses or [])
            if include_total or getattr(e, "record_type", "detail") != "total"
        ]
        want = str(self.opt("granularity") or "").strip().upper()
        selected_label = ""
        excluded = 0
        if want:
            selected_label, chosen, others = pick_granularity(selected, want)
            excluded = len(others)
            selected = chosen
        else:
            # 未指定粒度时逐行导出，每行保留自己的粒度，绝不跨粒度汇总。
            chosen = selected
        chosen.sort(key=lambda e: (e.dedup_key or "", e.period or ""))
        payload = {
            "integration": self.name,
            "count": len(chosen),
            "rows": [_row(e) for e in chosen],
        }
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = f"{path}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, path)
        except OSError as exc:
            raise IntegrationError(
                f"[{self.name}] 写入产物失败: {path}（{exc}）"
            ) from exc
        return {
            "ok": True,
            "count": len(chosen),
            "target": path,
            "granularity": selected_label or want,
            "excluded": excluded,
            "message": f"已生成示例财务快照：{path}",
        }
