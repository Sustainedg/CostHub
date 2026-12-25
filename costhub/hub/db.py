# -*- coding: utf-8 -*-
"""第三层 · 费用管理中心存储。

只存 ``Expense``——标准化之后的数据。连接器的原始响应不进这张表，
它由 ``archive.py`` 以「账单归档」的形式单独留档。

关键约束：
  * ``dedup_key`` 唯一 —— 重复采集只会更新，不会产生第二条记录；
  * 写入用 ``INSERT ... ON CONFLICT(dedup_key) DO UPDATE``，天然幂等；
  * ``record_type='total'`` 的行是「周期合计」，汇总时**不能**和 detail 行一起加。
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from ..core.errors import HubError
from ..core.models import (
    LEDGER_STATUS_ACTIVE,
    LEDGER_STATUS_SUPERSEDED,
    BalanceSnapshot,
    Expense,
    UsageFact,
    compute_dedup_key,
)
from ..core.redact import redact_text
from .migrations import SCHEMA, apply_migrations

#: 老 ``cost_records`` 表里的来源名归一（老版本把百炼连接器名写成 modelstudio）。
#: 只用于 ``migrate`` 命令把老表搬进 ``expenses``。
LEGACY_SOURCE_ALIASES: Dict[str, str] = {
    "modelstudio": "aliyun_bailian",
}

EXPENSE_COLUMNS = [
    "transaction_id", "source", "vendor", "account", "occurred_at", "period",
    "granularity", "record_type", "amount", "currency", "amount_base",
    "base_currency", "exchange_rate", "tax_amount", "pretax_amount",
    "fee_type", "category", "item", "quantity", "unit", "dimensions",
    "dedup_key", "flags", "raw", "ingested_at",
    "source_id", "attributes", "ledger_status", "first_run_id", "last_run_id",
    "updated_at",
]

#: 用量事实表列（不含 ``id`` / ``updated_at``，``to_row`` 与 ``upsert`` 按此顺序）。
USAGE_FACT_COLUMNS = [
    "source_id", "source", "vendor", "account", "occurred_at", "period",
    "granularity", "metric", "item", "quantity", "unit", "dimensions",
    "attributes", "dedup_key", "raw", "ingested_at", "updated_at",
]

#: 余额快照表列（不含 ``id``）。
BALANCE_SNAPSHOT_COLUMNS = [
    "source_id", "source", "vendor", "account", "as_of", "currency",
    "balance", "dedup_key", "raw", "ingested_at",
]


# --------------------------------------------------------------------------- #
# 连接与初始化
# --------------------------------------------------------------------------- #
def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(db_path: str) -> sqlite3.Connection:
    """打开数据库连接（自动建目录）。"""
    if db_path != ":memory:":
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection) -> sqlite3.Connection:
    """建表（幂等，可重复调用）。

    表结构与旧库升级统一委托给 :mod:`costhub.hub.migrations`：
    补旧库缺列 → 建表与索引 → 校正索引定义。
    """
    apply_migrations(conn)
    conn.commit()
    return conn


def open_db(db_path: str) -> sqlite3.Connection:
    """连接 + 建表，一步到位。"""
    return init_db(connect(db_path))


# --------------------------------------------------------------------------- #
# 写入
# --------------------------------------------------------------------------- #
def upsert_expenses(
    conn: sqlite3.Connection, expenses: Iterable[Expense]
) -> Dict[str, int]:
    """幂等写入。

    返回 ``{"inserted": n, "updated": m, "skipped": k}``。
    同一个 ``dedup_key`` 第二次写入是 update，不会新增行。
    """
    expenses = list(expenses or [])
    if not expenses:
        return {"inserted": 0, "updated": 0, "skipped": 0}

    now_ts = now()
    inserted = updated = 0
    placeholders = ",".join("?" for _ in EXPENSE_COLUMNS)
    sql = (
        f"INSERT INTO expenses ({','.join(EXPENSE_COLUMNS)}) VALUES ({placeholders}) "
        f"ON CONFLICT(dedup_key) DO UPDATE SET "
        "transaction_id=excluded.transaction_id, source=excluded.source, "
        "vendor=excluded.vendor, account=excluded.account, "
        "occurred_at=excluded.occurred_at, period=excluded.period, "
        "granularity=excluded.granularity, record_type=excluded.record_type, "
        "amount=excluded.amount, currency=excluded.currency, "
        "amount_base=excluded.amount_base, base_currency=excluded.base_currency, "
        "exchange_rate=excluded.exchange_rate, tax_amount=excluded.tax_amount, "
        "pretax_amount=excluded.pretax_amount, fee_type=excluded.fee_type, "
        "category=excluded.category, item=excluded.item, quantity=excluded.quantity, "
        "unit=excluded.unit, dimensions=excluded.dimensions, "
        "flags=excluded.flags, raw=excluded.raw, "
        "source_id=excluded.source_id, attributes=excluded.attributes, "
        "ledger_status=excluded.ledger_status, "
        "first_run_id=COALESCE(expenses.first_run_id, excluded.first_run_id), "
        "last_run_id=excluded.last_run_id, updated_at=excluded.updated_at"
    )

    for exp in expenses:
        values = list(exp.to_row())          # 30 列，含 ingested_at
        values[24] = exp.ingested_at or now_ts
        values.append(now_ts)                # updated_at
        exists = conn.execute(
            "SELECT 1 FROM expenses WHERE dedup_key=?", (exp.dedup_key,)
        ).fetchone()
        conn.execute(sql, values)
        if exists:
            updated += 1
        else:
            inserted += 1

    conn.commit()
    return {"inserted": inserted, "updated": updated, "skipped": 0}


def upsert_usage_facts(
    conn: sqlite3.Connection, facts: Iterable[UsageFact]
) -> Dict[str, int]:
    """幂等写入用量事实（``UNIQUE(dedup_key)``）。返回 inserted/updated。"""
    facts = list(facts or [])
    if not facts:
        return {"inserted": 0, "updated": 0}
    now_ts = now()
    placeholders = ",".join("?" for _ in USAGE_FACT_COLUMNS)
    sql = (
        f"INSERT INTO usage_facts ({','.join(USAGE_FACT_COLUMNS)}) VALUES ({placeholders}) "
        "ON CONFLICT(dedup_key) DO UPDATE SET "
        "source_id=excluded.source_id, source=excluded.source, vendor=excluded.vendor, "
        "account=excluded.account, occurred_at=excluded.occurred_at, "
        "period=excluded.period, granularity=excluded.granularity, "
        "metric=excluded.metric, item=excluded.item, quantity=excluded.quantity, "
        "unit=excluded.unit, dimensions=excluded.dimensions, "
        "attributes=excluded.attributes, raw=excluded.raw, updated_at=excluded.updated_at"
    )
    inserted = updated = 0
    for fact in facts:
        values = list(fact.to_row())
        values.append(now_ts)  # updated_at
        exists = conn.execute(
            "SELECT 1 FROM usage_facts WHERE dedup_key=?", (fact.dedup_key,)
        ).fetchone()
        conn.execute(sql, values)
        if exists:
            updated += 1
        else:
            inserted += 1
    conn.commit()
    return {"inserted": inserted, "updated": updated}


def upsert_balance_snapshots(
    conn: sqlite3.Connection, snapshots: Iterable[BalanceSnapshot]
) -> Dict[str, int]:
    """幂等写入余额快照（``UNIQUE(dedup_key)``）。返回 inserted/updated。"""
    snapshots = list(snapshots or [])
    if not snapshots:
        return {"inserted": 0, "updated": 0}
    placeholders = ",".join("?" for _ in BALANCE_SNAPSHOT_COLUMNS)
    sql = (
        f"INSERT INTO balance_snapshots ({','.join(BALANCE_SNAPSHOT_COLUMNS)})"
        f" VALUES ({placeholders}) "
        "ON CONFLICT(dedup_key) DO UPDATE SET "
        "source_id=excluded.source_id, source=excluded.source, vendor=excluded.vendor, "
        "account=excluded.account, as_of=excluded.as_of, currency=excluded.currency, "
        "balance=excluded.balance, raw=excluded.raw, ingested_at=excluded.ingested_at"
    )
    inserted = updated = 0
    for snap in snapshots:
        exists = conn.execute(
            "SELECT 1 FROM balance_snapshots WHERE dedup_key=?", (snap.dedup_key,)
        ).fetchone()
        conn.execute(sql, list(snap.to_row()))
        if exists:
            updated += 1
        else:
            inserted += 1
    conn.commit()
    return {"inserted": inserted, "updated": updated}


def supersede_snapshot_rows(
    conn: sqlite3.Connection,
    source_id: str,
    granularity: str,
    start: str,
    end: str,
    run_id: int,
) -> int:
    """把同一接入点、同一粒度、同一窗口内**本批没有出现**的活跃行标为 superseded。

    用于全量快照连接器（百炼 / AWS / 火山 / 腾讯）：厂商重算或 TopN 变化后，
    旧行自动退场，避免残留脏数据；不是物理删除，审计仍可回看。返回受影响行数。

    ``granularity == "MONTH"`` 时把窗口规整为当月 1 号区间（``start[:7]-01`` ~
    ``end[:7]-01``），因为 MONTH 行的 ``period`` 统一归到当月 1 号。
    """
    if not source_id or not start or not end:
        return 0
    gran = (granularity or "DAY").upper()
    if gran == "MONTH":
        if len(start) >= 7:
            start = f"{start[:7]}-01"
        if len(end) >= 7:
            end = f"{end[:7]}-01"
    cur = conn.execute(
        "UPDATE expenses SET ledger_status=?, updated_at=?"
        " WHERE source_id=? AND granularity=? AND period>=? AND period<=?"
        " AND ledger_status=? AND (last_run_id IS NULL OR last_run_id != ?)",
        (
            LEDGER_STATUS_SUPERSEDED,
            now(),
            source_id,
            gran,
            start,
            end,
            LEDGER_STATUS_ACTIVE,
            int(run_id),
        ),
    )
    conn.commit()
    return int(cur.rowcount or 0)


def fetch_active_expenses_for_buckets(
    conn: sqlite3.Connection, buckets: Iterable[tuple]
) -> List[Expense]:
    """按 ``(source_id, account, period, granularity)`` 读取活跃费用行。

    用于核对与异常检测改为「查库重算」：不只看本批记录，而是把该窗口/粒度里所有
    活跃行一起纳入，避免合计与明细分两次采造成误报。
    """
    conds: List[str] = []
    args: List[Any] = []
    seen = set()
    for source_id, account, period, granularity in buckets or []:
        key = (source_id, account, period, granularity)
        if key in seen:
            continue
        seen.add(key)
        conds.append(
            "(source_id=? AND account=? AND period=? AND granularity=?)"
        )
        args.extend([source_id, account, period, (granularity or "DAY").upper()])
    if not conds:
        return []
    sql = (
        "SELECT * FROM expenses WHERE ledger_status=? AND ("
        + " OR ".join(conds)
        + ") ORDER BY period, source, id"
    )
    rows = conn.execute(sql, [LEDGER_STATUS_ACTIVE, *args]).fetchall()
    return [Expense.from_row(r) for r in rows]


def delete_expenses_by_dimension_keys(
    conn: sqlite3.Connection,
    dimensions: Iterable[str],
    source: str = "",
    account: str = "",
) -> int:
    """删除旧版按单维度拆分的明细行（仅删除 dimensions 只含这些 key 的行）。

    复合维度 API_KEY_DETAIL 采集成功后，用它清理旧版 MAAS_TYPE / BASE_MODEL /
    API_KEY_ID 三套散落明细；限定在同一 source + account 下，返回删除行数。
    """
    dims = {str(d) for d in (dimensions or []) if d}
    if not dims:
        return 0
    sql = "SELECT dedup_key, dimensions FROM expenses"
    clauses: List[str] = []
    args: List[Any] = []
    if source:
        clauses.append("source = ?")
        args.append(source)
    if account:
        clauses.append("account = ?")
        args.append(account)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    targets: List[str] = []
    for row in conn.execute(sql, args).fetchall():
        try:
            dim = json.loads(row["dimensions"] or "{}")
        except (TypeError, ValueError):
            continue
        keys = set(dim.keys()) if isinstance(dim, dict) else set()
        if keys and keys <= dims:
            targets.append(row["dedup_key"])
    if not targets:
        return 0
    placeholders = ",".join("?" for _ in targets)
    cur = conn.execute(
        f"DELETE FROM expenses WHERE dedup_key IN ({placeholders})", targets
    )
    conn.commit()
    return int(cur.rowcount or 0)


def log_run(
    conn: sqlite3.Connection,
    connector: str,
    account: str = "",
    start_date: str = "",
    end_date: str = "",
    granularity: str = "DAY",
    status: str = "ok",
    message: str = "",
    inserted: int = 0,
    updated: int = 0,
    skipped: int = 0,
    duration_ms: int = 0,
    started_at: str = "",
    source_id: str = "",
    feed: str = "",
    warnings_count: int = 0,
    error: str = "",
) -> int:
    """写一条采集批次日志，返回 run id。

    ``status`` 统一为 ``running | ok | partial | failed``；消息与错误文本
    写入前统一脱敏，避免凭证出现在采集日志里。
    """
    cur = conn.execute(
        "INSERT INTO collect_runs (connector, source_id, feed, account,"
        " start_date, end_date, granularity, status, message, error,"
        " warnings_count, inserted, updated, skipped, duration_ms,"
        " started_at, finished_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            connector, source_id, feed, account,
            start_date, end_date, granularity, status,
            redact_text(message), redact_text(error), int(warnings_count),
            int(inserted), int(updated), int(skipped), int(duration_ms),
            started_at or now(), now(),
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def update_run(
    conn: sqlite3.Connection,
    run_id: int,
    status: Optional[str] = None,
    message: Optional[str] = None,
    error: Optional[str] = None,
    inserted: Optional[int] = None,
    updated: Optional[int] = None,
    skipped: Optional[int] = None,
    duration_ms: Optional[int] = None,
    warnings_count: Optional[int] = None,
    source_id: Optional[str] = None,
    feed: Optional[str] = None,
) -> None:
    """更新一条采集批次日志（只更新显式传入的字段）。"""
    sets: List[str] = []
    args: List[Any] = []
    for column, value, transform in (
        ("status", status, None),
        ("message", message, redact_text),
        ("error", error, redact_text),
        ("inserted", inserted, int),
        ("updated", updated, int),
        ("skipped", skipped, int),
        ("duration_ms", duration_ms, int),
        ("warnings_count", warnings_count, int),
        ("source_id", source_id, None),
        ("feed", feed, None),
    ):
        if value is None:
            continue
        sets.append(f"{column}=?")
        args.append(transform(value) if transform else value)
    if not sets:
        return
    sets.append("finished_at=?")
    args.append(now())
    args.append(int(run_id))
    conn.execute(
        f"UPDATE collect_runs SET {', '.join(sets)} WHERE id=?", args
    )
    conn.commit()


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    status: str,
    message: str = "",
    error: str = "",
    inserted: int = 0,
    updated: int = 0,
    skipped: int = 0,
    duration_ms: int = 0,
    warnings_count: int = 0,
) -> None:
    """结束一次采集批次：写入最终状态、计数与耗时。"""
    update_run(
        conn,
        run_id,
        status=status,
        message=message,
        error=error,
        inserted=inserted,
        updated=updated,
        skipped=skipped,
        duration_ms=duration_ms,
        warnings_count=warnings_count,
    )


def last_collect_at(conn: sqlite3.Connection, connector: str = "", account: str = "") -> Optional[str]:
    sql = "SELECT finished_at FROM collect_runs WHERE status IN ('ok','partial')"
    args: List[Any] = []
    if connector:
        sql += " AND connector=?"
        args.append(connector)
    if account:
        sql += " AND account=?"
        args.append(account)
    sql += " ORDER BY id DESC LIMIT 1"
    row = conn.execute(sql, args).fetchone()
    return row["finished_at"] if row else None


def count_expenses(conn: sqlite3.Connection, record_type: str = "") -> int:
    if record_type:
        row = conn.execute(
            "SELECT COUNT(*) c FROM expenses WHERE ledger_status=? AND record_type=?",
            (LEDGER_STATUS_ACTIVE, record_type),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) c FROM expenses WHERE ledger_status=?",
            (LEDGER_STATUS_ACTIVE,),
        ).fetchone()
    return int(row["c"]) if row else 0


def distinct_values(conn: sqlite3.Connection, column: str) -> List[str]:
    """取某列的取值白名单（column 必须是白名单列名，防注入）。"""
    allowed = {
        "vendor", "source", "account", "currency", "base_currency",
        "fee_type", "category", "granularity", "record_type", "period",
    }
    if column not in allowed:
        raise HubError(f"不允许按该列分组: {column}")
    rows = conn.execute(
        f"SELECT DISTINCT {column} v FROM expenses"
        f" WHERE ledger_status=? AND {column} != '' ORDER BY v",
        (LEDGER_STATUS_ACTIVE,),
    ).fetchall()
    return [r["v"] for r in rows]


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #
def _where(filters: Optional[Dict[str, Any]]) -> Tuple[str, List[Any]]:
    filters = filters or {}
    clauses: List[str] = []
    args: List[Any] = []
    # 默认只看活跃账本行；审计需要看被快照替换的旧行时显式传 include_superseded=True。
    if not filters.get("include_superseded"):
        clauses.append("ledger_status = ?")
        args.append(LEDGER_STATUS_ACTIVE)
    if filters.get("start"):
        clauses.append("period >= ?")
        args.append(filters["start"])
    if filters.get("end"):
        clauses.append("period <= ?")
        args.append(filters["end"])
    for key in ("source", "vendor", "account", "currency", "fee_type", "category", "record_type"):
        if filters.get(key):
            clauses.append(f"{key} = ?")
            args.append(filters[key])
    if filters.get("base_currency"):
        clauses.append("base_currency = ?")
        args.append(filters["base_currency"])
    if filters.get("granularity"):
        clauses.append("granularity = ?")
        args.append(filters["granularity"])
    if filters.get("ids"):
        ids = list(filters["ids"])
        if ids:
            clauses.append("id IN (%s)" % ",".join("?" for _ in ids))
            args.extend(ids)
    if filters.get("flags"):
        clauses.append("flags LIKE ?")
        args.append(f"%{filters['flags']}%")
    if filters.get("exclude_zero"):
        clauses.append("amount_base IS NOT NULL AND amount_base <> 0")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, args


def fetch_expenses(
    conn: sqlite3.Connection,
    filters: Optional[Dict[str, Any]] = None,
    limit: Optional[int] = None,
    offset: int = 0,
) -> List[Expense]:
    where, args = _where(filters)
    sql = f"SELECT * FROM expenses{where} ORDER BY period, source, id"
    if limit:
        sql += " LIMIT ? OFFSET ?"
        args = args + [int(limit), int(offset)]
    rows = conn.execute(sql, args).fetchall()
    return [Expense.from_row(r) for r in rows]


def fetch_expense_rows(
    conn: sqlite3.Connection,
    filters: Optional[Dict[str, Any]] = None,
    limit: Optional[int] = None,
    offset: int = 0,
) -> List[sqlite3.Row]:
    where, args = _where(filters)
    sql = f"SELECT * FROM expenses{where} ORDER BY period, source, id"
    if limit:
        sql += " LIMIT ? OFFSET ?"
        args = args + [int(limit), int(offset)]
    return conn.execute(sql, args).fetchall()


def sum_amount_base(
    conn: sqlite3.Connection,
    filters: Optional[Dict[str, Any]] = None,
    column: str = "amount_base",
) -> float:
    """按条件求和。**默认只统计 detail 行**，避免和 total 行重复累加。"""
    if column not in ("amount", "amount_base", "tax_amount", "pretax_amount"):
        raise HubError(f"不允许求和的列: {column}")
    f = dict(filters or {})
    f.setdefault("record_type", "detail")
    where, args = _where(f)
    row = conn.execute(f"SELECT COALESCE(SUM({column}),0) s FROM expenses{where}", args).fetchone()
    return float(row["s"] or 0)


# --------------------------------------------------------------------------- #
# 账单归档
# --------------------------------------------------------------------------- #
def record_archive(
    conn: sqlite3.Connection,
    source: str,
    account: str,
    period: str,
    granularity: str,
    kind: str,
    file_path: str,
    sha256: str = "",
    record_count: int = 0,
    amount_base: Optional[float] = None,
    currency: str = "",
) -> int:
    conn.execute(
        "INSERT INTO bill_archives (source, account, period, granularity, kind,"
        " file_path, sha256, record_count, amount_base, currency, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(source, account, period, granularity, kind) DO UPDATE SET"
        " file_path=excluded.file_path, sha256=excluded.sha256,"
        " record_count=excluded.record_count, amount_base=excluded.amount_base,"
        " currency=excluded.currency, created_at=excluded.created_at",
        (
            source, account, period, granularity, kind, file_path, sha256,
            record_count, amount_base, currency, now(),
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id FROM bill_archives"
        " WHERE source=? AND account=? AND period=? AND granularity=? AND kind=?",
        (source, account, period, granularity, kind),
    ).fetchone()
    return int(row["id"]) if row else 0


def list_archives(
    conn: sqlite3.Connection, limit: int = 200
) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM bill_archives ORDER BY created_at DESC, id DESC LIMIT ?", (int(limit),)
    ).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------- #
# 投递幂等账本（Phase 4：按 target_id 隔离）
# --------------------------------------------------------------------------- #
def _delivery_row(
    row: Any, integration: str
) -> Optional[Dict[str, Any]]:
    """把一条投递记录归一成字典；接受去重键字符串或字典。"""
    if isinstance(row, str):
        key = row.strip()
        if not key:
            return None
        return {
            "dedup_key": key,
            "status": "ok",
            "external_id": "",
            "message": "",
            "delivered_at": "",
        }
    if not isinstance(row, dict):
        return None
    key = str(row.get("dedup_key") or row.get("key") or "").strip()
    if not key:
        return None
    status = str(row.get("status") or "ok").strip().lower()
    if status not in ("ok", "failed"):
        status = "ok" if status in ("success", "delivered", "") else "failed"
    return {
        "dedup_key": key,
        "status": status,
        "external_id": str(row.get("external_id") or ""),
        "message": redact_text(str(row.get("message") or "")),
        "delivered_at": str(row.get("delivered_at") or ""),
    }


def delivered_keys(conn: sqlite3.Connection, target_id: str) -> Set[str]:
    """某目标已经**成功**投递的 ``dedup_key`` 集合。

    只返回 ``status='ok'`` 的行；``failed`` 行不会被当成已投递，
    因此失败批在下次重试时仍会被重新选中。
    """
    if not target_id:
        return set()
    rows = conn.execute(
        "SELECT dedup_key FROM deliveries WHERE target_id=? AND status='ok'",
        (str(target_id),),
    ).fetchall()
    return {str(r["dedup_key"]) for r in rows}


def record_deliveries(
    conn: sqlite3.Connection,
    target_id: str,
    integration: str,
    rows: Iterable[Any],
) -> Dict[str, int]:
    """批量记录某个目标的投递结果（按 ``(target_id, dedup_key)`` 幂等 upsert）。

    ``rows`` 可以是去重键字符串集合，也可以是含 ``dedup_key`` / ``status`` /
    ``external_id`` / ``message`` / ``delivered_at`` 的字典集合。仅成功投递写
    ``ok``；失败可写 ``failed``，不会阻断下次重试。返回写入计数。
    """
    if not target_id:
        return {"recorded": 0, "ok": 0, "failed": 0}
    if isinstance(rows, dict):
        # 兼容 {"dedup_key": "...", ...} 单条记录与 {key: payload} 映射两种写法。
        if "dedup_key" in rows or "key" in rows:
            raw_rows: Iterable[Any] = [rows]
        else:
            raw_rows = [
                {"dedup_key": key, "status": "ok"}
                for key in rows.keys()
            ]
    else:
        raw_rows = rows or []

    now_ts = now()
    recorded = ok_count = failed_count = 0
    for raw in raw_rows:
        item = _delivery_row(raw, integration)
        if item is None:
            continue
        status = item["status"]
        if status == "ok":
            ok_count += 1
        else:
            failed_count += 1
        conn.execute(
            "INSERT INTO deliveries"
            " (target_id, integration, dedup_key, status, external_id,"
            "  message, delivered_at)"
            " VALUES (?,?,?,?,?,?,?)"
            " ON CONFLICT(target_id, dedup_key) DO UPDATE SET"
            " integration=excluded.integration, status=excluded.status,"
            " external_id=excluded.external_id, message=excluded.message,"
            " delivered_at=excluded.delivered_at",
            (
                str(target_id),
                str(integration or ""),
                item["dedup_key"],
                status,
                item["external_id"],
                item["message"],
                item["delivered_at"] or now_ts,
            ),
        )
        recorded += 1
    conn.commit()
    return {"recorded": recorded, "ok": ok_count, "failed": failed_count}


def list_deliveries(
    conn: sqlite3.Connection,
    target_id: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """查询投递日志（可按目标 / 状态过滤，按最新优先）。"""
    clauses: List[str] = []
    args: List[Any] = []
    if target_id:
        clauses.append("target_id = ?")
        args.append(str(target_id))
    if status:
        clauses.append("status = ?")
        args.append(str(status).strip().lower())
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    bounded = max(1, min(int(limit or 100), 5000))
    rows = conn.execute(
        f"SELECT * FROM deliveries{where}"
        " ORDER BY delivered_at DESC, id DESC LIMIT ?",
        args + [bounded],
    ).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------- #
# 异常 / 核对
# --------------------------------------------------------------------------- #
def record_anomaly(
    conn: sqlite3.Connection,
    kind: str,
    severity: str = "info",
    message: str = "",
    dedup_key: str = "",
    source: str = "",
    account: str = "",
    period: str = "",
    expense_id: Optional[int] = None,
    payload: Optional[Dict[str, Any]] = None,
) -> int:
    conn.execute(
        "INSERT INTO anomalies (expense_id, dedup_key, source, account, period, kind,"
        " severity, message, payload, detected_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            expense_id, dedup_key, source, account, period, kind, severity, message,
            json.dumps(payload or {}, ensure_ascii=False), now(),
        ),
    )
    conn.commit()
    return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])


def record_reconciliation(
    conn: sqlite3.Connection,
    source: str,
    account: str,
    period: str,
    granularity: str,
    total_amount_base: float,
    detail_amount_base: float,
    status: str,
    message: str = "",
    diff_ratio: Optional[float] = None,
) -> int:
    conn.execute(
        "INSERT INTO reconciliations (source, account, period, granularity,"
        " total_amount_base, detail_amount_base, diff, diff_ratio, status, message, checked_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(source, account, period, granularity) DO UPDATE SET"
        " total_amount_base=excluded.total_amount_base,"
        " detail_amount_base=excluded.detail_amount_base, diff=excluded.diff,"
        " diff_ratio=excluded.diff_ratio, status=excluded.status,"
        " message=excluded.message, checked_at=excluded.checked_at",
        (
            source, account, period, granularity, total_amount_base, detail_amount_base,
            round(total_amount_base - detail_amount_base, 6), diff_ratio, status, message, now(),
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id FROM reconciliations WHERE source=? AND account=? AND period=? AND granularity=?",
        (source, account, period, granularity),
    ).fetchone()
    return int(row["id"]) if row else 0


def list_reconciliations(conn: sqlite3.Connection, limit: int = 200) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM reconciliations ORDER BY checked_at DESC, id DESC LIMIT ?", (int(limit),)
    ).fetchall()
    return [dict(r) for r in rows]


def list_anomalies(
    conn: sqlite3.Connection, limit: int = 200, kind: str = ""
) -> List[Dict[str, Any]]:
    sql = "SELECT * FROM anomalies"
    args: List[Any] = []
    if kind:
        sql += " WHERE kind=?"
        args.append(kind)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


# --------------------------------------------------------------------------- #
# 旧库迁移（bailian_cost 时代的老表 cost_records）
# --------------------------------------------------------------------------- #
LEGACY_COLUMNS = [
    "source", "account", "date", "granularity", "dimension", "group_key",
    "group_name", "amount", "pretax_amount", "tax_amount", "currency",
]


def has_legacy_table(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='cost_records'"
    ).fetchone()
    return row is not None


def migrate_legacy(
    conn: sqlite3.Connection,
    base_currency: str = "CNY",
    fx_rates: Optional[Dict[str, float]] = None,
) -> Dict[str, int]:
    """把老的 ``cost_records`` 表迁到新的 ``expenses`` 表。

    老表的 ``dimension='TOTAL'`` 行 -> 新表的 ``record_type='total'``，
    其它 -> ``record_type='detail'``；``date`` 拆成 ``occurred_at`` 与 ``period``。
    老表没有交易编号，去重键按业务字段哈希生成。

    金额会按 ``base_currency`` 折算：``amount_base = amount × exchange_rate``，
    汇率取自 ``fx_rates``（没给就用内置静态表）。**必须折算**——
    否则老库里 USD 和 CNY 的行会以 1:1 的比例混在一起求和。
    """
    from ..normalization.currency import convert

    if not has_legacy_table(conn):
        return {"migrated": 0}
    init_db(conn)  # 目标表可能还不存在（比如从老库直接迁）
    rows = conn.execute("SELECT * FROM cost_records").fetchall()
    expenses: List[Expense] = []
    for r in rows:
        keys = set(r.keys())
        if not {"date", "amount"}.issubset(keys):
            continue
        period = str(r["date"] or "")
        gran = str(r["granularity"] or "DAY")
        amount = float(r["amount"] or 0)
        currency = str(r["currency"] or "CNY")
        rtype = "total" if str(r["dimension"] or "") == "TOTAL" else "detail"
        item = str(r["group_name"] or r["group_key"] or "")
        dims = {"LEGACY_DIMENSION": str(r["dimension"] or "")}
        if r["group_key"]:
            dims["LEGACY_GROUP_KEY"] = str(r["group_key"])

        # 折算到基准币；不支持的币种按 1:1 兜底并留下标记
        flags = ["migrated_from_legacy"]
        try:
            amount_base, rate = convert(amount, currency, base_currency, fx_rates)
        except Exception:
            amount_base, rate = amount, 1.0
            flags.append("fx_conversion_failed")

        source = str(r["source"] or "")
        source = LEGACY_SOURCE_ALIASES.get(source, source)
        exp = Expense(
            transaction_id="",
            source=source,
            vendor="aliyun_bailian",
            account=str(r["account"] or ""),
            occurred_at=f"{period}T00:00:00Z" if len(period) >= 10 else period,
            period=period,
            granularity=gran,
            record_type=rtype,
            amount=amount,
            currency=currency,
            amount_base=amount_base,
            base_currency=base_currency,
            exchange_rate=rate,
            tax_amount=r["tax_amount"],
            pretax_amount=r["pretax_amount"],
            fee_type="unknown",
            category="other",
            item=item,
            dimensions=dims,
            flags=flags,
            raw={},
        )
        from ..core.models import compute_dedup_key

        exp.dedup_key = compute_dedup_key(exp)
        expenses.append(exp)
    stats = upsert_expenses(conn, expenses)
    stats["migrated"] = len(expenses)
    return stats


__all__ = [
    "SCHEMA",
    "EXPENSE_COLUMNS",
    "USAGE_FACT_COLUMNS",
    "BALANCE_SNAPSHOT_COLUMNS",
    "connect",
    "init_db",
    "open_db",
    "upsert_expenses",
    "upsert_usage_facts",
    "upsert_balance_snapshots",
    "supersede_snapshot_rows",
    "fetch_active_expenses_for_buckets",
    "log_run",
    "update_run",
    "finish_run",
    "last_collect_at",
    "count_expenses",
    "distinct_values",
    "fetch_expenses",
    "fetch_expense_rows",
    "sum_amount_base",
    "record_archive",
    "list_archives",
    "delivered_keys",
    "record_deliveries",
    "list_deliveries",
    "record_anomaly",
    "list_anomalies",
    "record_reconciliation",
    "list_reconciliations",
    "has_legacy_table",
    "migrate_legacy",
    "now",
]
