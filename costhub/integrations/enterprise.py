# -*- coding: utf-8 -*-
"""第四层 · 企业财务系统。

把 Hub 产出的统一费用投递到「企业财务」视角：
  * 总账 CSV（凭证日期 / 会计期间 / 成本中心 / 借贷科目口径…）；
  * 凭证 JSON 台账（每条一个借方科目 + 贷方科目的凭证）；
  * 可选的 webhook 模式：把凭证台账 POST 给企业内部的财务接口。

幂等：与个人记账一致，用 sidecar 状态文件记住已投递的 ``dedup_key``，
重复运行不会在总账里产生重复分录。
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
from typing import Any, Dict, List, Optional, Tuple

from ..core.models import (
    CATEGORY_NAMES,
    FEE_TYPE_NAMES,
    VENDOR_NAMES,
    Expense,
    compute_dedup_key,
)
from ..core.redact import redact_url
from .base import (
    BaseIntegration,
    ensure_parent,
    http_post_json,
    load_delivered,
    register,
    save_delivered,
    split_new,
    state_file_path,
)

#: 企业总账 CSV 的列
#:
#: 带「粒度」列：DAY 与 MONTH 是两套独立数据，月度行和 1 号的日明细
#: 在「会计期间」上长得一样，没有这一列就没法判断哪些行可以相加。
ENTERPRISE_COLUMNS: List[str] = [
    "凭证日期",
    "会计期间",
    "粒度",
    "主体账号",
    "成本中心",
    "项目",
    "供应商",
    "供应商名称",
    "费用类型",
    "费用分类",
    "原币金额",
    "币种",
    "本位币金额",
    "本位币",
    "税额",
    "不含税金额",
    "数量",
    "单位",
    "交易编号",
    "摘要",
    "来源",
]

#: 费用分类 -> 借方科目（可在 options["debit_account"] 里整体覆盖）
DEBIT_ACCOUNT_BY_CATEGORY: Dict[str, str] = {
    "ai_inference": "管理费用-AI服务",
    "ai_training": "管理费用-AI服务",
    "ai_platform": "管理费用-AI服务",
    "cloud_infra": "管理费用-云服务",
    "saas_subscription": "管理费用-软件订阅",
    "payment": "财务费用-手续费",
    "tax": "应交税费",
    "other": "管理费用-其他",
}

#: 兜底借方科目
DEFAULT_DEBIT_ACCOUNT = "管理费用-云服务"
#: 兜底贷方科目
DEFAULT_CREDIT_ACCOUNT = "应付账款-云服务"

#: 默认输出路径
DEFAULT_CSV_PATH = "./out/enterprise_gl.csv"
DEFAULT_JOURNAL_PATH = "./out/enterprise_journal.json"


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _voucher_date(expense: Expense) -> str:
    """凭证日期：优先发生日期，缺失时回落到归属期。"""
    occurred = (expense.occurred_at or "").strip()
    if len(occurred) >= 10:
        return occurred[:10]
    return (expense.period or "").strip()[:10]


def _cost_center(expense: Expense, default: str = "") -> str:
    """成本中心：options > dimensions.PROJECT > dimensions.cost_center。"""
    if default:
        return default
    dims = expense.dimensions or {}
    for key in ("PROJECT", "cost_center", "COST_CENTER"):
        value = dims.get(key)
        if value:
            return str(value)
    return ""


def _project(expense: Expense) -> str:
    """项目：dimensions.PROJECT > dimensions.project。"""
    dims = expense.dimensions or {}
    for key in ("PROJECT", "project"):
        value = dims.get(key)
        if value:
            return str(value)
    return ""


def build_enterprise_row(expense: Expense, options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Expense -> 企业总账的一行。"""
    options = options or {}
    fee_type_label = FEE_TYPE_NAMES.get(expense.fee_type, expense.fee_type)
    summary = f"{expense.item or ''} {fee_type_label}".strip()
    return {
        "凭证日期": _voucher_date(expense),
        "会计期间": (expense.period or "")[:7],
        "粒度": expense.granularity or "DAY",
        "主体账号": expense.account or "",
        "成本中心": _cost_center(expense, str(options.get("cost_center") or "")),
        "项目": _project(expense),
        "供应商": expense.vendor or "",
        "供应商名称": VENDOR_NAMES.get(expense.vendor, expense.vendor),
        "费用类型": fee_type_label,
        "费用分类": CATEGORY_NAMES.get(expense.category, expense.category),
        "原币金额": "" if expense.amount is None else round(float(expense.amount), 6),
        "币种": expense.currency or "",
        "本位币金额": "" if expense.amount_base is None else round(float(expense.amount_base), 6),
        "本位币": expense.base_currency or "",
        "税额": "" if expense.tax_amount is None else round(float(expense.tax_amount), 6),
        "不含税金额": "" if expense.pretax_amount is None else round(float(expense.pretax_amount), 6),
        "数量": "" if expense.quantity is None else expense.quantity,
        "单位": expense.unit or "",
        "交易编号": expense.transaction_id or "",
        "摘要": summary,
        "来源": expense.source or "",
    }


def debit_account_for(expense: Expense, options: Optional[Dict[str, Any]] = None) -> str:
    """按分类取借方科目；``options["debit_account"]`` 可整体覆盖。"""
    options = options or {}
    fixed = options.get("debit_account")
    if fixed:
        return str(fixed)
    return DEBIT_ACCOUNT_BY_CATEGORY.get(expense.category, DEFAULT_DEBIT_ACCOUNT)


def credit_account_for(options: Optional[Dict[str, Any]] = None) -> str:
    """贷方科目。"""
    options = options or {}
    fixed = options.get("credit_account")
    return str(fixed) if fixed else DEFAULT_CREDIT_ACCOUNT


