# -*- coding: utf-8 -*-
"""第四层 · Excel 导出。

把 Hub 产出的统一费用导出成一份给人看 / 给财务发出去的 Excel：
  * ``明细`` —— 一行一条费用，列与账本字段（``LEDGER_FIELDS``）保持一致；
  * ``汇总`` —— 按 (期间, 供应商, 分类) 聚合的合计；
  * ``说明`` —— 口径说明（基准币种、条数、total 行不能与 detail 行相加）。

``openpyxl`` 是**可选**依赖：装了就出真正的 ``.xlsx``，没装就自动降级成
UTF-8 BOM 的 ``.csv``（只含「明细」内容）。因此不需要改 ``requirements.txt``。

确定性：不写任何生成时间戳，同样的输入永远得到同样的文件。
"""

from __future__ import annotations

import csv
import os
from typing import Any, Dict, List, Optional, Tuple

from ..core.models import (
    CATEGORY_NAMES,
    LEDGER_FIELDS,
    RECORD_TYPE_DETAIL,
    VENDOR_NAMES,
    Expense,
    expense_to_ledger_row,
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

#: 明细表额外追加的可读列
EXTRA_COLUMNS: List[str] = ["分类名称", "供应商名称"]

#: 明细表的最终列
DETAIL_COLUMNS: List[str] = list(LEDGER_FIELDS) + EXTRA_COLUMNS

#: 汇总表的列
SUMMARY_COLUMNS: List[str] = [
    "期间",
    "粒度",
    "供应商",
    "供应商名称",
    "费用分类",
    "分类名称",
    "原币金额合计",
    "币种",
    "本位币金额合计",
    "本位币",
    "条数",
    "合计行条数",
]

#: 需要套用千分位格式的金额列
AMOUNT_COLUMNS = {"amount", "amount_base", "tax_amount", "pretax_amount"}

#: 默认输出路径
DEFAULT_PATH = "./out/costhub_expenses.xlsx"

#: Excel 列宽上限（字符）
MAX_COL_WIDTH = 40


# --------------------------------------------------------------------------- #
# 可选依赖探测
# --------------------------------------------------------------------------- #
def has_openpyxl() -> bool:
    """运行环境里有没有 ``openpyxl``（决定出 xlsx 还是降级出 csv）。"""
    try:
        import openpyxl  # noqa: F401
    except ImportError:
        return False
    return True


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _detail_row(expense: Expense) -> Dict[str, Any]:
    """Expense -> 明细表的一行（账本字段 + 两个中文名）。"""
    row = expense_to_ledger_row(expense)
    row["分类名称"] = CATEGORY_NAMES.get(expense.category, expense.category)
    row["供应商名称"] = VENDOR_NAMES.get(expense.vendor, expense.vendor)
    return row


def _aggregate(
    rows: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """按 (粒度, 期间, 供应商, 分类) 聚合明细行。

    重要口径：

    1. **只统计 ``record_type == "detail"`` 的行**。
       ``record_type == "total"`` 的行本身就是同一批数据的周期合计，
       和 detail 行一起相加会翻倍。
    2. **DAY 与 MONTH 是两套独立数据**（架构 §3.2），不能混在一起加。
       所以粒度是聚合键的一部分，合计行也**按粒度各出一行**。

    返回 ``(汇总行列表, 合计行列表)``。
    """
    buckets: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    for row in rows:
        key = (
            str(row.get("granularity") or ""),
            str(row.get("period") or ""),
            str(row.get("vendor") or ""),
            str(row.get("category") or ""),
        )
        bucket = buckets.setdefault(
            key,
            {
                "granularity": key[0],
                "period": key[1],
                "vendor": key[2],
                "category": key[3],
                "amount": 0.0,
                "amount_base": 0.0,
                "currencies": [],
                "base_currencies": [],
                "count": 0,
                "total_count": 0,
            },
        )
        if row.get("record_type") != RECORD_TYPE_DETAIL:
            # 合计行只记个数，不参与金额累加（否则会翻倍）
            bucket["total_count"] += 1
            continue
        bucket["amount"] += float(row.get("amount") or 0.0)
        bucket["amount_base"] += float(row.get("amount_base") or 0.0)
        bucket["count"] += 1
        currency = str(row.get("currency") or "")
        if currency and currency not in bucket["currencies"]:
            bucket["currencies"].append(currency)
        base_currency = str(row.get("base_currency") or "")
        if base_currency and base_currency not in bucket["base_currencies"]:
            bucket["base_currencies"].append(base_currency)

    summary_rows: List[Dict[str, Any]] = []
    # 合计按粒度分开累加——DAY 和 MONTH 各自一行，绝不相加
    totals: Dict[str, Dict[str, Any]] = {}
    for key in sorted(buckets):
        bucket = buckets[key]
        gran = bucket["granularity"]
        acc = totals.setdefault(
            gran,
            {"amount": 0.0, "amount_base": 0.0, "count": 0, "total_count": 0},
        )
        acc["amount"] += bucket["amount"]
        acc["amount_base"] += bucket["amount_base"]
        acc["count"] += bucket["count"]
        acc["total_count"] += bucket["total_count"]
        summary_rows.append(
            {
                "期间": bucket["period"],
                "粒度": gran,
                "供应商": bucket["vendor"],
                "供应商名称": VENDOR_NAMES.get(bucket["vendor"], bucket["vendor"]),
                "费用分类": bucket["category"],
                "分类名称": CATEGORY_NAMES.get(
                    bucket["category"], bucket["category"]
                ),
                "原币金额合计": round(bucket["amount"], 6),
                "币种": "/".join(bucket["currencies"]),
                "本位币金额合计": round(bucket["amount_base"], 6),
                "本位币": "/".join(bucket["base_currencies"]),
                "条数": bucket["count"],
                "合计行条数": bucket["total_count"],
            }
        )

    total_rows: List[Dict[str, Any]] = []
    for gran in sorted(totals):
        acc = totals[gran]
        total_rows.append(
            {
                "期间": "合计",
                "粒度": gran,
                "供应商": "",
                "供应商名称": "",
                "费用分类": "",
                "分类名称": "",
                "原币金额合计": round(acc["amount"], 6),
                "币种": "",
                "本位币金额合计": round(acc["amount_base"], 6),
                "本位币": "",
                "条数": acc["count"],
                "合计行条数": acc["total_count"],
            }
        )
    return summary_rows, total_rows


def _base_currency(rows: List[Dict[str, Any]]) -> str:
    """这批明细的基准币种（取第一个非空的）。"""
    for row in rows:
        value = str(row.get("base_currency") or "")
        if value:
            return value
    return "CNY"


# --------------------------------------------------------------------------- #
# 业务出口
# --------------------------------------------------------------------------- #
@register("excel")
class ExcelIntegration(BaseIntegration):
    """Excel 导出。"""

    name = "excel"
    label = "Excel"
    required_options: List[str] = []
    delivery_mode = "snapshot"
    description = "导出 Excel（明细/汇总/说明）；无 openpyxl 时降级为 CSV。"
    config_schema = [
        {"key": "path", "label": "输出路径", "type": "string",
         "default": DEFAULT_PATH, "group": "general"},
        {"key": "sheet", "label": "工作表名", "type": "string", "default": "费用明细",
         "group": "general"},
    ]

    # ------------------------------------------------------------------ #
    def deliver(
        self,
        expenses: List[Expense],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """导出费用到 Excel（没有 openpyxl 时降级为 CSV）。

        幂等：sidecar 状态文件记住已投递的 ``dedup_key`` 与对应的账本行，
        重复投递时被跳过的条数记在 ``skipped`` 里；文件是**整体重写**的，
        因此同一批数据重复导出也不会出现重复行。

        返回 ``{"ok":True,"target":"excel","path":...,"format":"xlsx"|"csv",
        "count":N,"skipped":M}``。
        """
        self.validate(expenses)
        expenses = list(expenses or [])

        target = str(self.opt("path") or DEFAULT_PATH)
        state_path = str(self.opt("state_path") or state_file_path(target))

        delivered: Dict[str, Any] = load_delivered(state_path)
        new_items, skipped = split_new(expenses, delivered)

        for key, expense in new_items:
            delivered[key] = {
                "occurred_at": expense.occurred_at or "",
                "transaction_id": expense.transaction_id or "",
                "row": _detail_row(expense),
            }

        ordered = sorted(
            delivered.values(),
            key=lambda p: (p.get("occurred_at", ""), p.get("transaction_id", "")),
        )
        detail_rows = [payload.get("row") or {} for payload in ordered]

        if has_openpyxl():
            path = self._write_xlsx(target, detail_rows)
            file_format = "xlsx"
        else:
            path = self._write_csv_fallback(target, detail_rows)
            file_format = "csv"

        save_delivered(state_path, delivered)

        return {
            "ok": True,
            "target": self.name,
            "path": os.path.abspath(path),
            "format": file_format,
            "count": len(new_items),
            "skipped": skipped,
            "total": len(detail_rows),
        }

    # ------------------------------------------------------------------ #
    def _write_xlsx(self, target: str, detail_rows: List[Dict[str, Any]]) -> str:
        """写出真正的 ``.xlsx``（三张表）。"""
        import openpyxl
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter

        path = target
        if not path.lower().endswith(".xlsx"):
            path = f"{os.path.splitext(path)[0]}.xlsx"
        ensure_parent(path)

        wb = openpyxl.Workbook()

        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill("solid", fgColor="2F5597")
        header_align = Alignment(horizontal="center", vertical="center")

        # ---------------------------------------------------------------- #
        # 明细
        # ---------------------------------------------------------------- #
        ws = wb.active
        ws.title = "明细"
        ws.append(DETAIL_COLUMNS)
        for cell in ws[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_align
        for row in detail_rows:
            ws.append([row.get(col, "") for col in DETAIL_COLUMNS])
        ws.freeze_panes = "A2"

        amount_indexes = [
            DETAIL_COLUMNS.index(col)
            for col in DETAIL_COLUMNS
            if col in AMOUNT_COLUMNS
        ]
        for row_idx in range(2, ws.max_row + 1):
            for col_idx in amount_indexes:
                ws.cell(row=row_idx, column=col_idx + 1).number_format = "#,##0.00"

        self._autofit(ws, DETAIL_COLUMNS, get_column_letter)

        # ---------------------------------------------------------------- #
        # 汇总
        # ---------------------------------------------------------------- #
        ws_sum = wb.create_sheet("汇总")
        ws_sum.append(SUMMARY_COLUMNS)
        for cell in ws_sum[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_align
        summary_rows, total_rows = _aggregate(detail_rows)
        for row in summary_rows:
            ws_sum.append([row.get(col, "") for col in SUMMARY_COLUMNS])
        for row in total_rows:
            ws_sum.append([row.get(col, "") for col in SUMMARY_COLUMNS])
        amount_col_idx = SUMMARY_COLUMNS.index("原币金额合计") + 1
        base_col_idx = SUMMARY_COLUMNS.index("本位币金额合计") + 1
        for row_idx in range(2, ws_sum.max_row + 1):
            ws_sum.cell(row=row_idx, column=amount_col_idx).number_format = "#,##0.00"
            ws_sum.cell(row=row_idx, column=base_col_idx).number_format = "#,##0.00"
        ws_sum.freeze_panes = "A2"
        self._autofit(ws_sum, SUMMARY_COLUMNS, get_column_letter)

        # ---------------------------------------------------------------- #
        # 说明
        # ---------------------------------------------------------------- #
        ws_note = wb.create_sheet("说明")
        detail_count = sum(
            1 for r in detail_rows if r.get("record_type") == RECORD_TYPE_DETAIL
        )
        total_count = len(detail_rows) - detail_count
        granularities = sorted(
            {str(r.get("granularity") or "") for r in detail_rows if r.get("granularity")}
        )
        notes = [
            ("基准币种", _base_currency(detail_rows)),
            ("记录条数", len(detail_rows)),
            ("其中明细行(detail)", detail_count),
            ("其中合计行(total)", total_count),
            ("涉及粒度", "/".join(granularities) if granularities else "(无)"),
            (
                "口径说明",
                "record_type=total 的行是同一批数据的周期合计，"
                "不得与 record_type=detail 的行重复累加；「汇总」表只统计 detail 行。",
            ),
            (
                "汇总口径",
                "「汇总」表按 (粒度, 期间, 供应商, 费用分类) 聚合，金额取自 detail 行。",
            ),
            (
                "粒度隔离",
                "DAY 与 MONTH 是两套独立数据，合计行按粒度各出一行，"
                "两套的金额不可相加。",
            ),
            (
                "确定性",
                "本文件不写入生成时间戳，同样的输入总是得到同样的文件。",
            ),
        ]
        ws_note.append(["项目", "说明"])
        for cell in ws_note[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_align
        for key, value in notes:
            ws_note.append([key, value])
        ws_note.column_dimensions["A"].width = 24
        ws_note.column_dimensions["B"].width = MAX_COL_WIDTH

        wb.save(path)
        return path

    # ------------------------------------------------------------------ #
    @staticmethod
    def _autofit(ws, columns: List[str], get_column_letter) -> None:
        """按内容宽度自动调整列宽（上限 40 字符）。"""
        for idx, _col in enumerate(columns, start=1):
            letter = get_column_letter(idx)
            longest = 0
            for cell in ws[letter]:
                if cell.value is None:
                    continue
                longest = max(longest, len(str(cell.value)))
            ws.column_dimensions[letter].width = max(
                8, min(longest + 2, MAX_COL_WIDTH)
            )

    # ------------------------------------------------------------------ #
    @staticmethod
    def _write_csv_fallback(target: str, detail_rows: List[Dict[str, Any]]) -> str:
        """没有 openpyxl 时的降级方案：同 stem 的 ``.csv``（UTF-8 BOM）。"""
        path = target
        if not path.lower().endswith(".csv"):
            path = f"{os.path.splitext(path)[0]}.csv"
        ensure_parent(path)
        with open(path, "w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.DictWriter(fh, fieldnames=DETAIL_COLUMNS)
            writer.writeheader()
            for row in detail_rows:
                writer.writerow(row)
        return path


__all__ = [
    "ExcelIntegration",
    "DETAIL_COLUMNS",
    "SUMMARY_COLUMNS",
    "EXTRA_COLUMNS",
    "AMOUNT_COLUMNS",
    "DEFAULT_PATH",
    "has_openpyxl",
]
