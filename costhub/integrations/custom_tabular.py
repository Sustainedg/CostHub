# -*- coding: utf-8 -*-
"""第四层 · 零代码自定义财务表格 / 凭证导出。

通过 ``columns`` 自定义表头与字段路径（支持 ``attributes.*`` 与
``mapped_subject`` 科目映射），输出 CSV 或 XLSX（无 ``openpyxl`` 时自动回落
CSV）。快照型出口：同一份输入重复导出产物一致。

粒度纪律：显式配置 ``granularity`` 时复用 :func:`pick_granularity` 严格只导出
那一套；未显式配置时按行导出（绝不跨粒度做汇总，每行保留自己的粒度）。
"""

from __future__ import annotations

import csv
import json
import os
from datetime import datetime
from typing import Any, Dict, List, Optional

from ..core.errors import IntegrationError
from ..core.models import Expense, compute_dedup_key
from .base import (
    BaseIntegration,
    ensure_parent,
    pick_granularity,
    register,
)
from .custom_common import ensure_dict, expense_field_map, resolve_expense_field

DEFAULT_FORMAT = "csv"
DEFAULT_INCLUDE_BOM = True

DEFAULT_COLUMNS: List[Dict[str, str]] = [
    {"header": "记账日期", "field": "period"},
    {"header": "粒度", "field": "granularity"},
    {"header": "账号", "field": "account"},
    {"header": "供应商", "field": "vendor"},
    {"header": "费用分类", "field": "category"},
    {"header": "借方科目", "field": "mapped_subject"},
    {"header": "金额(本位币)", "field": "amount_base"},
    {"header": "原币金额", "field": "amount"},
    {"header": "币种", "field": "currency"},
    {"header": "交易编号", "field": "transaction_id"},
]


def has_openpyxl() -> bool:
    """运行环境是否有 ``openpyxl``（决定 xlsx 还是降级 csv）。"""
    try:
        import openpyxl  # noqa: F401
    except ImportError:
        return False
    return True


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off", ""):
        return False
    return default


def _parse_columns(raw: Any) -> List[Dict[str, str]]:
    """解析 ``columns`` 配置；支持 JSON 字符串或列表。"""
    if raw in (None, "", [], {}):
        return [dict(item) for item in DEFAULT_COLUMNS]
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise IntegrationError(
                f"[custom_tabular] columns 不是合法 JSON: {exc}"
            ) from exc
    if not isinstance(raw, list):
        raise IntegrationError("[custom_tabular] columns 必须是数组")
    columns: List[Dict[str, str]] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise IntegrationError(
                f"[custom_tabular] columns 第 {index} 项必须是对象"
            )
        header = str(item.get("header") or "").strip()
        field = str(item.get("field") or "").strip()
        if not header or not field:
            raise IntegrationError(
                f"[custom_tabular] columns 第 {index} 项需要 header 与 field"
            )
        columns.append({"header": header, "field": field})
    return columns


def _cell_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return value


