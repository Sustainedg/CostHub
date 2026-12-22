# -*- coding: utf-8 -*-
"""第三层 · 核对（对账）。

口径：
  * 周期内的 **合计行**（``record_type='total'``）是厂商给的权威总额；
  * 周期内的 **明细行**（``record_type='detail'``）加总后应该等于它；
  * 两者差得超过容差 -> 记一条 ``mismatch``。

注意：核对时**只在一个粒度内比较**。DAY 与 MONTH 是两套数据，
放在一起比会天然对不上——这正是老版本 double count 的根源。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..core.models import Expense

STATUS_OK = "ok"
STATUS_MISMATCH = "mismatch"
STATUS_MISSING = "missing_total"


@dataclass
class ReconResult:
    """一次核对的结果。"""

    source: str
    account: str
    period: str
    granularity: str
    total_amount_base: float = 0.0
    detail_amount_base: float = 0.0
    diff: float = 0.0
    diff_ratio: Optional[float] = None
    status: str = STATUS_OK
    message: str = ""
    detail_count: int = 0
    total_count: int = 0
    payload: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "account": self.account,
            "period": self.period,
            "granularity": self.granularity,
            "total_amount_base": round(self.total_amount_base, 6),
            "detail_amount_base": round(self.detail_amount_base, 6),
            "diff": round(self.diff, 6),
            "diff_ratio": self.diff_ratio,
            "status": self.status,
            "message": self.message,
            "detail_count": self.detail_count,
            "total_count": self.total_count,
        }


# --------------------------------------------------------------------------- #
# 核对
# --------------------------------------------------------------------------- #
def reconcile(
    expenses: Iterable[Expense],
    tolerance: float = 0.01,
    tolerance_ratio: float = 0.001,
) -> List[ReconResult]:
    """逐 (来源, 账号, 周期, 粒度) 核对。

    容差：绝对差 <= ``tolerance`` 或者相对差 <= ``tolerance_ratio`` 都算通过。
    """
    buckets: Dict[Tuple[str, str, str, str], List[Expense]] = {}
    for e in expenses or []:
        key = (e.source, e.account, e.period, e.granularity)
        buckets.setdefault(key, []).append(e)

    results: List[ReconResult] = []
    for (source, account, period, gran), items in sorted(buckets.items()):
        totals = [e for e in items if e.record_type == "total"]
        details = [e for e in items if e.record_type == "detail"]
        total_sum = sum(float(e.amount_base or 0) for e in totals)
        detail_sum = sum(float(e.amount_base or 0) for e in details)

        res = ReconResult(
            source=source,
            account=account,
            period=period,
            granularity=gran,
            total_amount_base=total_sum,
            detail_amount_base=detail_sum,
            diff=total_sum - detail_sum,
            detail_count=len(details),
            total_count=len(totals),
        )
        if not totals:
            res.status = STATUS_MISSING
            res.message = "缺少合计行，无法核对"
        elif not details:
            res.status = STATUS_MISSING
            res.message = "只有合计行，没有明细"
        else:
            ratio = abs(res.diff) / abs(total_sum) if total_sum else (0.0 if res.diff == 0 else 1.0)
            res.diff_ratio = ratio
            if abs(res.diff) <= tolerance or ratio <= tolerance_ratio:
                res.status = STATUS_OK
                res.message = "核对一致"
            else:
                res.status = STATUS_MISMATCH
                res.message = (
                    f"合计 {total_sum:.4f} 与明细 {detail_sum:.4f} 相差 {res.diff:.4f}"
                    f"（{ratio:.2%}）"
                )
        results.append(res)
    return results


def summarize(results: List[ReconResult]) -> Dict[str, Any]:
    """汇总核对结果。"""
    total = len(results or [])
    mismatch = sum(1 for r in results if r.status == STATUS_MISMATCH)
    missing = sum(1 for r in results if r.status == STATUS_MISSING)
    diff_sum = sum(r.diff for r in results)
    return {
        "checked": total,
        "ok": total - mismatch - missing,
        "mismatch": mismatch,
        "missing_total": missing,
        "total_diff": round(diff_sum, 6),
    }


__all__ = [
    "ReconResult",
    "STATUS_OK",
    "STATUS_MISMATCH",
    "STATUS_MISSING",
    "reconcile",
    "summarize",
]