def build_journal_entry(
    expense: Expense, options: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Expense -> 一张凭证（借贷各一科目，金额走本位币）。"""
    options = options or {}
    return {
        "凭证日期": _voucher_date(expense),
        "会计期间": (expense.period or "")[:7],
        "粒度": expense.granularity or "DAY",
        "借方科目": debit_account_for(expense, options),
        "贷方科目": credit_account_for(options),
        "金额": 0.0 if expense.amount_base is None else round(float(expense.amount_base), 6),
        "币种": expense.base_currency or "",
        "交易编号": expense.transaction_id or "",
    }


def _sort_key(payload: Dict[str, Any]) -> Tuple[str, str]:
    return (payload.get("occurred_at", ""), payload.get("transaction_id", ""))


def journal_idempotency_key(journal: List[Dict[str, Any]]) -> str:
    """凭证台账的幂等键：规范化 JSON 的 sha256。

    台账由 sidecar 状态全量重写、顺序稳定，因此同一份台账在重试或
    重跑时得到同一个键；接收方据此去重，webhook 重试不会重复入账。
    """
    canonical = json.dumps(journal, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# 业务出口
# --------------------------------------------------------------------------- #
@register("enterprise")
class EnterpriseIntegration(BaseIntegration):
    """企业财务系统。"""

    name = "enterprise"
    label = "企业财务"
    required_options: List[str] = []
    description = "企业财务：总账 CSV + 凭证 JSON 台账，可选 webhook 推送。"
    config_schema = [
        {"key": "path", "label": "总账 CSV 路径", "type": "string",
         "default": DEFAULT_CSV_PATH, "group": "general"},
        {"key": "journal_path", "label": "凭证 JSON 路径", "type": "string",
         "default": DEFAULT_JOURNAL_PATH, "group": "general"},
        {"key": "mode", "label": "输出模式", "type": "select", "default": "file",
         "options": ["file", "webhook"], "group": "general"},
        {"key": "cost_center", "label": "成本中心", "type": "string", "default": "",
         "group": "general"},
        {"key": "url", "label": "Webhook 地址", "type": "url", "default": None,
         "description": "mode=webhook 时必填", "group": "advanced"},
        {"key": "timeout", "label": "超时（秒）", "type": "number", "default": 30,
         "group": "advanced"},
    ]

    # ------------------------------------------------------------------ #
    def deliver(
        self,
        expenses: List[Expense],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """投递一批费用到企业财务系统。

        返回 ``{"ok":True,"target":"enterprise","count":N,"skipped":M,...}``；
        ``mode="webhook"`` 时额外 POST 凭证台账，返回里带 ``status``。

        ``mode="webhook"`` 时先 POST 再写文件与状态：POST 失败抛
        :class:`IntegrationError`，本地文件与投递状态保持不变；重试复用
        按台账内容计算的 ``Idempotency-Key``，接收方不会重复入账。
        """
        self.validate(expenses)
        expenses = list(expenses or [])

        csv_path = str(self.opt("path") or DEFAULT_CSV_PATH)
        journal_path = str(self.opt("journal_path") or DEFAULT_JOURNAL_PATH)
        state_path = str(self.opt("state_path") or state_file_path(csv_path))
        mode = str(self.opt("mode") or "file").strip().lower()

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
                "row": build_enterprise_row(expense, self.options),
                "entry": build_journal_entry(expense, self.options),
            }

        ordered = sorted(delivered.values(), key=_sort_key)
        journal = [payload.get("entry") or {} for payload in ordered]

        result: Dict[str, Any] = {
            "ok": True,
            "target": self.name,
            "count": len(new_items),
            "skipped": skipped,
            "total": len(ordered),
            "mode": mode,
            "path": os.path.abspath(csv_path),
            "journal_path": os.path.abspath(journal_path),
            "state_path": os.path.abspath(state_path),
            "delivered_keys": [
                key for key, _expense in new_items
            ],
            "failed_keys": [],
        }

        if mode == "webhook":
            # 先发 webhook：失败时本地文件与 sidecar 都不动，重试保持幂等。
            url = str(self.require("url"))
            status, _ = http_post_json(
                url,
                journal,
                headers={"Idempotency-Key": journal_idempotency_key(journal)},
                method="POST",
                timeout=float(self.opt("timeout", 30.0)),
                context=f"[{self.name}]",
            )
            result["url"] = redact_url(url)
            result["status"] = status
            result["posted"] = True

        self._write_csv(csv_path, ordered)
        self._write_journal(journal_path, journal)
        save_delivered(state_path, delivered)

        return result

    # ------------------------------------------------------------------ #
    @staticmethod
    def _write_csv(path: str, ordered: List[Dict[str, Any]]) -> None:
        """整体重写总账 CSV（幂等：不追加）。"""
        ensure_parent(path)
        with open(path, "w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.DictWriter(fh, fieldnames=ENTERPRISE_COLUMNS)
            writer.writeheader()
            for payload in ordered:
                writer.writerow(payload.get("row") or {})

    @staticmethod
    def _write_journal(path: str, journal: List[Dict[str, Any]]) -> None:
        """整体重写凭证台账 JSON。"""
        ensure_parent(path)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(journal, fh, ensure_ascii=False, indent=2)


__all__ = [
    "EnterpriseIntegration",
    "ENTERPRISE_COLUMNS",
    "DEBIT_ACCOUNT_BY_CATEGORY",
    "DEFAULT_CSV_PATH",
    "DEFAULT_JOURNAL_PATH",
    "build_enterprise_row",
    "build_journal_entry",
    "debit_account_for",
    "credit_account_for",
    "journal_idempotency_key",
]
