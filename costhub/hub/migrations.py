# -*- coding: utf-8 -*-
"""第三层 · 数据库结构版本管理与迁移。

所有表结构初始化与升级都集中在这里：

  * ``schema_version`` 记录已应用的迁移版本；
  * :data:`MIGRATIONS` 是按版本升序排列的迁移列表；
  * :func:`apply_migrations` 幂等执行未应用的迁移，返回当前结构版本。

v1 负责当前基础结构（费用、采集日志、归档、对账、异常、认证）以及旧库缺列 /
旧归档唯一索引的补齐。后续新增结构以 v2、v3 追加到 :data:`MIGRATIONS`，
不在 ``db.py`` 里另写一套迁移逻辑：

  * v2：Phase 2 的事实分表与费用主表快照列；
  * v3：Phase 4 的下游目标投递幂等账本（``deliveries``）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Callable, Dict, List, Tuple


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


#: 当前基础表结构（v1）。
SCHEMA = """
-- 费用主表（第三层的核心表）
CREATE TABLE IF NOT EXISTS expenses (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    transaction_id TEXT    NOT NULL,
    source         TEXT    NOT NULL,
    vendor         TEXT    NOT NULL,
    account        TEXT    NOT NULL DEFAULT '',
    occurred_at    TEXT    NOT NULL,
    period         TEXT    NOT NULL,
    granularity    TEXT    NOT NULL DEFAULT 'DAY',
    record_type    TEXT    NOT NULL DEFAULT 'detail',
    amount         REAL    NOT NULL DEFAULT 0,
    currency       TEXT    NOT NULL DEFAULT 'CNY',
    amount_base    REAL    NOT NULL DEFAULT 0,
    base_currency  TEXT    NOT NULL DEFAULT 'CNY',
    exchange_rate  REAL    NOT NULL DEFAULT 1,
    tax_amount     REAL,
    pretax_amount  REAL,
    fee_type       TEXT    NOT NULL DEFAULT 'unknown',
    category       TEXT    NOT NULL DEFAULT 'other',
    item           TEXT    NOT NULL DEFAULT '',
    quantity       REAL,
    unit           TEXT,
    dimensions     TEXT    NOT NULL DEFAULT '{}',
    dedup_key      TEXT    NOT NULL UNIQUE,
    flags          TEXT    NOT NULL DEFAULT '[]',
    raw            TEXT    NOT NULL DEFAULT '{}',
    ingested_at    TEXT    NOT NULL DEFAULT '',
    updated_at     TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_expenses_period   ON expenses(period);
CREATE INDEX IF NOT EXISTS idx_expenses_vendor   ON expenses(vendor);
CREATE INDEX IF NOT EXISTS idx_expenses_account  ON expenses(account);
CREATE INDEX IF NOT EXISTS idx_expenses_source   ON expenses(source);
CREATE INDEX IF NOT EXISTS idx_expenses_category ON expenses(category);
CREATE INDEX IF NOT EXISTS idx_expenses_rtype    ON expenses(record_type);
CREATE INDEX IF NOT EXISTS idx_expenses_txn      ON expenses(transaction_id);

-- 采集批次日志
CREATE TABLE IF NOT EXISTS collect_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    connector      TEXT NOT NULL,
    source_id      TEXT NOT NULL DEFAULT '',
    feed           TEXT NOT NULL DEFAULT '',
    account        TEXT NOT NULL DEFAULT '',
    start_date     TEXT NOT NULL DEFAULT '',
    end_date       TEXT NOT NULL DEFAULT '',
    granularity    TEXT NOT NULL DEFAULT 'DAY',
    status         TEXT NOT NULL DEFAULT 'ok',
    message        TEXT NOT NULL DEFAULT '',
    error          TEXT NOT NULL DEFAULT '',
    warnings_count INTEGER NOT NULL DEFAULT 0,
    inserted       INTEGER NOT NULL DEFAULT 0,
    updated        INTEGER NOT NULL DEFAULT 0,
    skipped        INTEGER NOT NULL DEFAULT 0,
    duration_ms    INTEGER NOT NULL DEFAULT 0,
    started_at     TEXT NOT NULL DEFAULT '',
    finished_at    TEXT NOT NULL DEFAULT ''
);

