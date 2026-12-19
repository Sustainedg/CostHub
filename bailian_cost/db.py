# -*- coding: utf-8 -*-
"""SQLite 存储层：建表、幂等写入、基础查询。

为什么用 SQLite：
  - 零依赖、单机文件，方便作为「集中收集」的本地 SSOT；
  - 天然支持 upsert（出账延迟/退款导致的金额修正可以覆盖而不是重复记账）；
  - 后续要换 PostgreSQL/MySQL 只需替换本模块的 SQL（保持函数签名不变）。
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .models import CostRecord

SCHEMA = """
CREATE TABLE IF NOT EXISTS cost_records (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source        TEXT NOT NULL,          -- 数据来源，如 modelstudio
    account       TEXT NOT NULL,          -- 账号
    date          TEXT NOT NULL,          -- DAY: YYYY-MM-DD；MONTH: 当月 1 号
    granularity   TEXT NOT NULL,          -- DAY | MONTH
    dimension     TEXT NOT NULL,          -- 分组维度
    group_key     TEXT NOT NULL,
    group_name    TEXT,
    amount        REAL,
    pretax_amount REAL,
    tax_amount    REAL,
    currency      TEXT,
    bill_month    TEXT,
    attrs         TEXT,                   -- JSON
    ingested_at   TEXT,
    UNIQUE (source, account, date, granularity, dimension, group_key)
);

CREATE INDEX IF NOT EXISTS idx_records_date     ON cost_records (date);
CREATE INDEX IF NOT EXISTS idx_records_account  ON cost_records (account);
CREATE INDEX IF NOT EXISTS idx_records_dim      ON cost_records (dimension);
CREATE INDEX IF NOT EXISTS idx_records_gran     ON cost_records (granularity);

-- 采集任务日志：记录每次采集的范围/条数/结果，便于运维排查
CREATE TABLE IF NOT EXISTS collect_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT,
    finished_at TEXT,
    collector   TEXT,
    account     TEXT,
    start_date  TEXT,
    end_date    TEXT,
    granularity TEXT,
    dimension   TEXT,
    status      TEXT,        -- ok | failed
    records     INTEGER DEFAULT 0,
    message     TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_time ON collect_runs (started_at);
"""


def connect(db_path: str) -> sqlite3.Connection:
    """打开（必要时创建）数据库并初始化表结构。"""
    if db_path != ":memory:":
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    init_db(conn)
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def upsert_records(conn: sqlite3.Connection, records: Iterable[CostRecord]) -> int:
    """幂等写入：同一 (source, account, date, granularity, dimension, group_key) 覆盖更新。

    返回写入（新增或更新）的条数。
    """
    rows = []
    for r in records:
        if not r.ingested_at:
            r.ingested_at = _now()
        rows.append(r.to_row())
    if not rows:
        return 0
    sql = """
    INSERT INTO cost_records
        (source, account, date, granularity, dimension, group_key, group_name,
         amount, pretax_amount, tax_amount, currency, bill_month, attrs, ingested_at)
    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    ON CONFLICT (source, account, date, granularity, dimension, group_key)
    DO UPDATE SET
        group_name    = excluded.group_name,
        amount        = excluded.amount,
        pretax_amount = excluded.pretax_amount,
        tax_amount    = excluded.tax_amount,
        currency      = excluded.currency,
        bill_month    = excluded.bill_month,
        attrs         = excluded.attrs,
        ingested_at   = excluded.ingested_at
    """
    conn.executemany(sql, rows)
    conn.commit()
    return len(rows)


def log_run(
    conn: sqlite3.Connection,
    collector: str,
    account: str,
    start_date: str,
    end_date: str,
    granularity: str,
    dimension: str,
    status: str,
    records: int = 0,
    message: str = "",
) -> None:
    conn.execute(
        """INSERT INTO collect_runs
           (started_at, finished_at, collector, account, start_date, end_date,
            granularity, dimension, status, records, message)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (_now(), _now(), collector, account, start_date, end_date,
         granularity, dimension, status, records, message[:2000]),
    )
    conn.commit()


def count_records(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) AS c FROM cost_records").fetchone()["c"]


def last_collect_at(conn: sqlite3.Connection) -> Optional[str]:
    row = conn.execute(
        "SELECT MAX(finished_at) AS t FROM collect_runs WHERE status='ok'"
    ).fetchone()
    return row["t"] if row else None


def distinct_values(conn: sqlite3.Connection, column: str) -> List[str]:
    """取某列去重值（白名单列名，防注入）。"""
    allowed = {"account", "dimension", "source", "granularity", "currency"}
    if column not in allowed:
        raise ValueError(f"不支持的列: {column}")
    rows = conn.execute(
        f"SELECT DISTINCT {column} AS v FROM cost_records WHERE {column} <> '' ORDER BY v"
    ).fetchall()
    return [r["v"] for r in rows]


def fetch_records(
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
) -> Tuple[int, List[CostRecord]]:
    """分页查询明细。start/end 形如 YYYY-MM-DD。"""
    where: List[str] = []
    params: List[Any] = []
    if start:
        where.append("date >= ?")
        params.append(start)
    if end:
        where.append("date <= ?")
        params.append(end)
    for col, val in (("account", account), ("dimension", dimension),
                     ("group_key", group_key), ("source", source),
                     ("granularity", granularity)):
        if val:
            where.append(f"{col} = ?")
            params.append(val)
    clause = (" WHERE " + " AND ".join(where)) if where else ""

    total = conn.execute(
        f"SELECT COUNT(*) AS c FROM cost_records{clause}", params
    ).fetchone()["c"]

    order = {
        "date": "date DESC, dimension, group_key",
        "amount": "amount DESC, date DESC",
        "account": "account, date DESC",
    }.get(sort, "date DESC, dimension, group_key")
    rows = conn.execute(
        f"SELECT * FROM cost_records{clause} ORDER BY {order} LIMIT ? OFFSET ?",
        params + [max(0, limit), max(0, offset)],
    ).fetchall()
    return total, [CostRecord.from_row(r) for r in rows]


def query_rows(
    conn: sqlite3.Connection,
    sql: str,
    params: Iterable[Any] = (),
) -> List[sqlite3.Row]:
    return conn.execute(sql, list(params)).fetchall()
