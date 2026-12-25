# -*- coding: utf-8 -*-
"""零代码自定义出口共享的字段映射与取值工具。

只做 ``Expense`` → 扁平字段值的纯函数转换，不访问数据库 / 连接器。
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from ..core.models import (
    CATEGORY_NAMES,
    FEE_TYPE_NAMES,
    VENDOR_NAMES,
    Expense,
    expense_business_fields,
    expense_to_ledger_row,
)


def _lookup(mapping: Optional[Dict[str, Any]], key: str) -> Any:
    """在字典里取键，兼容大小写与下划线写法。"""
    if not isinstance(mapping, dict) or not key:
        return None
    if key in mapping:
        return mapping[key]
    upper = key.upper()
    if upper in mapping:
        return mapping[upper]
    lower = key.lower()
    if lower in mapping:
        return mapping[lower]
    return None


def ensure_dict(value: Any) -> Dict[str, Any]:
    """把 kv_map 配置归一成字典（兼容 JSON 字符串输入）。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def mapped_account_subject(
    expense: Expense, account_mapping: Optional[Dict[str, Any]] = None
) -> str:
    """按 ``category -> 会计科目`` 映射表取科目；未映射时回落到分类编码。"""
    category = str(expense.category or "")
    mapped = _lookup(account_mapping, category) if account_mapping else None
    if mapped not in (None, ""):
        return str(mapped)
    return category


def expense_field_map(expense: Expense) -> Dict[str, Any]:
    """把 Expense 展开成可被字段路径引用的扁平字典（票面/账本/业务字段）。"""
    row = expense_to_ledger_row(expense)
    row.update(expense_business_fields(expense))
    row.update(
        {
            "source_id": expense.source_id or "",
            "attributes": dict(expense.attributes or {}),
            "dimensions": dict(expense.dimensions or {}),
            "raw": dict(expense.raw or {}),
            "category_name": CATEGORY_NAMES.get(expense.category, expense.category),
            "vendor_name": VENDOR_NAMES.get(expense.vendor, expense.vendor),
            "fee_type_name": FEE_TYPE_NAMES.get(expense.fee_type, expense.fee_type),
        }
    )
    return row


def resolve_expense_field(
    expense: Expense,
    path: Any,
    account_mapping: Optional[Dict[str, Any]] = None,
    field_map: Optional[Dict[str, Any]] = None,
) -> Any:
    """按字段路径取值。

    支持的路径：

    * 顶层字段：``period`` / ``amount_base`` / ``granularity`` / ``name`` …；
    * 规范属性：``attributes.project``（优先 ``Expense.attributes``，
      缺失时回落到 ``dimensions`` 的同名键）；
    * 厂商维度：``dimensions.PROJECT``；
    * 原始响应：``raw.<key>``；
    * 科目映射：``mapped_subject``（按 ``account_mapping`` 把 category 映射成科目）。
    """
    key = str(path or "").strip()
    if not key:
        return ""
    if key in ("mapped_subject", "subject"):
        return mapped_account_subject(expense, account_mapping)
    if key.startswith("attributes."):
        sub = key.split(".", 1)[1]
        attrs = expense.attributes or {}
        value = _lookup(attrs, sub)
        if value in (None, ""):
            value = _lookup(expense.dimensions or {}, sub)
        return "" if value is None else value
    if key.startswith("dimensions."):
        sub = key.split(".", 1)[1]
        value = _lookup(expense.dimensions or {}, sub)
        return "" if value is None else value
    if key.startswith("raw."):
        current: Any = expense.raw or {}
        for part in key.split(".")[1:]:
            if not isinstance(current, dict):
                return ""
            value = _lookup(current, part)
            if value is None:
                return ""
            current = value
        if isinstance(current, (dict, list)):
            return json.dumps(current, ensure_ascii=False, sort_keys=True)
        return "" if current is None else current
    row = field_map if field_map is not None else expense_field_map(expense)
    value = row.get(key)
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return value


__all__ = [
    "mapped_account_subject",
    "expense_field_map",
    "resolve_expense_field",
    "ensure_dict",
]
