# -*- coding: utf-8 -*-
"""第三层 · 去重。

两处去重：

  1. **批内去重** —— 同一批采集里出现两条 ``dedup_key`` 相同的记录，
     只保留最后一条（厂商后来补的金额更准）。
  2. **跨批去重** —— 数据库里已有的 ``dedup_key`` 不再重复插入，
     写库时用 ``ON CONFLICT DO UPDATE`` 覆盖（幂等）。

去重键由第二层生成：有交易编号用交易编号，没有就用业务字段哈希。
"""

from __future__ import annotations

import sqlite3
from typing import Dict, Iterable, List, Set, Tuple

from ..core.models import Expense


# --------------------------------------------------------------------------- #
# 批内去重
# --------------------------------------------------------------------------- #
def dedup_expenses(expenses: Iterable[Expense]) -> Tuple[List[Expense], List[Expense]]:
    """批内去重。

    返回 ``(保留的记录, 被丢弃的重复记录)``。
    同一个 ``dedup_key`` 只保留**最后**出现的那条。
    """
    kept: Dict[str, Expense] = {}
    order: List[str] = []
    dropped: List[Expense] = []
    for exp in expenses or []:
        key = exp.dedup_key
        if not key:
            dropped.append(exp)
            continue
        if key in kept:
            # 命中重复：丢弃先出现的那条，保留后来者（厂商后来补的金额更准）。
            # 注意 key 一定要重新挂回 order —— 否则这个 key 的所有副本都会消失，
            # 这一批该键的记录一条都入不了库。
            dropped.append(kept[key])
            order.remove(key)
        order.append(key)
        kept[key] = exp
    return [kept[k] for k in order], dropped


# --------------------------------------------------------------------------- #
# 跨批去重
# --------------------------------------------------------------------------- #
def existing_keys(
    conn: sqlite3.Connection, expenses: Iterable[Expense]
) -> Set[str]:
    """查数据库里哪些 ``dedup_key`` 已经存在。"""
    keys = [e.dedup_key for e in expenses or [] if e.dedup_key]
    if not keys:
        return set()
    found: Set[str] = set()
    chunk = 500
    for i in range(0, len(keys), chunk):
        part = keys[i: i + chunk]
        sql = f"SELECT dedup_key FROM expenses WHERE dedup_key IN ({','.join('?' for _ in part)})"
        rows = conn.execute(sql, part).fetchall()
        found.update(r["dedup_key"] for r in rows)
    return found


def split_new_and_existing(
    conn: sqlite3.Connection, expenses: Iterable[Expense]
) -> Tuple[List[Expense], List[Expense]]:
    """分成「库里没有的」和「库里已有的」。"""
    expenses = list(expenses or [])
    seen = existing_keys(conn, expenses)
    new = [e for e in expenses if e.dedup_key not in seen]
    old = [e for e in expenses if e.dedup_key in seen]
    return new, old


__all__ = ["dedup_expenses", "existing_keys", "split_new_and_existing"]
