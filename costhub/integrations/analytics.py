# -*- coding: utf-8 -*-
"""第四层 · 数据分析。

把统一费用汇总成一份分析报告：
  * JSON —— 给程序 / 看板读；
  * Markdown —— 给人读（管道表格 + 口径说明）。

**关键口径（务必遵守）**：

1. 所有金额合计只统计 ``record_type == "detail"`` 的行。
   ``record_type == "total"`` 的行本身就是同一批数据的周期合计，
   把它和 detail 行一起累加会翻倍。报告里用 ``detail_only`` 显式标出这一点。
2. **DAY 和 MONTH 是两套独立数据**（架构 §3.2）。报告一次只算其中一套——
   先用 :func:`pick_granularity` 定下用哪套（默认有 DAY 用 DAY），
   另一套的行**不计入**任何合计，条数记在 ``excluded_other_granularity``，
   各粒度各自的金额列在 ``by_granularity`` 里，读者能看到自己漏了什么。
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

from ..core.models import (
    CATEGORY_NAMES,
    FEE_TYPE_NAMES,
    RECORD_TYPE_DETAIL,
    VENDOR_NAMES,
    Expense,
)
from .base import (
    BaseIntegration,
    ensure_parent,
    granularity_breakdown,
    pick_granularity,
    register,
)

#: 默认输出路径
DEFAULT_PATH = "./out/analytics_report.json"
DEFAULT_MARKDOWN_PATH = "./out/analytics_report.md"

#: top_items 取前几条
TOP_ITEMS_LIMIT = 10


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _is_detail(expense: Expense) -> bool:
    """是否计入合计的明细行。

    只有 ``record_type == "detail"`` 才计入；``total`` 行是周期合计，
    与明细行相加会重复计算。
    """
    return expense.record_type == RECORD_TYPE_DETAIL


def _base_currency(expenses: List[Expense]) -> str:
    """这批费用的基准币种（取第一个非空的）。"""
    for expense in expenses:
        if expense.base_currency:
            return expense.base_currency
    return "CNY"


def _share(part: float, total: float) -> float:
    """占比（百分比），分母为 0 时返回 0。"""
    if not total:
        return 0.0
    return round(part / total * 100.0, 4)


def _group(
    expenses: List[Expense], key_func
) -> Dict[str, Dict[str, Any]]:
    """按 key_func 分组求和：``{key: {"amount_base":.., "amount":.., "count":..}}``。"""
    buckets: Dict[str, Dict[str, Any]] = {}
    for expense in expenses:
        key = key_func(expense)
        bucket = buckets.setdefault(
            key, {"amount_base": 0.0, "amount": 0.0, "count": 0}
        )
        bucket["amount_base"] += float(expense.amount_base or 0.0)
        bucket["amount"] += float(expense.amount or 0.0)
        bucket["count"] += 1
    return buckets


def _month_of(period: str, fallback: str = "") -> str:
    """从归属期取月份（YYYY-MM）。"""
    text = (period or "").strip()
    if len(text) >= 7:
        return text[:7]
    occurred = (fallback or "").strip()
    if len(occurred) >= 7:
        return occurred[:7]
    return text


# --------------------------------------------------------------------------- #
# 业务出口
# --------------------------------------------------------------------------- #
@register("analytics")
class AnalyticsIntegration(BaseIntegration):
    """数据分析。"""

    name = "analytics"
    label = "数据分析"
    required_options: List[str] = []
    delivery_mode = "snapshot"
    description = "生成 JSON + Markdown 分析报告，按粒度隔离统计。"
    config_schema = [
        {"key": "path", "label": "JSON 报告路径", "type": "string",
         "default": DEFAULT_PATH, "group": "general"},
        {"key": "markdown_path", "label": "Markdown 报告路径", "type": "string",
         "default": DEFAULT_MARKDOWN_PATH, "group": "general"},
        {"key": "granularity", "label": "统计粒度", "type": "select", "default": "",
         "options": ["", "DAY", "MONTH"],
         "description": "留空自动（有 DAY 用 DAY）", "group": "general"},
    ]

    # ------------------------------------------------------------------ #
    def deliver(
        self,
        expenses: List[Expense],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """生成分析报告（JSON + Markdown）。

        返回 ``{"ok":True,"target":"analytics","path":...,
        "markdown_path":...,"count":N}``。
        """
        self.validate(expenses)
        expenses = list(expenses or [])

        path = str(self.opt("path") or DEFAULT_PATH)
        markdown_path = str(self.opt("markdown_path") or DEFAULT_MARKDOWN_PATH)
        granularity = str(self.opt("granularity") or "")

        report = self.build_report(expenses, granularity=granularity)

        ensure_parent(path)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)

        ensure_parent(markdown_path)
        with open(markdown_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(self.render_markdown(report))

        return {
            "ok": True,
            "target": self.name,
            "path": os.path.abspath(path),
            "markdown_path": os.path.abspath(markdown_path),
            "count": len(expenses),
            "granularity": report.get("summary", {}).get("granularity", ""),
        }

    # ------------------------------------------------------------------ #
    def build_report(
        self, expenses: List[Expense], granularity: str = ""
    ) -> Dict[str, Any]:
        """构造报告数据结构（纯函数，便于测试）。

        ``granularity`` 指定要算哪一套数据（``DAY`` / ``MONTH``）；
        留空则自动挑一套（有 DAY 用 DAY，只有 MONTH 才用 MONTH），
        另一套的行不计入合计，但会在 ``by_granularity`` 里列出，
        免得读者以为报告覆盖了全部数据。
        """
        expenses = list(expenses or [])
        gran_label, chosen, dropped = pick_granularity(expenses, granularity)

        details = [e for e in chosen if _is_detail(e)]
        others = [e for e in chosen if not _is_detail(e)]

        total_amount_base = sum(float(e.amount_base or 0.0) for e in details)
        base_currency = _base_currency(chosen or expenses)

        # 按币种的原币合计 -------------------------------------------------- #
        by_currency: Dict[str, float] = {}
        for expense in details:
            currency = expense.currency or ""
            by_currency[currency] = round(
                by_currency.get(currency, 0.0) + float(expense.amount or 0.0), 6
            )

        # record_type 计数 ---------------------------------------------------- #
        record_type_counts: Dict[str, int] = {}
        for expense in chosen:
            key = expense.record_type or "unknown"
            record_type_counts[key] = record_type_counts.get(key, 0) + 1

        # 日期范围 ------------------------------------------------------------ #
        dates = sorted(e.occurred_at for e in chosen if e.occurred_at)
        date_range = {
            "start": dates[0] if dates else "",
            "end": dates[-1] if dates else "",
        }

        # flags 计数 ---------------------------------------------------------- #
        flags: Dict[str, int] = {}
        for expense in chosen:
            for flag in expense.flags or []:
                flags[flag] = flags.get(flag, 0) + 1

        # 按期间 -------------------------------------------------------------- #
        period_buckets = _group(details, lambda e: e.period or "")
        by_period = [
            {
                "period": key,
                "amount_base": round(val["amount_base"], 6),
                "amount": round(val["amount"], 6),
                "count": val["count"],
            }
            for key, val in sorted(period_buckets.items())
        ]

        # 按供应商 ------------------------------------------------------------ #
        vendor_buckets = _group(details, lambda e: e.vendor or "")
        by_vendor = [
            {
                "vendor": key,
                "name": VENDOR_NAMES.get(key, key),
                "amount_base": round(val["amount_base"], 6),
                "amount": round(val["amount"], 6),
                "count": val["count"],
                "share": _share(val["amount_base"], total_amount_base),
            }
            for key, val in sorted(
                vendor_buckets.items(), key=lambda kv: -kv[1]["amount_base"]
            )
        ]

        # 按分类 -------------------------------------------------------------- #
        category_buckets = _group(details, lambda e: e.category or "")
        by_category = [
            {
                "category": key,
                "name": CATEGORY_NAMES.get(key, key),
                "amount_base": round(val["amount_base"], 6),
                "amount": round(val["amount"], 6),
                "count": val["count"],
                "share": _share(val["amount_base"], total_amount_base),
            }
            for key, val in sorted(
                category_buckets.items(), key=lambda kv: -kv[1]["amount_base"]
            )
        ]

        # 按费用类型 ---------------------------------------------------------- #
        fee_buckets = _group(details, lambda e: e.fee_type or "")
        by_fee_type = [
            {
                "fee_type": key,
                "name": FEE_TYPE_NAMES.get(key, key),
                "amount_base": round(val["amount_base"], 6),
                "amount": round(val["amount"], 6),
                "count": val["count"],
                "share": _share(val["amount_base"], total_amount_base),
            }
            for key, val in sorted(
                fee_buckets.items(), key=lambda kv: -kv[1]["amount_base"]
            )
        ]

        # 按账号 -------------------------------------------------------------- #
        account_buckets = _group(details, lambda e: e.account or "")
        by_account = [
            {
                "account": key,
                "amount_base": round(val["amount_base"], 6),
                "amount": round(val["amount"], 6),
                "count": val["count"],
                "share": _share(val["amount_base"], total_amount_base),
            }
            for key, val in sorted(
                account_buckets.items(), key=lambda kv: -kv[1]["amount_base"]
            )
        ]

        # 趋势（按月） + 环比 ------------------------------------------------- #
        month_buckets = _group(
            details, lambda e: _month_of(e.period or "", e.occurred_at or "")
        )
        trend: List[Dict[str, Any]] = []
        previous: Optional[float] = None
        for key, val in sorted(month_buckets.items()):
            amount_base = round(val["amount_base"], 6)
            change: Optional[float] = None
            change_pct: Optional[float] = None
            if previous is not None:
                change = round(amount_base - previous, 6)
                if previous:
                    change_pct = round((amount_base - previous) / previous * 100.0, 4)
            trend.append(
                {
                    "month": key,
                    "amount_base": amount_base,
                    "count": val["count"],
                    "change": change,
                    "change_pct": change_pct,
                }
            )
            previous = amount_base

        # top items ----------------------------------------------------------- #
        item_buckets = _group(details, lambda e: e.item or "")
        top_items = [
            {
                "item": key,
                "amount_base": round(val["amount_base"], 6),
                "amount": round(val["amount"], 6),
                "count": val["count"],
            }
            for key, val in sorted(
                item_buckets.items(), key=lambda kv: -kv[1]["amount_base"]
            )
        ][:TOP_ITEMS_LIMIT]

        return {
            "summary": {
                "detail_only": True,
                "granularity": gran_label,
                "count": len(details),
                "total_records": len(chosen),
                "excluded_total_records": len(others),
                "excluded_other_granularity": len(dropped),
                "total_amount_base": round(total_amount_base, 6),
                "base_currency": base_currency,
                "by_currency": by_currency,
                "record_type_counts": record_type_counts,
                "date_range": date_range,
            },
            "by_granularity": granularity_breakdown(expenses),
            "by_period": by_period,
            "by_vendor": by_vendor,
            "by_category": by_category,
            "by_fee_type": by_fee_type,
            "by_account": by_account,
            "trend": trend,
            "top_items": top_items,
            "flags": flags,
        }

    # ------------------------------------------------------------------ #
    def render_markdown(self, report: Dict[str, Any]) -> str:
        """把报告渲染成 Markdown（管道表格 + 口径说明）。"""
        summary = report.get("summary") or {}
        lines: List[str] = []

        lines.append("# 费用分析报告")
        lines.append("")
        lines.append(
            f"- 基准币种：{summary.get('base_currency', 'CNY')}"
        )
        lines.append(
            f"- 统计粒度：{summary.get('granularity') or '(空)'}"
            "（DAY 与 MONTH 是两套独立数据，本报告只算其中一套）"
        )
        lines.append(f"- 记录总数：{summary.get('total_records', 0)}")
        lines.append(f"- 计入合计的明细条数：{summary.get('count', 0)}")
        lines.append(
            f"- 本位币合计：{summary.get('total_amount_base', 0.0)}"
            f" {summary.get('base_currency', 'CNY')}"
        )
        range_ = summary.get("date_range") or {}
        lines.append(
            f"- 数据区间：{range_.get('start', '')} ~ {range_.get('end', '')}"
        )
        lines.append("")

        lines.append("## 按供应商")
        lines.append("")
        lines.append("| 供应商 | 名称 | 本位币金额 | 条数 | 占比 |")
        lines.append("| --- | --- | ---: | ---: | ---: |")
        for row in report.get("by_vendor") or []:
            lines.append(
                f"| {row['vendor']} | {row['name']} | {row['amount_base']} "
                f"| {row['count']} | {row['share']}% |"
            )
        lines.append("")

        lines.append("## 按费用分类")
        lines.append("")
        lines.append("| 分类 | 名称 | 本位币金额 | 条数 | 占比 |")
        lines.append("| --- | --- | ---: | ---: | ---: |")
        for row in report.get("by_category") or []:
            lines.append(
                f"| {row['category']} | {row['name']} | {row['amount_base']} "
                f"| {row['count']} | {row['share']}% |"
            )
        lines.append("")

        lines.append("## 月度趋势")
        lines.append("")
        lines.append("| 月份 | 本位币金额 | 条数 | 环比增减 | 环比增减% |")
        lines.append("| --- | ---: | ---: | ---: | ---: |")
        for row in report.get("trend") or []:
            change = "-" if row.get("change") is None else row["change"]
            change_pct = "-" if row.get("change_pct") is None else f"{row['change_pct']}%"
            lines.append(
                f"| {row['month']} | {row['amount_base']} | {row['count']} "
                f"| {change} | {change_pct} |"
            )
        lines.append("")

        lines.append("## 口径说明")
        lines.append("")
        lines.append(
            "- 本报告所有金额合计**只统计 `record_type == \"detail\"` 的行**"
            "（`detail_only = true`）。"
        )
        lines.append(
            "- `record_type == \"total\"` 的行是同一批数据的周期合计，"
            "与明细行相加会重复计算，因此已排除。"
        )
        lines.append(
            f"- 本期共 {summary.get('total_records', 0)} 条记录，"
            f"其中 {summary.get('excluded_total_records', 0)} 条合计行被排除。"
        )
        lines.append("- 金额口径：原币金额取 `amount`，本位币金额取 `amount_base`。")
        lines.append(
            f"- 另有 {summary.get('excluded_other_granularity', 0)} 条属于其它粒度的记录"
            "未计入本报告（DAY 与 MONTH 不可相加）。各粒度明细见下表。"
        )
        lines.append("")

        breakdown = report.get("by_granularity") or []
        if breakdown:
            lines.append("## 各粒度分布")
            lines.append("")
            lines.append("| 粒度 | 记录数 | 明细条数 | 本位币金额 |")
            lines.append("| --- | ---: | ---: | ---: |")
            for row in breakdown:
                lines.append(
                    f"| {row['granularity']} | {row['count']} | {row['detail_count']} "
                    f"| {row['amount_base']} |"
                )
            lines.append("")

        return "\n".join(lines) + "\n"


__all__ = [
    "AnalyticsIntegration",
    "DEFAULT_PATH",
    "DEFAULT_MARKDOWN_PATH",
    "TOP_ITEMS_LIMIT",
]
