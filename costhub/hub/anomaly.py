# -*- coding: utf-8 -*-
"""第三层 · 异常检测。

检测的是「数据本身不对劲」的四类问题：

    amount_missing      金额缺失（标准化层已标，这里做汇总提醒）
    zero_amount         金额为 0
    negative_amount     负数（一般是退款，应确认是否已按 refund 处理）
    currency_missing    币种缺失（可能被当成基准币，金额可能被低估）
    spike               单笔金额显著高于同供应商的历史中位数
    period_mismatch     同一周期里混用了多个币种
    missing_total       只有明细没有合计行（无法对账）

检测结果写成 ``anomalies`` 表，CLI / API 都能查。
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

from ..core.models import Expense

SEVERITY_INFO = "info"
SEVERITY_WARNING = "warning"
SEVERITY_CRITICAL = "critical"


@dataclass
class Anomaly:
    """一条异常。"""

    kind: str
    severity: str = SEVERITY_WARNING
    message: str = ""
    dedup_key: str = ""
    source: str = ""
    account: str = ""
    period: str = ""
    expense_id: Optional[int] = None
    payload: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "message": self.message,
            "dedup_key": self.dedup_key,
            "source": self.source,
            "account": self.account,
            "period": self.period,
            "expense_id": self.expense_id,
            "payload": self.payload,
        }


# --------------------------------------------------------------------------- #
# 单条检查
# --------------------------------------------------------------------------- #
def check_single(expense: Expense) -> List[Anomaly]:
    """针对单条费用的检查。"""
    out: List[Anomaly] = []

    def _add(kind: str, severity: str, message: str, payload=None):
        out.append(
            Anomaly(
                kind=kind,
                severity=severity,
                message=message,
                dedup_key=expense.dedup_key,
                source=expense.source,
                account=expense.account,
                period=expense.period,
                payload=payload or {},
            )
        )

    if "amount_missing" in (expense.flags or []):
        _add("amount_missing", SEVERITY_WARNING, "金额缺失，按 0 入账")
    if expense.amount == 0:
        _add("zero_amount", SEVERITY_INFO, "金额为 0")
    if expense.amount < 0:
        _add(
            "negative_amount", SEVERITY_WARNING,
            "金额为负数，确认是否为退款",
            {"amount": expense.amount},
        )
    if "currency_missing" in (expense.flags or []):
        _add(
            "currency_missing", SEVERITY_WARNING,
            "币种缺失，可能被按基准币入账",
            {"assumed_currency": expense.currency},
        )
    if "time_missing" in (expense.flags or []):
        _add("time_missing", SEVERITY_WARNING, "时间缺失，已用当前时间占位")
    if "transaction_id_synthesized" in (expense.flags or []):
        _add(
            "transaction_id_synthesized", SEVERITY_INFO,
            "厂商未提供交易编号，已按业务字段生成",
        )
    return out


# --------------------------------------------------------------------------- #
# 群体检查
# --------------------------------------------------------------------------- #
def check_spikes(
    expenses: List[Expense], multiplier: float = 5.0, min_samples: int = 5
) -> List[Anomaly]:
    """同一供应商下，单笔金额远超中位数的尖峰。"""
    out: List[Anomaly] = []
    by_vendor: Dict[str, List[Expense]] = {}
    for e in expenses:
        if e.record_type != "detail":
            continue
        by_vendor.setdefault(e.vendor or "", []).append(e)

    for vendor, items in by_vendor.items():
        amounts = [float(e.amount_base or 0) for e in items]
        if len(amounts) < min_samples:
            continue
        med = statistics.median(amounts)
        if med <= 0:
            continue
        for e in items:
            value = float(e.amount_base or 0)
            if value > med * multiplier:
                out.append(
                    Anomaly(
                        kind="spike",
                        severity=SEVERITY_WARNING,
                        message=(
                            f"{vendor} 单笔基准币金额 {value:.2f} 超过历史中位数 "
                            f"{med:.2f} 的 {multiplier} 倍"
                        ),
                        dedup_key=e.dedup_key,
                        source=e.source,
                        account=e.account,
                        period=e.period,
                        payload={"amount_base": value, "median": med, "multiplier": multiplier},
                    )
                )
    return out


def check_mixed_currency(expenses: List[Expense]) -> List[Anomaly]:
    """同一 (来源, 账号, 周期) 里出现多个币种。"""
    out: List[Anomaly] = []
    buckets: Dict[tuple, set] = {}
    for e in expenses:
        if e.record_type != "detail":
            continue
        buckets.setdefault((e.source, e.account, e.period), set()).add(e.currency or "")
    for (source, account, period), currencies in buckets.items():
        if len(currencies) > 1:
            out.append(
                Anomaly(
                    kind="period_mismatch",
                    severity=SEVERITY_INFO,
                    message=(
                        f"{source}/{account} {period} 出现多个币种: "
                        f"{', '.join(sorted(currencies))}"
                    ),
                    source=source,
                    account=account,
                    period=period,
                    payload={"currencies": sorted(currencies)},
                )
            )
    return out


def check_missing_total(expenses: List[Expense]) -> List[Anomaly]:
    """有明细但没有合计行的周期（无法做总额核对）。"""
    out: List[Anomaly] = []
    buckets: Dict[tuple, set] = {}
    for e in expenses:
        if e.record_type == "detail":
            continue
        buckets.setdefault((e.source, e.account, e.period, e.granularity), set()).add("total")
    detail_buckets: Dict[tuple, set] = {}
    for e in expenses:
        if e.record_type == "detail":
            detail_buckets.setdefault(
                (e.source, e.account, e.period, e.granularity), set()
            ).add("detail")
    for key in detail_buckets:
        if key not in buckets:
            source, account, period, gran = key
            out.append(
                Anomaly(
                    kind="missing_total",
                    severity=SEVERITY_INFO,
                    message=f"{source}/{account} {period} 有明细但缺少合计行，无法对账",
                    source=source,
                    account=account,
                    period=period,
                    payload={"granularity": gran},
                )
            )
    return out


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def detect(
    expenses: Iterable[Expense],
    spike_multiplier: float = 5.0,
    spike_min_samples: int = 5,
) -> List[Anomaly]:
    """跑全部检查，返回异常列表。

    ``spike_multiplier`` / ``spike_min_samples`` 由 Hub 从 ``config.hub`` 透传，
    改配置即可生效（样本数不足时不做尖峰判定）。
    """
    items = list(expenses or [])
    out: List[Anomaly] = []
    for e in items:
        out.extend(check_single(e))
    out.extend(
        check_spikes(
            items, multiplier=spike_multiplier, min_samples=spike_min_samples
        )
    )
    out.extend(check_mixed_currency(items))
    out.extend(check_missing_total(items))
    return out


def summarize(anomalies: List[Anomaly]) -> Dict[str, int]:
    """按类型汇总异常数量。"""
    counts: Dict[str, int] = {}
    for a in anomalies or []:
        counts[a.kind] = counts.get(a.kind, 0) + 1
    return counts


__all__ = [
    "Anomaly",
    "SEVERITY_INFO",
    "SEVERITY_WARNING",
    "SEVERITY_CRITICAL",
    "check_single",
    "check_spikes",
    "check_mixed_currency",
    "check_missing_total",
    "detect",
    "summarize",
]