-- 账单归档（原始账单留档）
CREATE TABLE IF NOT EXISTS bill_archives (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source        TEXT NOT NULL,
    account       TEXT NOT NULL DEFAULT '',
    period        TEXT NOT NULL DEFAULT '',
    granularity   TEXT NOT NULL DEFAULT '',
    kind          TEXT NOT NULL DEFAULT 'raw',
    file_path     TEXT NOT NULL,
    sha256        TEXT NOT NULL DEFAULT '',
    record_count  INTEGER NOT NULL DEFAULT 0,
    amount_base   REAL,
    currency      TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL DEFAULT ''
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_archive_key
    ON bill_archives(source, account, period, granularity, kind);

-- 异常检测结果
CREATE TABLE IF NOT EXISTS anomalies (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    expense_id   INTEGER,
    dedup_key    TEXT NOT NULL DEFAULT '',
    source       TEXT NOT NULL DEFAULT '',
    account      TEXT NOT NULL DEFAULT '',
    period       TEXT NOT NULL DEFAULT '',
    kind         TEXT NOT NULL,
    severity     TEXT NOT NULL DEFAULT 'info',
    message      TEXT NOT NULL DEFAULT '',
    payload      TEXT NOT NULL DEFAULT '{}',
    detected_at  TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_anomaly_kind ON anomalies(kind);

-- 核对（对账）结果
CREATE TABLE IF NOT EXISTS reconciliations (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    source             TEXT NOT NULL,
    account            TEXT NOT NULL DEFAULT '',
    period             TEXT NOT NULL,
    granularity        TEXT NOT NULL DEFAULT 'DAY',
    total_amount_base  REAL NOT NULL DEFAULT 0,
    detail_amount_base REAL NOT NULL DEFAULT 0,
    diff               REAL NOT NULL DEFAULT 0,
    diff_ratio         REAL,
    status             TEXT NOT NULL DEFAULT 'ok',
    message            TEXT NOT NULL DEFAULT '',
    checked_at         TEXT NOT NULL DEFAULT ''
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_reconcile_key
    ON reconciliations(source, account, period, granularity);

-- 管理员账户（首次部署需初始化创建）与会话
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    username    TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    password_salt TEXT NOT NULL,
    role        TEXT NOT NULL DEFAULT 'admin',
    created_at  TEXT,
    updated_at  TEXT,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash  TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    created_at  TEXT,
    expires_at  TEXT,
    user_agent  TEXT,
    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_sessions_user ON auth_sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_exp  ON auth_sessions(expires_at);
"""

#: 既有表的新增列迁移清单：``{表名: {列名: ALTER 语句}}``。
#: 必须在执行 :data:`SCHEMA` 的索引语句之前补列，重复执行安全。
COLUMN_UPGRADES: Dict[str, Dict[str, str]] = {
    "bill_archives": {
        "granularity": (
            "ALTER TABLE bill_archives ADD COLUMN"
            " granularity TEXT NOT NULL DEFAULT ''"
        ),
    },
    "collect_runs": {
        "source_id": (
            "ALTER TABLE collect_runs ADD COLUMN"
            " source_id TEXT NOT NULL DEFAULT ''"
        ),
        "feed": (
            "ALTER TABLE collect_runs ADD COLUMN"
            " feed TEXT NOT NULL DEFAULT ''"
        ),
        "warnings_count": (
            "ALTER TABLE collect_runs ADD COLUMN"
            " warnings_count INTEGER NOT NULL DEFAULT 0"
        ),
        "error": (
            "ALTER TABLE collect_runs ADD COLUMN"
            " error TEXT NOT NULL DEFAULT ''"
        ),
    },
}


def _apply_column_upgrades(conn: sqlite3.Connection) -> None:
    """给已有库补齐新增列；表还不存在时跳过。"""
    for table, columns in COLUMN_UPGRADES.items():
        exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        if exists is None:
            continue
        existing = {
            str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")
        }
        for name, ddl in columns.items():
            if name not in existing:
                conn.execute(ddl)


def _ensure_archive_index(conn: sqlite3.Connection) -> None:
    """保证归档唯一索引包含 ``granularity``（旧索引需重建）。"""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_archive_key'"
    ).fetchone()
    if row is not None and "granularity" in str(row[0] or ""):
        return
    conn.execute("DROP INDEX IF EXISTS idx_archive_key")
    conn.execute(
        "CREATE UNIQUE INDEX idx_archive_key"
        " ON bill_archives(source, account, period, granularity, kind)"
    )


def _migrate_v1(conn: sqlite3.Connection) -> None:
    """v1：基础表结构 + 旧库缺列 / 归档索引补齐。"""
    _apply_column_upgrades(conn)
    conn.executescript(SCHEMA)
    _ensure_archive_index(conn)


#: Phase 2：事实类型分表（用量 / 余额），与费用主表解耦。
FACT_TABLES = """
CREATE TABLE IF NOT EXISTS usage_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL,
    source TEXT NOT NULL,
    vendor TEXT NOT NULL,
    account TEXT NOT NULL DEFAULT '',
    occurred_at TEXT NOT NULL,
    period TEXT NOT NULL,
    granularity TEXT NOT NULL DEFAULT 'DAY',
    metric TEXT NOT NULL DEFAULT 'usage',
    item TEXT NOT NULL DEFAULT '',
    quantity REAL,
    unit TEXT NOT NULL DEFAULT '',
    dimensions TEXT NOT NULL DEFAULT '{}',
    attributes TEXT NOT NULL DEFAULT '{}',
    dedup_key TEXT NOT NULL UNIQUE,
    raw TEXT NOT NULL DEFAULT '{}',
    ingested_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS balance_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL,
    source TEXT NOT NULL,
    vendor TEXT NOT NULL,
    account TEXT NOT NULL DEFAULT '',
    as_of TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'CNY',
    balance REAL NOT NULL DEFAULT 0,
    dedup_key TEXT NOT NULL UNIQUE,
    raw TEXT NOT NULL DEFAULT '{}',
    ingested_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_usage_source_period
    ON usage_facts(source_id, period, granularity);
CREATE INDEX IF NOT EXISTS idx_balance_source_asof
    ON balance_snapshots(source_id, as_of);
"""

#: Phase 2：费用主表新增的接入点 / 属性 / 快照账本列。
EXPENSE_V2_COLUMNS: Dict[str, str] = {
    "source_id": "ALTER TABLE expenses ADD COLUMN source_id TEXT NOT NULL DEFAULT ''",
    "attributes": "ALTER TABLE expenses ADD COLUMN attributes TEXT NOT NULL DEFAULT '{}'",
    "ledger_status": (
        "ALTER TABLE expenses ADD COLUMN ledger_status TEXT NOT NULL DEFAULT 'active'"
    ),
    "first_run_id": "ALTER TABLE expenses ADD COLUMN first_run_id INTEGER",
    "last_run_id": "ALTER TABLE expenses ADD COLUMN last_run_id INTEGER",
}


def _migrate_v2(conn: sqlite3.Connection) -> None:
    """v2：事实类型分表 + 费用主表的接入点 / 属性 / 快照账本列。

    幂等：列用 ``PRAGMA`` 判断后再 ``ALTER``，表与索引用 ``IF NOT EXISTS``，
    因此空库初始化、v1 旧库升级与重复执行都安全。
    """
    exists = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='expenses'"
    ).fetchone()
    if exists is not None:
        existing = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(expenses)")
        }
        for name, ddl in EXPENSE_V2_COLUMNS.items():
            if name not in existing:
                conn.execute(ddl)
    conn.executescript(FACT_TABLES)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_expenses_source_status"
        " ON expenses(source_id, ledger_status, granularity, period)"
    )


#: Phase 4：下游财务目标的投递幂等账本。
DELIVERIES_TABLES = """
CREATE TABLE IF NOT EXISTS deliveries (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id     TEXT NOT NULL,
    integration   TEXT NOT NULL,
    dedup_key     TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'ok',
    external_id   TEXT NOT NULL DEFAULT '',
    message       TEXT NOT NULL DEFAULT '',
    delivered_at  TEXT NOT NULL DEFAULT ''
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_deliveries_target_key
    ON deliveries(target_id, dedup_key);
CREATE INDEX IF NOT EXISTS idx_deliveries_target_status
    ON deliveries(target_id, status, delivered_at);
"""


def _migrate_v3(conn: sqlite3.Connection) -> None:
    """v3：多目标投递幂等账本（按 ``target_id`` 隔离）。

    表与索引全部用 ``IF NOT EXISTS``，空库初始化、v2 旧库升级和重复迁移都幂等。
    """
    conn.executescript(DELIVERIES_TABLES)


#: 有序迁移列表：``(版本, 说明, 迁移函数)``。版本必须单调递增。
MIGRATIONS: List[Tuple[int, str, Callable[[sqlite3.Connection], None]]] = [
    (
        1,
        "基础表结构（费用、采集日志、账单归档、对账、异常、认证）",
        _migrate_v1,
    ),
    (
        2,
        "多厂商事实类型分表（usage_facts / balance_snapshots）与接入点、快照账本列",
        _migrate_v2,
    ),
    (
        3,
        "下游多目标投递幂等账本（deliveries）",
        _migrate_v3,
    ),
]


def current_version(conn: sqlite3.Connection) -> int:
    """读取库中已应用的最高结构版本（没有版本表时返回 0）。"""
    exists = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
    ).fetchone()
    if exists is None:
        return 0
    row = conn.execute(
        "SELECT COALESCE(MAX(version), 0) FROM schema_version"
    ).fetchone()
    return int(row[0] or 0) if row else 0


def apply_migrations(conn: sqlite3.Connection) -> int:
    """幂等应用所有未执行的迁移，返回当前结构版本号。

    已有库没有 ``schema_version`` 表时会按顺序执行迁移：v1 的 SQL 均为
    ``CREATE TABLE/INDEX IF NOT EXISTS``，且先补旧库缺列，因此可安全重复打开。
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        " version INTEGER PRIMARY KEY,"
        " description TEXT,"
        " applied_at TEXT"
        ")"
    )
    applied = {
        int(row[0])
        for row in conn.execute("SELECT version FROM schema_version").fetchall()
    }
    version_now = 0
    for version, description, migrate in MIGRATIONS:
        version_now = max(version_now, int(version))
        if int(version) in applied:
            continue
        migrate(conn)
        conn.execute(
            "INSERT OR REPLACE INTO schema_version"
            " (version, description, applied_at) VALUES (?,?,?)",
            (int(version), str(description), _now()),
        )
        conn.commit()
    conn.commit()
    latest = max(version_now, current_version(conn))
    return int(latest)


__all__ = [
    "SCHEMA",
    "COLUMN_UPGRADES",
    "FACT_TABLES",
    "EXPENSE_V2_COLUMNS",
    "DELIVERIES_TABLES",
    "MIGRATIONS",
    "apply_migrations",
    "current_version",
]
