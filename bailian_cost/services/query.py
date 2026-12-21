# -*- coding: utf-8 -*-
"""查询与聚合服务：看板所有数字都从这里出。

三条口径约定（避免看板和记账系统对不上）：
  1. 「总额」只从 dimension='TOTAL' 的记录算；若库里没有 TOTAL 记录，
     退化为「各维度里合计最大的那个维度」，保证不会因为采了多个维度而重复累加。
  2. 按月查询时优先用 DAY 记录汇总成月；没有 DAY 记录才用 MONTH 记录。
  3. 订阅类费用（FEE_TYPE=subscription）不按天摊，采集器原样保留维度，
     需要摊销的话由记账系统那一侧决定。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from ..db import fetch_records
from ..models import (
    DIMENSION_NAMES,
    GRANULARITY_NAMES,
    KEY_DETAIL_DIMENSION,
    CostRecord,
    period_label,
    record_to_ledger_row,
)


# --------------------------------------------------------------------------- #
# 内部工具
# --------------------------------------------------------------------------- #
def _where(
    start: Optional[str],
    end: Optional[str],
    account: Optional[str],
    source: Optional[str],
    granularity: Optional[str] = None,
) -> Tuple[str, List[Any]]:
    where: List[str] = []
    params: List[Any] = []
    if start:
        where.append("date >= ?")
        params.append(start)
    if end:
        where.append("date <= ?")
        params.append(end)
    if account:
        where.append("account = ?")
        params.append(account)
    if source:
        where.append("source = ?")
        params.append(source)
    if granularity:
        where.append("granularity = ?")
        params.append(granularity)
    return (" WHERE " + " AND ".join(where)) if where else "", params


def _round(v: Optional[float]) -> Optional[float]:
    return None if v is None else round(float(v), 6)


def _sum(vals: List[Optional[float]]) -> Optional[float]:
    if not vals:
        return None
    return round(sum(v for v in vals if v is not None), 6)


# --------------------------------------------------------------------------- #
# 主聚合
# --------------------------------------------------------------------------- #
def summary(
    conn: sqlite3.Connection,
    granularity: str = "DAY",
    start: Optional[str] = None,
    end: Optional[str] = None,
    account: Optional[str] = None,
    source: Optional[str] = None,
    dimension: Optional[str] = None,
) -> Dict[str, Any]:
    """看板汇总数据。返回结构与前端约定一致。"""
    granularity = (granularity or "DAY").upper()
    if granularity not in ("DAY", "MONTH"):
        raise ValueError("granularity 只能是 DAY 或 MONTH")

    # ---- 1. 选定「口径来源维度」：TOTAL 优先，否则取合计最大的维度 ---- #
    dim_clause, dim_params = _where(start, end, account, source)
    dim_rows = conn.execute(
        f"""SELECT dimension AS d,
                   SUM(COALESCE(amount,0)) AS amt,
                   SUM(COALESCE(pretax_amount,0)) AS pre,
                   SUM(COALESCE(tax_amount,0)) AS tax,
                   COUNT(*) AS cnt
            FROM cost_records{dim_clause}
            GROUP BY dimension""",
        dim_params,
    ).fetchall()
    dim_totals = {
        r["d"]: {"amount": r["amt"], "pretax": r["pre"], "tax": r["tax"], "count": r["cnt"]}
        for r in dim_rows
    }
    if not dim_totals:
        return _empty_summary(granularity, start, end)

    primary = _pick_primary_dimension(dim_totals)

    # ---- 2. 期间序列：MONTH 优先用 DAY 汇总，没有再退回 MONTH ---- #
    rows = _period_rows(
        conn, granularity, start, end, account, source, primary, dim_totals
    )
    total_amount = _sum([r["amount"] for r in rows])
    total_pretax = _sum([r["pretax_amount"] for r in rows])
    total_tax = _sum([r["tax_amount"] for r in rows])
    currency = _first_currency(rows)

    # ---- 3. 按账号 ---- #
    by_account = _by_account(
        conn, granularity, start, end, source, primary, dim_totals
    )

    # ---- 4. 按维度拆解 ---- #
    by_dimension = _by_dimension(
        conn, granularity, start, end, account, source, dimension, primary, dim_totals
    )

    return {
        "granularity": granularity,
        "start": start,
        "end": end,
        "currency": currency,
        "total": {
            "amount": total_amount,
            "pretax_amount": total_pretax,
            "tax_amount": total_tax,
        },
        "by_account": by_account,
        "by_dimension": by_dimension,
        "series": [
            {
                "date": r["date"],
                "amount": r["amount"],
                "pretax_amount": r["pretax_amount"],
                "tax_amount": r["tax_amount"],
            }
            for r in rows
        ],
        "source_dimension": primary,
        "records": sum(r.get("count", 0) for r in by_dimension),
    }


def _empty_summary(granularity: str, start, end) -> Dict[str, Any]:
    return {
        "granularity": granularity,
        "start": start,
        "end": end,
        "currency": None,
        "total": {"amount": 0.0, "pretax_amount": 0.0, "tax_amount": 0.0},
        "by_account": [],
        "by_dimension": [],
        "series": [],
        "source_dimension": None,
        "records": 0,
    }


def _pick_primary_dimension(dim_totals: Dict[str, Dict[str, Any]]) -> str:
    """选口径来源维度：TOTAL 优先；否则取合计金额最大的维度。"""
    if "TOTAL" in dim_totals:
        return "TOTAL"
    return max(dim_totals.items(), key=lambda kv: kv[1]["amount"])[0]


def _period_rows(
    conn: sqlite3.Connection,
    granularity: str,
    start: Optional[str],
    end: Optional[str],
    account: Optional[str],
    source: Optional[str],
    primary: str,
    dim_totals: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """按粒度返回期间序列。MONTH 优先用 DAY 记录汇总。"""
    if granularity == "MONTH":
        day_rows = _raw_period_rows(
            conn, "DAY", start, end, account, source, primary
        )
        if day_rows:
            return _rollup_to_month(day_rows)
        month_rows = _raw_period_rows(
            conn, "MONTH", start, end, account, source, primary
        )
        return month_rows
    return _raw_period_rows(conn, "DAY", start, end, account, source, primary)


def _raw_period_rows(
    conn: sqlite3.Connection,
    granularity: str,
    start: Optional[str],
    end: Optional[str],
    account: Optional[str],
    source: Optional[str],
    primary: str,
) -> List[Dict[str, Any]]:
    clause, params = _where(start, end, account, source, granularity)
    params.append(primary)
    rows = conn.execute(
        f"""SELECT date,
                   SUM(COALESCE(amount,0))       AS amount,
                   SUM(COALESCE(pretax_amount,0)) AS pretax_amount,
                   SUM(COALESCE(tax_amount,0))    AS tax_amount,
                   COUNT(*)                      AS cnt,
                   MAX(COALESCE(currency,''))     AS currency
            FROM cost_records{clause} AND dimension = ?
            GROUP BY date
            ORDER BY date""",
        params,
    ).fetchall()
    return [
        {
            "date": r["date"],
            "amount": _round(r["amount"]),
            "pretax_amount": _round(r["pretax_amount"]),
            "tax_amount": _round(r["tax_amount"]),
            "count": r["cnt"],
            "currency": r["currency"] or None,
        }
        for r in rows
    ]


def _rollup_to_month(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    buckets: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        month = (r["date"] or "")[:7]
        if not month:
            continue
        b = buckets.setdefault(
            month,
            {"date": f"{month}-01", "amount": 0.0, "pretax_amount": 0.0,
             "tax_amount": 0.0, "count": 0, "currency": r.get("currency")},
        )
        b["amount"] += r["amount"] or 0.0
        b["pretax_amount"] += r["pretax_amount"] or 0.0
        b["tax_amount"] += r["tax_amount"] or 0.0
        b["count"] += r.get("count", 0)
    out = []
    for month in sorted(buckets):
        b = buckets[month]
        out.append(
            {
                "date": b["date"],
                "amount": _round(b["amount"]),
                "pretax_amount": _round(b["pretax_amount"]),
                "tax_amount": _round(b["tax_amount"]),
                "count": b["count"],
                "currency": b.get("currency"),
            }
        )
    return out


def _by_account(
    conn: sqlite3.Connection,
    granularity: str,
    start: Optional[str],
    end: Optional[str],
    source: Optional[str],
    primary: str,
    dim_totals: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    clause, params = _where(start, end, None, source, "DAY")
    params.append(primary)
    rows = conn.execute(
        f"""SELECT account,
                   SUM(COALESCE(amount,0))       AS amount,
                   SUM(COALESCE(pretax_amount,0)) AS pretax_amount,
                   SUM(COALESCE(tax_amount,0))    AS tax_amount,
                   COUNT(*)                       AS cnt
            FROM cost_records{clause} AND dimension = ?
            GROUP BY account
            ORDER BY amount DESC""",
        params,
    ).fetchall()
    return [
        {
            "account": r["account"] or "(未命名)",
            "amount": _round(r["amount"]),
            "pretax_amount": _round(r["pretax_amount"]),
            "tax_amount": _round(r["tax_amount"]),
            "count": r["cnt"],
        }
        for r in rows
    ]


def _by_dimension(
    conn: sqlite3.Connection,
    granularity: str,
    start: Optional[str],
    end: Optional[str],
    account: Optional[str],
    source: Optional[str],
    dimension: Optional[str],
    primary: str,
    dim_totals: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    clause, params = _where(start, end, account, source)
    rows = conn.execute(
        f"""SELECT dimension, group_key, MAX(group_name) AS group_name,
                   SUM(COALESCE(amount,0))       AS amount,
                   SUM(COALESCE(pretax_amount,0)) AS pretax_amount,
                   SUM(COALESCE(tax_amount,0))    AS tax_amount,
                   COUNT(*)                       AS cnt
            FROM cost_records{clause}
            GROUP BY dimension, group_key
            ORDER BY amount DESC""",
        params,
    ).fetchall()

    out = []
    for r in rows:
        dim = r["dimension"]
        if dimension and dim != dimension:
            continue
        if dim == "TOTAL" and len(dim_totals) > 1:
            # 有维度明细时，TOTAL 行是重复口径，不再单列
            continue
        out.append(
            {
                "dimension": dim,
                "dimension_name": DIMENSION_NAMES.get(dim, dim),
                "group_key": r["group_key"],
                "group_name": r["group_name"] or r["group_key"],
                "amount": _round(r["amount"]),
                "pretax_amount": _round(r["pretax_amount"]),
                "tax_amount": _round(r["tax_amount"]),
                "count": r["cnt"],
            }
        )
    return out


def _first_currency(rows: List[Dict[str, Any]]) -> Optional[str]:
    for r in rows:
        if r.get("currency"):
            return r["currency"]
    return None


# --------------------------------------------------------------------------- #
# 明细
# --------------------------------------------------------------------------- #
def records(
    conn: sqlite3.Connection,
    start: Optional[str] = None,
    end: Optional[str] = None,
    account: Optional[str] = None,
    dimension: Optional[str] = None,
    group_key: Optional[str] = None,
    source: Optional[str] = None,
    granularity: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    sort: str = "date",
    exclude_total: bool = True,
    exclude_zero: bool = True,
) -> Dict[str, Any]:
    """明细视图：默认不显示 TOTAL 合计行与金额为 0 的记录。

    这是给人看的明细表；口径汇总（看板总额、导出、推送）不走这里，
    所以过滤不影响「总额只认 TOTAL 行」的约定。
    """
    total, items = fetch_records(
        conn,
        start=start,
        end=end,
        account=account,
        dimension=dimension,
        group_key=group_key,
        source=source,
        granularity=granularity,
        limit=limit,
        offset=offset,
        sort=sort,
        exclude_total=exclude_total,
        exclude_zero=exclude_zero,
    )
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [_record_json(r) for r in items],
    }


def _record_json(r: CostRecord) -> Dict[str, Any]:
    d = r.to_dict()
    d["dimension_name"] = DIMENSION_NAMES.get(r.dimension, r.dimension)
    # 粒度语义：月记录的 date 是当月 1 号，必须写清它是「整月汇总」，
    # 否则会被误读成某一天的数据。
    d["granularity_name"] = GRANULARITY_NAMES.get(
        (r.granularity or "").upper(), r.granularity
    )
    d["period_label"] = period_label(r.date, r.granularity)
    # 业务字段：前端表格与记账系统只认这 7 列，不再自己拆 group_key
    ledger = record_to_ledger_row(r)
    d["channel"] = ledger["channel"]
    d["api_key"] = ledger["api_key"]
    d["maas_type"] = ledger["maas_type"]
    d["name"] = ledger["name"]
    if r.dimension == KEY_DETAIL_DIMENSION:
        attrs = r.attrs or {}
        d["api_key_name"] = attrs.get("api_key_name") or d["api_key"]
        d["maas_type_name"] = attrs.get("maas_type_name") or d["maas_type"]
        d["base_model"] = attrs.get("base_model") or ""
        d["base_model_name"] = attrs.get("base_model_name") or ""
    return d


# --------------------------------------------------------------------------- #
# 其它
# --------------------------------------------------------------------------- #
def accounts_used(conn: sqlite3.Connection) -> List[str]:
    rows = conn.execute(
        "SELECT DISTINCT account FROM cost_records WHERE account <> '' ORDER BY account"
    ).fetchall()
    return [r["account"] for r in rows]


def sources_used(conn: sqlite3.Connection) -> List[str]:
    rows = conn.execute(
        "SELECT DISTINCT source FROM cost_records ORDER BY source"
    ).fetchall()
    return [r["source"] for r in rows]


def date_range(conn: sqlite3.Connection) -> Tuple[Optional[str], Optional[str]]:
    row = conn.execute(
        "SELECT MIN(date) AS mn, MAX(date) AS mx FROM cost_records"
    ).fetchone()
    return (row["mn"], row["mx"]) if row else (None, None)


def export_records(
    conn: sqlite3.Connection,
    start: Optional[str] = None,
    end: Optional[str] = None,
    account: Optional[str] = None,
    dimension: Optional[str] = None,
    source: Optional[str] = None,
    granularity: Optional[str] = None,
) -> List[CostRecord]:
    total, items = fetch_records(
        conn,
        start=start,
        end=end,
        account=account,
        dimension=dimension,
        source=source,
        granularity=granularity,
        limit=1_000_000,
        offset=0,
        sort="date",
    )
    return items


def primary_dimension(
    conn: sqlite3.Connection,
    start: Optional[str] = None,
    end: Optional[str] = None,
    account: Optional[str] = None,
    source: Optional[str] = None,
) -> Optional[str]:
    """口径来源维度：TOTAL 优先，否则合计最大的那个维度。"""
    clause, params = _where(start, end, account, source)
    rows = conn.execute(
        f"""SELECT dimension AS d, SUM(COALESCE(amount,0)) AS amt
            FROM cost_records{clause}
            GROUP BY dimension""",
        params,
    ).fetchall()
    totals = {r["d"]: r["amt"] for r in rows}
    if not totals:
        return None
    return _pick_primary_dimension(totals)


def push_records(
    conn: sqlite3.Connection,
    start: Optional[str] = None,
    end: Optional[str] = None,
    account: Optional[str] = None,
    dimension: Optional[str] = None,
    source: Optional[str] = None,
    granularity: Optional[str] = None,
) -> Tuple[List[CostRecord], Dict[str, Any]]:
    """给记账系统用的取数：保证「不会重复记账」。

    规则：
      - 维度未指定时取口径维度（TOTAL 优先），避免 TOTAL 行 + 明细行一起累加；
      - 粒度未指定时优先 DAY（DAY 行优先，缺失才用 MONTH 行），避免日月重复。
    返回 (记录列表, 口径说明)。
    """
    used_dimension = dimension or primary_dimension(
        conn, start=start, end=end, account=account, source=source
    )
    used_granularity = granularity
    if not used_granularity:
        clause, params = _where(start, end, account, source, "DAY")
        n_day = conn.execute(
            f"SELECT COUNT(*) AS c FROM cost_records{clause}", params
        ).fetchone()["c"]
        used_granularity = "DAY" if n_day else "MONTH"

    recs = export_records(
        conn,
        start=start,
        end=end,
        account=account,
        dimension=used_dimension,
        source=source,
        granularity=used_granularity,
    )
    return recs, {
        "dimension": used_dimension,
        "granularity": used_granularity,
    }
