# -*- coding: utf-8 -*-
"""第四层 · 个人记账系统。

把 Hub 产出的统一费用投递到「个人账本」：
  * 一个 CSV 明细账本（UTF-8 BOM，Excel 双击就能正确打开）；
  * 一个纯文本流水账（人读 / 追加到别处）。

幂等：投递状态记在一个 sidecar 文件里（``<path>.state.json``），
已经投过的 ``dedup_key`` 会被跳过，不会出现「每跑一次就多一行」的经典 bug。
"""

from __future__ import annotations

import csv
import os
from typing import Any, Dict, List, Optional, Tuple

from ..core.models import (
    CATEGORY_NAMES,
    FEE_TYPE_NAMES,
    VENDOR_NAMES,
    Expense,
    compute_dedup_key,
)
from .base import (
    BaseIntegration,
    ensure_parent,
    load_delivered,
    register,
    save_delivered,
    split_new,
    state_file_path,
)

#: 个人账本的列（中文表头，个人记账场景下最常用的一组）
#:
#: 注意有「粒度」一列：DAY 与 MONTH 是两套独立数据，
#: 月度账本行（归属期是当月 1 号）和当天恰好是 1 号的日明细长得一模一样，
#: 没有这一列就没法分辨，也就无法判断哪些行可以相加。
PERSONAL_COLUMNS: List[str] = [
    "日期",
    "粒度",
    "分类",
    "供应商",
    "项目",
    "金额",
    "币种",
    "折算金额",
    "基准币种",
    "费用类型",
    "备注",
    "交易编号",
]

#: 默认输出路径
DEFAULT_CSV_PATH = "./out/personal_ledger.csv"
DEFAULT_JOURNAL_PATH = "./out/personal_journal.txt"


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _expense_date(expense: Expense) -> str:
    """账本日期：优先用归属期，缺失时回落到发生日期。"""
    period = (expense.period or "").strip()
    if len(period) >= 10:
        return period[:10]
    occurred = (expense.occurred_at or "").strip()
    return occurred[:10] if occurred else period


def _dimension_summary(expense: Expense) -> str:
    """把维度压成 ``k=v; k=v`` 的一行摘要。"""
    dims = expense.dimensions or {}
    if not dims:
        return ""
    return "; ".join(f"{key}={dims[key]}" for key in sorted(dims))


def build_personal_row(expense: Expense) -> Dict[str, Any]:
    """Expense -> 个人账本的一行（字典，键是中文表头）。"""
    remark = (expense.item or "").strip()
    dim_text = _dimension_summary(expense)
    if dim_text:
        remark = f"{remark} {dim_text}".strip()
    return {
        "日期": _expense_date(expense),
        "粒度": expense.granularity or "DAY",
        "分类": CATEGORY_NAMES.get(expense.category, expense.category),
        "供应商": VENDOR_NAMES.get(expense.vendor, expense.vendor),
        "项目": expense.item or "",
        "金额": round(float(expense.amount or 0.0), 6),
        "币种": expense.currency or "",
        "折算金额": round(float(expense.amount_base or 0.0), 6),
        "基准币种": expense.base_currency or "",
        "费用类型": FEE_TYPE_NAMES.get(expense.fee_type, expense.fee_type),
        "备注": remark,
        "交易编号": expense.transaction_id or "",
    }


def _money(value: Any) -> str:
    """金额显示：至少两位小数，最多六位（token 级小额不会被抹成 0）。"""
    if value is None or value == "":
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    text = f"{number:.6f}".rstrip("0")
    if text.endswith("."):
        text += "00"
    elif len(text.split(".")[1]) == 1:
        text += "0"
    return text


def _journal_line(expense: Expense) -> str:
    """一条流水的纯文本行。

    形如 ``2026-12-01 阿里云百炼  qwen-max 调用  12.34 CNY  [ai_inference]``。
    """
    vendor = VENDOR_NAMES.get(expense.vendor, expense.vendor)
    item = (expense.item or "").strip()
    amount = _money(expense.amount)
    return (
        f"{_expense_date(expense)} {expense.granularity or 'DAY'}  {vendor}  {item}  "
        f"{amount} {expense.currency or ''}  [{expense.fee_type}]"
    )


