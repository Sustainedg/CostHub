# -*- coding: utf-8 -*-
"""第三层 · 账单归档。

原始账单（厂商返回的原始响应）不进费用主表，但必须留档：
出了对账问题，要能回看「当时厂商到底返回了什么」。

归档目录结构::

    <archive_dir>/<source>/<account>/<period>.<granularity>.<kind>.json

同一 (source, account, period, granularity, kind) 只保留一份，重跑会覆盖并更新
sha256。粒度必须进文件名：DAY 与 MONTH 可能落在同一个 period（当月 1 号），
不区分就会互相覆盖。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from ..core.models import Expense, RawRecord

KIND_RAW = "raw"
KIND_NORMALIZED = "normalized"


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _period_of(record: Any) -> str:
    period = getattr(record, "period", None) or getattr(record, "occurred_at", "") or ""
    period = str(period)
    if len(period) >= 10:
        return period[:10]
    if len(period) == 7:
        return f"{period}-01"
    return period


def _safe(part: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in str(part)) or "unknown"


def _granularity_of(record: Any) -> str:
    """取记录粒度；缺失时归为 ``DAY``（与落库默认值一致）。"""
    return str(getattr(record, "granularity", "") or "DAY").upper()


# --------------------------------------------------------------------------- #
# 归档
# --------------------------------------------------------------------------- #
def archive_expenses(
    conn: sqlite3.Connection,
    expenses: Iterable[Expense],
    archive_dir: str,
    source: str = "",
    account: str = "",
    kind: str = KIND_NORMALIZED,
) -> List[Dict[str, Any]]:
    """把标准化后的费用按 (周期, 粒度) 归档成 JSON。"""
    buckets: Dict[Any, List[Expense]] = {}
    for e in expenses or []:
        buckets.setdefault((_period_of(e), _granularity_of(e)), []).append(e)
    return _write_buckets(
        conn, buckets, archive_dir, source, account, kind,
        lambda e: e.to_dict(),
        lambda e: float(e.amount_base or 0),
        lambda e: e.base_currency or "",
    )


def archive_raw_records(
    conn: sqlite3.Connection,
    records: Iterable[RawRecord],
    archive_dir: str,
    source: str = "",
    account: str = "",
    kind: str = KIND_RAW,
) -> List[Dict[str, Any]]:
    """把连接器产出的原始记录按 (周期, 粒度) 归档成 JSON。"""
    buckets: Dict[Any, List[RawRecord]] = {}
    for r in records or []:
        buckets.setdefault((_period_of(r), _granularity_of(r)), []).append(r)
    return _write_buckets(
        conn, buckets, archive_dir, source, account, kind,
        lambda r: r.to_dict(),
        lambda r: float(r.amount or 0),
        lambda r: r.currency or "",
    )


def _write_buckets(
    conn: sqlite3.Connection,
    buckets: Dict[Any, List[Any]],
    archive_dir: str,
    source: str,
    account: str,
    kind: str,
    dump: Any,
    amount_of: Any,
    currency_of: Any,
) -> List[Dict[str, Any]]:
    from .db import record_archive

    out: List[Dict[str, Any]] = []
    for (period, granularity), items in sorted(buckets.items()):
        src = source or (items[0].source if items else "")
        acct = account or (getattr(items[0], "account", "") if items else "")
        folder = os.path.join(archive_dir, _safe(src), _safe(acct))
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(
            folder, f"{_safe(period)}.{_safe(granularity)}.{_safe(kind)}.json"
        )
        payload = {
            "source": src,
            "account": acct,
            "period": period,
            "granularity": granularity,
            "kind": kind,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "record_count": len(items),
            "records": [dump(i) for i in items],
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, default=str)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        digest = _sha256(text)
        amount = sum(amount_of(i) for i in items)
        currency = currency_of(items[0]) if items else ""
        archive_id = record_archive(
            conn,
            source=src,
            account=acct,
            period=period,
            granularity=granularity,
            kind=kind,
            file_path=os.path.abspath(path),
            sha256=digest,
            record_count=len(items),
            amount_base=amount,
            currency=currency,
        )
        out.append(
            {
                "id": archive_id,
                "path": os.path.abspath(path),
                "period": period,
                "granularity": granularity,
                "record_count": len(items),
                "sha256": digest,
                "amount_base": round(amount, 6),
                "currency": currency,
            }
        )
    return out


__all__ = [
    "KIND_RAW",
    "KIND_NORMALIZED",
    "archive_expenses",
    "archive_raw_records",
]
