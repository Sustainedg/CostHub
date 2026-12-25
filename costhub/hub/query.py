# -*- coding: utf-8 -*-
"""第三层 · 查询与汇总。

这一层修掉了老版本几个真实的口径 bug：

  1. **DAY + MONTH 混算**：老代码按维度汇总时没加粒度过滤，
     同一天既可能被 DAY 行计入、又被 MONTH 行计入，翻倍。
     现在任何汇总都先确定「用哪个粒度的数据」，绝不相加。
  2. **总额口径混乱**：老代码靠 ``dimension=='TOTAL'`` 这种约定区分合计行。
     现在用显式的 ``record_type``，汇总默认只取 ``detail``，
     需要厂商权威总额时显式传 ``record_type='total'``。
  3. **跨币种相加**：所有汇总额一律用 ``amount_base``（基准币）。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from ..core.models import Expense, expense_to_ledger_row
from .db import _where, fetch_expenses

# 汇总默认只统计明细行
DEFAULT_RECORD_TYPE = "detail"


# --------------------------------------------------------------------------- #
# 粒度决策
# --------------------------------------------------------------------------- #
def _pick_granularity(
    conn: sqlite3.Connection, where: str, params: List[Any], want: str
) -> Tuple[str, str, str]:
    """决定用哪个粒度的数据做汇总。

    返回 ``(period 表达式, 粒度标签, 粒度过滤值)``。

    - 要 MONTH：有 MONTH 行就用 MONTH 行；否则把 DAY 行按月汇总（标签 ``DAY->MONTH``）。
    - 要 DAY：有 DAY 行就用 DAY 行；否则只能用 MONTH 行（无法拆到天，标签 ``MONTH->DAY``）。

    第三个返回值是要写进 WHERE 的 ``granularity`` 值——**没有它，
    DAY 行和 MONTH 行会被同一条 SQL 加在一起**（架构 §3.2 禁止）。
    它为空表示库里没有数据，不必加过滤。

    注意：探测用的 ``where`` 必须是**没有粒度过滤**的那一份，
    否则会先被筛成 DAY、再也看不到 MONTH，回退逻辑就废了。
    """
    rows = conn.execute(
        f"SELECT DISTINCT granularity FROM expenses{where}", params
    ).fetchall()
    avail = {r["granularity"] for r in rows}
    want = (want or "DAY").upper()

    if want == "MONTH":
        if "MONTH" in avail:
            return "period", "MONTH", "MONTH"
        if "DAY" in avail:
            return "substr(period,1,7) || '-01'", "DAY->MONTH", "DAY"
    else:
        if "DAY" in avail:
            return "period", "DAY", "DAY"
        if "MONTH" in avail:
            return "period", "MONTH->DAY", "MONTH"
    return "period", want, ""


def _resolve_granularity(
    conn: sqlite3.Connection, filters: Dict[str, Any], want: str
) -> Tuple[Dict[str, Any], str, str]:
    """按目标粒度收敛过滤器。

    返回 ``(新的 filters, period 表达式, 粒度标签)``。
    ``filters`` 里已经补上 ``granularity``，调用方**必须**用它重新生成
    WHERE，否则粒度隔离等于没做。
    """
    where, params = _where(filters)
    period_expr, label, gran = _pick_granularity(conn, where, params, want)
    if gran:
        filters = dict(filters)
        filters["granularity"] = gran
    return filters, period_expr, label


def _base_filters(
    start: str = "",
    end: str = "",
    source: str = "",
    vendor: str = "",
    account: str = "",
    fee_type: str = "",
    category: str = "",
    record_type: str = DEFAULT_RECORD_TYPE,
    granularity: str = "",
    include_superseded: bool = False,
) -> Dict[str, Any]:
    """把查询参数翻译成 ``_where()`` 认识的过滤器字典。

    ``granularity`` 是**硬过滤**：给了就只取那个粒度的行，
    留空表示不限制（明细列表用这个语义）。
    汇总类函数不直接用它，走 ``_resolve_granularity()``。
    """
    f: Dict[str, Any] = {}
    if start:
        f["start"] = start
    if end:
        f["end"] = end
    if source:
        f["source"] = source
    if vendor:
        f["vendor"] = vendor
    if account:
        f["account"] = account
    if fee_type:
        f["fee_type"] = fee_type
    if category:
        f["category"] = category
    if record_type:
        f["record_type"] = record_type
    if granularity:
        f["granularity"] = granularity
    if include_superseded:
        f["include_superseded"] = True
    return f


# --------------------------------------------------------------------------- #
# 汇总
# --------------------------------------------------------------------------- #
def _group_sum(
    conn: sqlite3.Connection,
    where: str,
    params: List[Any],
    period_expr: str,
    group_col: str,
) -> List[Dict[str, Any]]:
    sql = (
        f"SELECT {group_col} AS k, COALESCE(SUM(amount_base),0) AS total, COUNT(*) AS cnt "
        f"FROM expenses{where} GROUP BY {group_col} ORDER BY total DESC"
    )
    rows = conn.execute(sql, params).fetchall()
    return [
        {"key": r["k"] or "", "amount_base": round(float(r["total"] or 0), 6), "count": int(r["cnt"])}
        for r in rows
    ]


def summary(
    conn: sqlite3.Connection,
    start: str = "",
    end: str = "",
    granularity: str = "DAY",
    source: str = "",
    vendor: str = "",
    account: str = "",
    fee_type: str = "",
    category: str = "",
    record_type: str = DEFAULT_RECORD_TYPE,
) -> Dict[str, Any]:
    """总览。

    返回总金额（基准币）、按币种分列的金额、各维度分布与时间范围。
    """
    filters = _base_filters(
        start, end, source, vendor, account, fee_type, category, record_type
    )
    # 先定粒度，再重新生成 WHERE —— 后面的每一条聚合 SQL 都必须带着粒度过滤。
    filters, period_expr, gran_label = _resolve_granularity(conn, filters, granularity)
    where, params = _where(filters)

    row = conn.execute(
        f"SELECT COALESCE(SUM(amount_base),0) AS total, COUNT(*) AS cnt, "
        f"MIN(period) AS pmin, MAX(period) AS pmax FROM expenses{where}",
        params,
    ).fetchone()

    currency_rows = conn.execute(
        f"SELECT currency AS k, COALESCE(SUM(amount),0) AS total, COUNT(*) AS cnt "
        f"FROM expenses{where} GROUP BY currency ORDER BY total DESC",
        params,
    ).fetchall()

    tax_row = conn.execute(
        f"SELECT COALESCE(SUM(COALESCE(tax_amount,0) * COALESCE(exchange_rate,1)),0) AS t,"
        f" COALESCE(SUM(COALESCE(pretax_amount,0) * COALESCE(exchange_rate,1)),0) AS p "
        f"FROM expenses{where}",
        params,
    ).fetchone()

    base_row = conn.execute(
        "SELECT DISTINCT base_currency FROM expenses LIMIT 1"
    ).fetchone()
    base_currency = base_row["base_currency"] if base_row else "CNY"

    return {
        # 「想要」的标签：DAY / MONTH / DAY->MONTH（DAY 上卷成 MONTH）
        "granularity": gran_label,
        # 实际参与统计的行是什么粒度：DAY 或 MONTH（库为空时为 ""）。
        # 看板要用它给明细列表做硬过滤，保证 KPI 与明细表口径一致（架构 §3.2）。
        "granularity_rows": str(filters.get("granularity") or "").upper(),
        "record_type": record_type,
        "base_currency": base_currency,
        "total_amount_base": round(float(row["total"] or 0), 6),
        "total_tax_base": round(float(tax_row["t"] or 0), 6),
        "total_pretax_base": round(float(tax_row["p"] or 0), 6),
        "count": int(row["cnt"] or 0),
        "period_min": row["pmin"],
        "period_max": row["pmax"],
        "by_currency": [
            {
                "currency": r["k"] or "",
                "amount": round(float(r["total"] or 0), 6),
                "count": int(r["cnt"]),
            }
            for r in currency_rows
        ],
        "by_vendor": _group_sum(conn, where, params, period_expr, "vendor"),
        "by_category": _group_sum(conn, where, params, period_expr, "category"),
        "by_fee_type": _group_sum(conn, where, params, period_expr, "fee_type"),
        "by_account": _group_sum(conn, where, params, period_expr, "account"),
        "by_source": _group_sum(conn, where, params, period_expr, "source"),
        "by_period": _group_sum(conn, where, params, period_expr, period_expr),
    }


def by_period(
    conn: sqlite3.Connection,
    start: str = "",
    end: str = "",
    granularity: str = "DAY",
    record_type: str = DEFAULT_RECORD_TYPE,
    **kwargs: Any,
) -> List[Dict[str, Any]]:
    """按时间序列聚合。

    汇总默认只取 ``detail`` 行；要拿厂商权威总额时显式传 ``record_type="total"``。
    ``granularity`` 是「想要」的粒度，返回的每个点用 ``period`` 标识。
    """
    filters = _base_filters(start, end, record_type=record_type, **kwargs)
    filters, period_expr, gran_label = _resolve_granularity(conn, filters, granularity)
    where, params = _where(filters)
    rows = conn.execute(
        f"SELECT {period_expr} AS p, COALESCE(SUM(amount_base),0) AS total, COUNT(*) AS cnt "
        f"FROM expenses{where} GROUP BY {period_expr} ORDER BY {period_expr}",
        params,
    ).fetchall()
    return [
        {
            "period": r["p"],
            "amount_base": round(float(r["total"] or 0), 6),
            "count": int(r["cnt"]),
        }
        for r in rows
    ]


def trend(
    conn: sqlite3.Connection,
    start: str = "",
    end: str = "",
    record_type: str = DEFAULT_RECORD_TYPE,
    granularity: str = "DAY",
    **kwargs: Any,
) -> List[Dict[str, Any]]:
    """按月趋势（无论库里是日粒度还是月粒度，都折算成月）。

    ``granularity`` 是**想要**的粒度：想看日口径的月度趋势传 ``"DAY"``，
    想看月口径传 ``"MONTH"``。无论选哪套数据，都不会把两套加在一起。
    """
    filters = _base_filters(start, end, record_type=record_type, **kwargs)
    filters, _period_expr, _gran_label = _resolve_granularity(conn, filters, granularity)
    where, params = _where(filters)
    rows = conn.execute(
        f"SELECT substr(period,1,7) AS m, COALESCE(SUM(amount_base),0) AS total, COUNT(*) AS cnt "
        f"FROM expenses{where} GROUP BY m ORDER BY m",
        params,
    ).fetchall()
    out: List[Dict[str, Any]] = []
    prev: Optional[float] = None
    for r in rows:
        amount = round(float(r["total"] or 0), 6)
        out.append(
            {
                "month": r["m"],
                "amount_base": amount,
                "count": int(r["cnt"]),
                "change_ratio": None if prev in (None, 0) else round((amount - prev) / abs(prev), 6),
            }
        )
        prev = amount
    return out


def records(
    conn: sqlite3.Connection,
    start: str = "",
    end: str = "",
    source: str = "",
    vendor: str = "",
    account: str = "",
    fee_type: str = "",
    category: str = "",
    record_type: str = DEFAULT_RECORD_TYPE,
    granularity: str = "",
    include_superseded: bool = False,
    limit: Optional[int] = None,
    offset: int = 0,
    exclude_zero: bool = False,
) -> List[Expense]:
    """取明细。

    ``record_type`` 默认 ``detail``（与汇总同口径，避免把明细和总额行混在一起展示）；
    显式传 ``""`` 表示不过滤记录类型（detail / total 都返回）。

    ``granularity`` 是**硬过滤**：留空表示 DAY / MONTH 都返回，
    给了就只返回那个粒度的行。明细列表不替用户做「用哪套数据」的决定。
    """
    filters = _base_filters(
        start, end, source, vendor, account, fee_type, category, record_type,
        granularity, include_superseded,
    )
    if exclude_zero:
        filters["exclude_zero"] = True
    return fetch_expenses(conn, filters, limit=limit, offset=offset)


def count_records(
    conn: sqlite3.Connection,
    start: str = "",
    end: str = "",
    source: str = "",
    vendor: str = "",
    account: str = "",
    fee_type: str = "",
    category: str = "",
    record_type: str = DEFAULT_RECORD_TYPE,
    granularity: str = "",
    include_superseded: bool = False,
    exclude_zero: bool = False,
) -> int:
    """数一数有多少行满足 ``records()`` 的同一组过滤条件。

    与 ``records()`` 共享默认口径（``record_type="detail"``；显式传 ``""`` 表示不过滤）。
    分页接口的 ``total`` 必须用这个函数，不能拿 ``summary()["count"]`` 顶替——
    ``summary()`` 有自己的口径（默认只算 detail、只算一个粒度），
    拿来当分页总数会出现「total 和 items 对不上」。
    """
    filters = _base_filters(
        start, end, source, vendor, account, fee_type, category, record_type,
        granularity, include_superseded,
    )
    if exclude_zero:
        filters["exclude_zero"] = True
    where, params = _where(filters)
    row = conn.execute(
        f"SELECT COUNT(*) AS cnt FROM expenses{where}", params
    ).fetchone()
    return int(row["cnt"]) if row else 0


def export_rows(
    conn: sqlite3.Connection,
    start: str = "",
    end: str = "",
    source: str = "",
    vendor: str = "",
    account: str = "",
    fee_type: str = "",
    category: str = "",
    record_type: str = DEFAULT_RECORD_TYPE,
    granularity: str = "",
    exclude_zero: bool = False,
) -> List[Dict[str, Any]]:
    """导出成账本行（第四层 Excel / CSV 直接用）。

    默认只导出 ``detail`` 行；显式传 ``record_type=""`` 表示全部记录类型。
    """
    exps = records(
        conn,
        start=start,
        end=end,
        source=source,
        vendor=vendor,
        account=account,
        fee_type=fee_type,
        category=category,
        record_type=record_type,
        granularity=granularity,
        exclude_zero=exclude_zero,
    )
    return [expense_to_ledger_row(e) for e in exps]


def top_items(
    conn: sqlite3.Connection,
    start: str = "",
    end: str = "",
    limit: int = 10,
    record_type: str = DEFAULT_RECORD_TYPE,
    granularity: str = "DAY",
    **kwargs: Any,
) -> List[Dict[str, Any]]:
    """金额最大的若干条（按 item 聚合）。

    ``granularity`` 是**想要**的粒度，跟 ``summary()`` 一个口径：
    先决定用 DAY 还是 MONTH 的数据，再在这套数据里排序，绝不混算。
    """
    filters = _base_filters(start, end, record_type=record_type, **kwargs)
    filters, _period_expr, _gran_label = _resolve_granularity(conn, filters, granularity)
    where, params = _where(filters)
    rows = conn.execute(
        f"SELECT item AS k, COALESCE(SUM(amount_base),0) AS total, COUNT(*) AS cnt "
        f"FROM expenses{where} GROUP BY item ORDER BY total DESC LIMIT ?",
        params + [int(limit)],
    ).fetchall()
    return [
        {"item": r["k"] or "", "amount_base": round(float(r["total"] or 0), 6), "count": int(r["cnt"])}
        for r in rows
    ]


__all__ = [
    "DEFAULT_RECORD_TYPE",
    "summary",
    "by_period",
    "trend",
    "records",
    "count_records",
    "export_rows",
    "top_items",
]
