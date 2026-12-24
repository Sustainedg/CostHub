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
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..core.errors import HubError
from ..core.models import Expense, compute_dedup_key

#: 老 ``cost_records`` 表里的来源名归一（老版本把百炼连接器名写成 modelstudio）。
#: 只用于 ``migrate`` 命令把老表搬进 ``expenses``。
LEGACY_SOURCE_ALIASES: Dict[str, str] = {
    "modelstudio": "aliyun_bailian",
}

# --------------------------------------------------------------------------- #
# 表结构
# --------------------------------------------------------------------------- #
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
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    connector    TEXT NOT NULL,
    account      TEXT NOT NULL DEFAULT '',
    start_date   TEXT NOT NULL DEFAULT '',
    end_date     TEXT NOT NULL DEFAULT '',
    granularity  TEXT NOT NULL DEFAULT 'DAY',
    status       TEXT NOT NULL DEFAULT 'ok',
    message      TEXT NOT NULL DEFAULT '',
    inserted     INTEGER NOT NULL DEFAULT 0,
    updated      INTEGER NOT NULL DEFAULT 0,
    skipped      INTEGER NOT NULL DEFAULT 0,
    duration_ms  INTEGER NOT NULL DEFAULT 0,
    started_at   TEXT NOT NULL DEFAULT '',
    finished_at  TEXT NOT NULL DEFAULT ''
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

EXPENSE_COLUMNS = [
    "transaction_id", "source", "vendor", "account", "occurred_at", "period",
    "granularity", "record_type", "amount", "currency", "amount_base",
    "base_currency", "exchange_rate", "tax_amount", "pretax_amount",
    "fee_type", "category", "item", "quantity", "unit", "dimensions",
    "dedup_key", "flags", "raw", "ingested_at", "updated_at",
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


#: 既有表的新增列迁移清单：``{表名: {列名: ALTER 语句}}``。
#: SCHEMA 里的索引会引用这些列，所以必须**先补列再执行 SCHEMA**，
#: 否则旧库会报 ``no such column``。只增列、不改既有列，重复执行安全。
COLUMN_UPGRADES: Dict[str, Dict[str, str]] = {
    "bill_archives": {
        "granularity": (
            "ALTER TABLE bill_archives ADD COLUMN"
            " granularity TEXT NOT NULL DEFAULT ''"
        ),
    },
}


def init_db(conn: sqlite3.Connection) -> sqlite3.Connection:
    """建表（幂等，可重复调用）。

    顺序固定为「补旧库缺列 → 建表与索引 → 校正索引定义」：表结构用
    ``CREATE TABLE IF NOT EXISTS`` 声明，打开已有库时不会改动数据。
    """
    _apply_column_upgrades(conn)
    conn.executescript(SCHEMA)
    _ensure_archive_index(conn)
    conn.commit()
    return conn


def _apply_column_upgrades(conn: sqlite3.Connection) -> None:
    """给已有库补齐新增列。

    表名、列名与 DDL 全部来自模块常量 :data:`COLUMN_UPGRADES`，不接受外部输入；
    表还不存在时跳过（由之后的 ``SCHEMA`` 直接建出完整结构）。
    """
    for table, columns in COLUMN_UPGRADES.items():
        exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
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
    """保证归档唯一索引包含 ``granularity``。

    旧库上 ``CREATE UNIQUE INDEX IF NOT EXISTS`` 不会替换已有索引，
    这里检查索引定义，缺 ``granularity`` 时重建（旧行该列统一为空字符串，
    原索引已保证唯一，重建不会冲突）。
    """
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
        "flags=excluded.flags, raw=excluded.raw, updated_at=excluded.updated_at"
    )

    for exp in expenses:
        values = list(exp.to_row())          # 25 列，含 ingested_at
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
) -> int:
    """写一条采集批次日志，返回 run id。"""
    cur = conn.execute(
        "INSERT INTO collect_runs (connector, account, start_date, end_date, granularity,"
        " status, message, inserted, updated, skipped, duration_ms, started_at, finished_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            connector, account, start_date, end_date, granularity, status, message,
            inserted, updated, skipped, duration_ms,
            started_at or now(), now(),
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def last_collect_at(conn: sqlite3.Connection, connector: str = "", account: str = "") -> Optional[str]:
    sql = "SELECT finished_at FROM collect_runs WHERE status='ok'"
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
            "SELECT COUNT(*) c FROM expenses WHERE record_type=?", (record_type,)
        ).fetchone()
    else:
        row = conn.execute("SELECT COUNT(*) c FROM expenses").fetchone()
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
        f"SELECT DISTINCT {column} v FROM expenses WHERE {column} != '' ORDER BY v"
    ).fetchall()
    return [r["v"] for r in rows]


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #
def _where(filters: Optional[Dict[str, Any]]) -> Tuple[str, List[Any]]:
    filters = filters or {}
    clauses: List[str] = []
    args: List[Any] = []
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
    "connect",
    "init_db",
    "open_db",
    "upsert_expenses",
    "log_run",
    "last_collect_at",
    "count_expenses",
    "distinct_values",
    "fetch_expenses",
    "fetch_expense_rows",
    "sum_amount_base",
    "record_archive",
    "list_archives",
    "record_anomaly",
    "list_anomalies",
    "record_reconciliation",
    "list_reconciliations",
    "has_legacy_table",
    "migrate_legacy",
    "now",
]