@register("custom_tabular")
class CustomTabularIntegration(BaseIntegration):
    """自定义财务表格 / 凭证导出。"""

    name = "custom_tabular"
    label = "自定义财务表格 / 凭证导出"
    required_options: List[str] = ["path"]
    delivery_mode = "snapshot"
    description = "按自定义列与科目映射导出财务 CSV/XLSX，快照重复生成结果一致。"
    config_schema = [
        {"key": "path", "label": "输出路径", "type": "string", "required": True,
         "placeholder": "out/voucher.csv", "group": "general"},
        {"key": "format", "label": "输出格式", "type": "select",
         "default": DEFAULT_FORMAT, "options": ["csv", "xlsx"], "group": "general",
         "description": "无 openpyxl 时 xlsx 自动回落为 CSV"},
        {"key": "columns", "label": "导出列定义（JSON 数组）", "type": "json",
         "default": [], "group": "general",
         "description": "[{\"header\": \"记账日期\", \"field\": \"period\"}]"},
        {"key": "account_mapping", "label": "科目映射（费用分类 -> 会计科目）",
         "type": "kv_map", "default": {}, "group": "general"},
        {"key": "granularity", "label": "粒度", "type": "select", "default": "",
         "options": ["", "DAY", "MONTH"], "group": "general",
         "description": "留空按行导出（不跨粒度汇总）；指定后只导出该粒度"},
        {"key": "include_bom", "label": "CSV 包含 UTF-8 BOM", "type": "boolean",
         "default": DEFAULT_INCLUDE_BOM, "group": "advanced"},
    ]

    def _build_rows(
        self,
        expenses: List[Expense],
        columns: List[Dict[str, str]],
        account_mapping: Dict[str, Any],
    ) -> List[List[Any]]:
        rows: List[List[Any]] = []
        for expense in expenses:
            field_map = expense_field_map(expense)
            rows.append(
                [
                    _cell_value(
                        resolve_expense_field(
                            expense, column["field"], account_mapping, field_map
                        )
                    )
                    for column in columns
                ]
            )
        return rows

    def deliver(
        self,
        expenses: List[Expense],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """导出费用到自定义表格（快照整体重写，不写 sidecar 状态）。"""
        self.validate(expenses)
        expenses = list(expenses or [])
        columns = _parse_columns(self.opt("columns"))
        account_mapping = ensure_dict(self.opt("account_mapping"))

        want = str(self.opt("granularity") or "").strip().upper()
        excluded = 0
        selected_label = ""
        if want:
            selected_label, chosen, others = pick_granularity(expenses, want)
            excluded = len(others)
            expenses = chosen
        else:
            # 未指定粒度时逐行导出；每行保留自己的粒度，不做任何跨粒度汇总。
            chosen = expenses
        ordered = sorted(
            chosen,
            key=lambda e: (
                (e.granularity or "").upper(),
                e.period or "",
                e.account or "",
                e.source or "",
                e.transaction_id or "",
                e.dedup_key or compute_dedup_key(e),
            ),
        )
        rows = self._build_rows(ordered, columns, account_mapping)

        target = str(self.opt("path") or "")
        fmt = str(self.opt("format") or DEFAULT_FORMAT).strip().lower()
        if fmt not in ("csv", "xlsx"):
            raise IntegrationError(
                f"[custom_tabular] 不支持 format: {fmt}（只支持 csv/xlsx）"
            )
        if fmt == "xlsx" and not has_openpyxl():
            fmt = "csv"
        path = self._resolve_path(target, fmt)
        if fmt == "xlsx":
            self._write_xlsx(path, columns, rows)
        else:
            include_bom = _as_bool(
                self.opt("include_bom", DEFAULT_INCLUDE_BOM), DEFAULT_INCLUDE_BOM
            )
            self._write_csv(path, columns, rows, include_bom)

        return {
            "ok": True,
            "target": self.name,
            "path": os.path.abspath(path),
            "format": fmt,
            "count": len(rows),
            "batches": 1,
            "granularity": selected_label or want,
            "excluded": excluded,
            "columns": len(columns),
            "delivered_keys": [
                e.dedup_key or compute_dedup_key(e) for e in ordered
            ],
            "failed_keys": [],
        }

    @staticmethod
    def _resolve_path(target: str, fmt: str) -> str:
        path = target
        if not path:
            path = f"./out/costhub_voucher.{fmt}"
        stem, ext = os.path.splitext(path)
        low = ext.lower()
        if fmt == "xlsx" and low != ".xlsx":
            return f"{stem or path}.xlsx"
        if fmt == "csv" and low in (".xlsx", ".xls"):
            return f"{stem}.csv"
        return path

    @staticmethod
    def _write_csv(
        path: str,
        columns: List[Dict[str, str]],
        rows: List[List[Any]],
        include_bom: bool,
    ) -> None:
        ensure_parent(path)
        encoding = "utf-8-sig" if include_bom else "utf-8"
        with open(path, "w", newline="", encoding=encoding) as fh:
            writer = csv.writer(fh)
            writer.writerow([column["header"] for column in columns])
            for row in rows:
                writer.writerow(row)

    @staticmethod
    def _write_xlsx(
        path: str,
        columns: List[Dict[str, str]],
        rows: List[List[Any]],
    ) -> None:
        import openpyxl
        from openpyxl.styles import Font

        ensure_parent(path)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "费用明细"
        ws.append([column["header"] for column in columns])
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for row in rows:
            ws.append(row)
        # 固定文档属性时间，尽量让相同输入生成字节稳定的快照产物。
        fixed = datetime(2000, 1, 1)
        try:
            wb.properties.created = fixed
            wb.properties.modified = fixed
        except Exception:  # noqa: BLE001 - 仅影响确定性元数据
            pass
        wb.save(path)


__all__ = [
    "CustomTabularIntegration",
    "DEFAULT_COLUMNS",
    "DEFAULT_FORMAT",
    "DEFAULT_INCLUDE_BOM",
    "has_openpyxl",
]