def _sort_key(payload: Dict[str, Any]) -> Tuple[str, str]:
    """按 (发生时间, 交易编号) 排序，保证输出稳定。"""
    return (payload.get("occurred_at", ""), payload.get("transaction_id", ""))


# --------------------------------------------------------------------------- #
# 业务出口
# --------------------------------------------------------------------------- #
@register("personal")
class PersonalIntegration(BaseIntegration):
    """个人记账系统。"""

    name = "personal"
    label = "个人记账"
    required_options: List[str] = []
    description = "个人账本：CSV 明细账本 + 纯文本流水账，按 dedup_key 幂等。"
    config_schema = [
        {"key": "path", "label": "CSV 账本路径", "type": "string",
         "default": DEFAULT_CSV_PATH, "group": "general"},
        {"key": "journal_path", "label": "流水账路径", "type": "string",
         "default": DEFAULT_JOURNAL_PATH, "group": "general"},
        {"key": "mode", "label": "输出模式", "type": "select", "default": "csv",
         "options": ["csv", "ledger_text"], "group": "general"},
        {"key": "state_path", "label": "幂等状态文件", "type": "string", "default": None,
         "description": "留空自动使用 <csv>.state.json", "group": "advanced"},
    ]

    # ------------------------------------------------------------------ #
    def deliver(
        self,
        expenses: List[Expense],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """投递一批费用到个人账本。

        返回 ``{"ok":True,"target":"personal","count":N,"skipped":M,...}``，
        其中 ``count`` 是本次新写入的条数，``skipped`` 是此前已投递被跳过的条数。
        """
        self.validate(expenses)
        expenses = list(expenses or [])

        csv_path = str(self.opt("path") or DEFAULT_CSV_PATH)
        journal_path = str(self.opt("journal_path") or DEFAULT_JOURNAL_PATH)
        state_path = str(self.opt("state_path") or state_file_path(csv_path))
        mode = str(self.opt("mode") or "csv").strip().lower()

        force = bool((context or {}).get("force"))
        delivered: Dict[str, Any] = (
            {} if self.opt("reset_state") else load_delivered(state_path)
        )
        if force:
            # force 只绕过本次去重过滤，不能清空历史日期的 sidecar 状态。
            new_items = [
                (e.dedup_key or compute_dedup_key(e), e) for e in expenses
            ]
            skipped = 0
        else:
            new_items, skipped = split_new(expenses, delivered)

        for key, expense in new_items:
            delivered[key] = {
                "occurred_at": expense.occurred_at or "",
                "transaction_id": expense.transaction_id or "",
                "row": build_personal_row(expense),
                "line": _journal_line(expense),
            }

        ordered = sorted(delivered.values(), key=_sort_key)

        if mode != "ledger_text":
            self._write_csv(csv_path, ordered)
        self._write_journal(journal_path, ordered)
        save_delivered(state_path, delivered)

        return {
            "ok": True,
            "target": self.name,
            "count": len(new_items),
            "skipped": skipped,
            "total": len(ordered),
            "mode": mode,
            "path": os.path.abspath(csv_path),
            "wrote_csv": mode != "ledger_text",
            "journal_path": os.path.abspath(journal_path),
            "state_path": os.path.abspath(state_path),
            "delivered_keys": [
                key for key, _expense in new_items
            ],
            "failed_keys": [],
        }

    # ------------------------------------------------------------------ #
    @staticmethod
    def _write_csv(path: str, ordered: List[Dict[str, Any]]) -> None:
        """整体重写 CSV（幂等的关键：不追加，只写全量）。"""
        ensure_parent(path)
        with open(path, "w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.DictWriter(fh, fieldnames=PERSONAL_COLUMNS)
            writer.writeheader()
            for payload in ordered:
                writer.writerow(payload.get("row") or {})

    @staticmethod
    def _write_journal(path: str, ordered: List[Dict[str, Any]]) -> None:
        """整体重写纯文本流水账。"""
        ensure_parent(path)
        with open(path, "w", newline="", encoding="utf-8") as fh:
            for payload in ordered:
                fh.write((payload.get("line") or "") + "\n")


# 注册已由类装饰器完成（见文件上方 ``@register("personal")``）

__all__ = [
    "PersonalIntegration",
    "PERSONAL_COLUMNS",
    "DEFAULT_CSV_PATH",
    "DEFAULT_JOURNAL_PATH",
    "build_personal_row",
]
