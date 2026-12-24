# -*- coding: utf-8 -*-
"""第三层 · 费用管理中心（Expense Hub）的编排入口。

这一层把四层串起来::

    连接器(L1) ──RawRecord──> 标准化(L2) ──Expense──> 费用管理中心(L3)
                                                      ├─ 去重
                                                      ├─ 核对
                                                      ├─ 异常检测
                                                      ├─ 费用分类
                                                      ├─ 落库
                                                      └─ 账单归档

关键约定：
  * 采集是**幂等**的。同一个 ``dedup_key`` 重复采集只会更新，不会重复计费；
  * 汇总口径统一走 ``amount_base``（基准币），绝不跨币种直接相加；
  * DAY 与 MONTH 是两套独立数据，任何汇总都不会把它们混在一起。
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..core.errors import HubError
from ..core.models import (
    KEY_DETAIL_DIMENSION,
    LEGACY_DETAIL_DIMENSIONS,
    Expense,
    RawRecord,
    normalize_dimensions,
)
from ..core.redact import redact_text
from ..connectors import create_connector
from ..normalization.pipeline import Normalizer
from ..normalization.rules import NormalizationRules
from .anomaly import detect as detect_anomalies
from .archive import (
    KIND_NORMALIZED,
    KIND_RAW,
    archive_expenses,
    archive_raw_records,
)
from .classify import classify_all
from .db import (
    count_expenses,
    delete_expenses_by_dimension_keys,
    list_anomalies,
    list_archives,
    list_reconciliations,
    log_run,
    open_db,
    record_anomaly,
    record_reconciliation,
    upsert_expenses,
)
from .dedup import dedup_expenses
from .query import by_period as query_by_period
from .query import count_records as query_count_records
from .query import export_rows as query_export_rows
from .query import records as query_records
from .query import summary as query_summary
from .query import top_items as query_top_items
from .query import trend as query_trend
from .reconcile import reconcile as reconcile_expenses
from .reconcile import summarize as summarize_reconciliation


#: 核对 / 异常检测的默认阈值。配置项在 ``config.hub`` 下，缺省时用这里的值；
#: 集中成常量而不是散在调用点，改口径只需改一处。
DEFAULT_RECONCILE_TOLERANCE = 0.01
DEFAULT_RECONCILE_TOLERANCE_RATIO = 0.001
DEFAULT_SPIKE_MULTIPLIER = 5.0
DEFAULT_SPIKE_MIN_SAMPLES = 5


# --------------------------------------------------------------------------- #
# 采集结果
# --------------------------------------------------------------------------- #
class CollectResult:
    """一次采集的完整结果。

    ``warnings`` 收集所有被跳过/降级处理的行定位说明（连接器解析层 + 标准化层），
    ``errors`` 收集不致命但需要关注的流程错误（如归档失败）。
    """

    def __init__(self) -> None:
        self.connector: str = ""
        self.account: str = ""
        self.start: str = ""
        self.end: str = ""
        self.granularity: str = "DAY"
        self.raw_count: int = 0
        self.expense_count: int = 0
        self.duplicates: int = 0
        self.classified: int = 0
        self.inserted: int = 0
        self.updated: int = 0
        self.skipped: int = 0
        self.anomalies: int = 0
        self.cleaned: int = 0
        self.reconciliations: int = 0
        self.reconcile_ok: int = 0
        self.reconcile_mismatch: int = 0
        self.reconcile_missing: int = 0
        self.archives: int = 0
        self.amount_base: float = 0.0
        self.base_currency: str = "CNY"
        self.duration_ms: int = 0
        self.errors: List[str] = []
        self.warnings: List[str] = []

    def to_dict(self) -> Dict[str, Any]:
        """转成普通字典（API / CLI 直接序列化输出）。"""
        return {
            "connector": self.connector,
            "account": self.account,
            "start": self.start,
            "end": self.end,
            "granularity": self.granularity,
            "raw_count": self.raw_count,
            "expense_count": self.expense_count,
            "duplicates": self.duplicates,
            "classified": self.classified,
            "inserted": self.inserted,
            "updated": self.updated,
            "skipped": self.skipped,
            "anomalies": self.anomalies,
            "cleaned": self.cleaned,
            "reconciliations": self.reconciliations,
            "reconcile_ok": self.reconcile_ok,
            "reconcile_mismatch": self.reconcile_mismatch,
            "reconcile_missing": self.reconcile_missing,
            "archives": self.archives,
            "amount_base": round(self.amount_base, 6),
            "base_currency": self.base_currency,
            "duration_ms": self.duration_ms,
            "errors": self.errors,
            "warnings": self.warnings,
        }


# --------------------------------------------------------------------------- #
# Hub
# --------------------------------------------------------------------------- #
class ExpenseHub:
    """费用管理中心。

    典型用法::

        hub = ExpenseHub(db_path="data/costhub.db", config=config_dict)
        result = hub.collect("aliyun_bailian", "prod", start="2026-04-01", end="2026-04-30")
        print(result.to_dict())
    """

    def __init__(
        self,
        db_path: str,
        config: Optional[Dict[str, Any]] = None,
        conn: Optional[sqlite3.Connection] = None,
    ):
        self.db_path = db_path
        self.config = config or {}
        self.rules = NormalizationRules.from_config(self.config)
        self.normalizer = Normalizer(self.rules)
        hub_cfg = self.config.get("hub") or {}
        self.vendor_categories = dict(hub_cfg.get("vendor_categories") or {})
        # 核对 / 异常检测的阈值统一由 config.hub 透传，避免改配置却不生效。
        self.reconcile_tolerance = float(
            hub_cfg.get("reconcile_tolerance", DEFAULT_RECONCILE_TOLERANCE)
        )
        self.reconcile_tolerance_ratio = float(
            hub_cfg.get(
                "reconcile_tolerance_ratio", DEFAULT_RECONCILE_TOLERANCE_RATIO
            )
        )
        self.spike_multiplier = float(
            hub_cfg.get("spike_multiplier", DEFAULT_SPIKE_MULTIPLIER)
        )
        self.spike_min_samples = int(
            hub_cfg.get("spike_min_samples", DEFAULT_SPIKE_MIN_SAMPLES)
        )
        self.conn = conn or open_db(db_path)

    # ------------------------------------------------------------------ #
    def close(self) -> None:
        """关闭底层 SQLite 连接（重复调用安全，异常被吞掉）。"""
        try:
            self.conn.close()
        except Exception:
            pass

    def __enter__(self) -> "ExpenseHub":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # 采集
    # ------------------------------------------------------------------ #
    def collect(
        self,
        connector: Any,
        account: str = "",
        start: str = "",
        end: str = "",
        granularity: str = "DAY",
        dimensions: Optional[Iterable[str]] = None,
        options: Optional[Dict[str, Any]] = None,
        archive: bool = True,
        connector_options: Optional[Dict[str, Any]] = None,
    ) -> CollectResult:
        """跑一次完整的采集流水线。

        ``connector`` 可以是连接器名（字符串），也可以是已经实例化好的连接器对象。
        """
        t0 = time.time()
        result = CollectResult()
        result.start = start
        result.end = end
        result.granularity = (granularity or "DAY").upper()

        # ---- 1. 第一层：连接器 ---------------------------------------- #
        conn_obj = self._make_connector(connector, account, connector_options)
        result.connector = getattr(conn_obj, "name", str(connector))
        result.account = account or getattr(conn_obj, "account", "")

        try:
            raw_records = self._collect_raw(
                conn_obj, start, end, result.granularity, dimensions
            )
        except Exception as e:  # noqa: BLE001 - 采集失败要先留痕再原样上抛
            # 采集失败也要留痕：先写 error 批次，再把原异常抛给调用方。
            log_run(
                self.conn,
                connector=result.connector,
                account=result.account,
                start_date=start,
                end_date=end,
                granularity=result.granularity,
                status="error",
                message=redact_text(str(e)),
                duration_ms=int((time.time() - t0) * 1000),
            )
            raise
        raw_records = list(raw_records or [])
        result.raw_count = len(raw_records)
        try:
            used_dims = normalize_dimensions(
                conn_obj.requested_dimensions(dimensions) or []
            )
        except Exception:  # noqa: BLE001 - 假连接器可能没有该方法，不做清理
            used_dims = []

        # 连接器解析时跳过的坏行/降级项（可定位到原始行）
        conn_warnings = getattr(conn_obj, "warnings", None)
        if callable(conn_warnings):
            conn_warnings = conn_warnings()
        if conn_warnings:
            result.warnings.extend(str(w) for w in conn_warnings)

        # 连接器不知道账号是谁（也可能自己填了），统一在这里补齐
        for r in raw_records:
            if not r.account and result.account:
                r.account = result.account

        # ---- 2. 第二层：标准化 ---------------------------------------- #
        expenses = self.normalizer.normalize_many(raw_records, warnings=result.warnings)
        result.expense_count = len(expenses)
        result.base_currency = self.rules.base_currency

        # ---- 3. 第三层：去重 ------------------------------------------- #
        expenses, dropped = dedup_expenses(expenses)
        result.duplicates = len(dropped)

        if not expenses:
            log_run(
                self.conn,
                connector=result.connector,
                account=result.account,
                start_date=start,
                end_date=end,
                granularity=result.granularity,
                status="ok",
                message="没有采到任何记录",
                duration_ms=int((time.time() - t0) * 1000),
            )
            result.duration_ms = int((time.time() - t0) * 1000)
            return result

        # ---- 4. 第三层：费用分类 --------------------------------------- #
        classify_all(
            expenses, mark=True, vendor_categories=self.vendor_categories
        )
        result.classified = len(expenses)

        # ---- 5. 第三层：落库（幂等） ----------------------------------- #
        write = upsert_expenses(self.conn, expenses)
        result.inserted = write["inserted"]
        result.updated = write["updated"]
        result.skipped = write["skipped"]
        if KEY_DETAIL_DIMENSION in used_dims:
            result.cleaned = delete_expenses_by_dimension_keys(
                self.conn,
                LEGACY_DETAIL_DIMENSIONS,
                source=result.connector,
                account=result.account,
            )

        # ---- 6. 第三层：核对 ------------------------------------------- #
        recon = reconcile_expenses(
            expenses,
            tolerance=self.reconcile_tolerance,
            tolerance_ratio=self.reconcile_tolerance_ratio,
        )
        self._record_reconciliations(recon)
        recon_summary = summarize_reconciliation(recon)
        result.reconciliations = recon_summary["checked"]
        result.reconcile_ok = recon_summary["ok"]
        result.reconcile_mismatch = recon_summary["mismatch"]
        result.reconcile_missing = recon_summary["missing_total"]

        # ---- 7. 第三层：异常检测 --------------------------------------- #
        anomalies = detect_anomalies(
            expenses,
            spike_multiplier=self.spike_multiplier,
            spike_min_samples=self.spike_min_samples,
        )
        self._record_anomalies(anomalies)
        result.anomalies = len(anomalies)

        # ---- 8. 第三层：账单归档 --------------------------------------- #
        if archive:
            archive_dir = self.config.get("archive_dir") or "data/archive"
            try:
                archive_raw_records(
                    self.conn, raw_records, archive_dir,
                    source=result.connector, account=result.account,
                    kind=KIND_RAW,
                )
                archive_expenses(
                    self.conn, expenses, archive_dir,
                    source=result.connector, account=result.account,
                    kind=KIND_NORMALIZED,
                )
                result.archives = 1
            except OSError as e:
                result.errors.append(f"归档失败: {e}")

        # ---- 9. 金额合计（只算明细） ------------------------------------ #
        result.amount_base = sum(
            float(e.amount_base or 0) for e in expenses if e.record_type == "detail"
        )

        result.duration_ms = int((time.time() - t0) * 1000)
        log_run(
            self.conn,
            connector=result.connector,
            account=result.account,
            start_date=start,
            end_date=end,
            granularity=result.granularity,
            status="ok",
            message=f"新增 {result.inserted} / 更新 {result.updated}",
            inserted=result.inserted,
            updated=result.updated,
            skipped=result.skipped,
            duration_ms=result.duration_ms,
        )
        return result

    # ------------------------------------------------------------------ #
    def import_records(
        self,
        records: Iterable[RawRecord],
        source: str = "",
        account: str = "",
        archive: bool = True,
    ) -> CollectResult:
        """导入一批已经拿到的 RawRecord（离线文件、测试数据等）。

        走的是和 ``collect`` 完全一样的后半段流水线。
        """
        result = CollectResult()
        result.connector = source
        result.account = account
        raw_records = list(records or [])
        for r in raw_records:
            if not r.account and account:
                r.account = account
        result.raw_count = len(raw_records)

        expenses = self.normalizer.normalize_many(raw_records, warnings=result.warnings)
        result.expense_count = len(expenses)
        expenses, dropped = dedup_expenses(expenses)
        result.duplicates = len(dropped)
        if not expenses:
            return result

        classify_all(
            expenses, mark=True, vendor_categories=self.vendor_categories
        )
        write = upsert_expenses(self.conn, expenses)
        result.inserted = write["inserted"]
        result.updated = write["updated"]
        result.skipped = write["skipped"]

        recon = reconcile_expenses(
            expenses,
            tolerance=self.reconcile_tolerance,
            tolerance_ratio=self.reconcile_tolerance_ratio,
        )
        self._record_reconciliations(recon)
        result.reconciliations = len(recon)
        s = summarize_reconciliation(recon)
        result.reconcile_ok = s["ok"]
        result.reconcile_mismatch = s["mismatch"]
        result.reconcile_missing = s["missing_total"]

        anomalies = detect_anomalies(
            expenses,
            spike_multiplier=self.spike_multiplier,
            spike_min_samples=self.spike_min_samples,
        )
        self._record_anomalies(anomalies)
        result.anomalies = len(anomalies)

        if archive:
            archive_dir = self.config.get("archive_dir") or "data/archive"
            try:
                # 与 collect 保持同一套归档口径：原始记录 + 标准化记录都归档
                archive_raw_records(
                    self.conn, raw_records, archive_dir,
                    source=source, account=account, kind=KIND_RAW,
                )
                archive_expenses(
                    self.conn, expenses, archive_dir,
                    source=source, account=account, kind=KIND_NORMALIZED,
                )
                result.archives = 1
            except OSError as e:
                result.errors.append(f"归档失败: {e}")

        result.amount_base = sum(
            float(e.amount_base or 0) for e in expenses if e.record_type == "detail"
        )
        result.base_currency = self.rules.base_currency
        return result

    # ------------------------------------------------------------------ #
    # 查询
    # ------------------------------------------------------------------ #
    def summary(self, **kwargs: Any) -> Dict[str, Any]:
        """转发到 ``hub.query.summary``（参数与返回值同该函数）。"""
        return query_summary(self.conn, **kwargs)

    def by_period(self, **kwargs: Any) -> List[Dict[str, Any]]:
        """转发到 ``hub.query.by_period``。"""
        return query_by_period(self.conn, **kwargs)

    def trend(self, **kwargs: Any) -> List[Dict[str, Any]]:
        """转发到 ``hub.query.trend``。"""
        return query_trend(self.conn, **kwargs)

    def records(self, **kwargs: Any) -> List[Expense]:
        """转发到 ``hub.query.records``（默认 ``record_type="detail"``）。"""
        return query_records(self.conn, **kwargs)

    def count_records(self, **kwargs: Any) -> int:
        """满足 ``records()`` 同一组过滤条件的行数（分页 total 用）。"""
        return query_count_records(self.conn, **kwargs)

    def export_rows(self, **kwargs: Any) -> List[Dict[str, Any]]:
        """转发到 ``hub.query.export_rows``（默认只导出 detail 行）。"""
        return query_export_rows(self.conn, **kwargs)

    def top_items(self, **kwargs: Any) -> List[Dict[str, Any]]:
        """转发到 ``hub.query.top_items``。"""
        return query_top_items(self.conn, **kwargs)

    def archives(self, limit: int = 200) -> List[Dict[str, Any]]:
        """最近的账单归档记录，按创建时间倒序。"""
        return list_archives(self.conn, limit=limit)

    def anomalies(self, limit: int = 200, kind: str = "") -> List[Dict[str, Any]]:
        """最近的异常记录；``kind`` 非空时按类型过滤。"""
        return list_anomalies(self.conn, limit=limit, kind=kind)

    def reconciliations(self, limit: int = 200) -> List[Dict[str, Any]]:
        """最近的对账结果。"""
        return list_reconciliations(self.conn, limit=limit)

    def stats(self) -> Dict[str, Any]:
        """库内行数统计与基础配置（``/api/meta`` 等用）。"""
        return {
            "expense_rows": count_expenses(self.conn),
            "detail_rows": count_expenses(self.conn, record_type="detail"),
            "total_rows": count_expenses(self.conn, record_type="total"),
            "db_path": self.db_path,
            "base_currency": self.rules.base_currency,
        }

    # ------------------------------------------------------------------ #
    # 内部：核对 / 异常落库
    # ------------------------------------------------------------------ #
    def _record_reconciliations(self, recon: List[Any]) -> None:
        """把核对结果写进 ``reconciliations`` 表（按周期幂等覆盖）。"""
        for r in recon or []:
            d = r.to_dict()
            record_reconciliation(
                self.conn,
                source=d["source"],
                account=d["account"],
                period=d["period"],
                granularity=d["granularity"],
                total_amount_base=d["total_amount_base"],
                detail_amount_base=d["detail_amount_base"],
                status=d["status"],
                message=d["message"],
                diff_ratio=d["diff_ratio"],
            )

    def _record_anomalies(self, anomalies: List[Any]) -> None:
        """把异常检测结果写进 ``anomalies`` 表。

        同一条记录（同 ``dedup_key`` + ``kind``）重复采集时只保留最新一条，
        避免异常列表随着采集次数无限膨胀。
        """
        for a in anomalies or []:
            self.conn.execute(
                "DELETE FROM anomalies WHERE dedup_key=? AND kind=?",
                (a.dedup_key, a.kind),
            )
            record_anomaly(
                self.conn,
                kind=a.kind,
                severity=a.severity,
                message=a.message,
                dedup_key=a.dedup_key,
                source=a.source,
                account=a.account,
                period=a.period,
                expense_id=a.expense_id,
                payload=a.payload,
            )

    # ------------------------------------------------------------------ #
    def _collect_raw(
        self,
        conn_obj: Any,
        start: str,
        end: str,
        granularity: str,
        dimensions: Optional[Iterable[str]],
    ) -> List[RawRecord]:
        """调用连接器取原始记录，兼容不接受 ``dimensions`` 的实现。"""
        try:
            raw_records = conn_obj.collect(
                start=start,
                end=end,
                granularity=granularity,
                dimensions=list(dimensions) if dimensions else None,
            )
        except TypeError:
            # 兼容不接受 dimensions 的连接器
            raw_records = conn_obj.collect(
                start=start, end=end, granularity=granularity
            )
        return list(raw_records or [])

    # ------------------------------------------------------------------ #
    def _make_connector(
        self,
        connector: Any,
        account: str,
        connector_options: Optional[Dict[str, Any]],
    ) -> Any:
        """字符串 -> 实例化连接器；对象 -> 直接用。"""
        if not isinstance(connector, str):
            return connector

        opts = dict(connector_options or {})
        if account:
            opts.setdefault("account", account)
        try:
            return create_connector(connector, account=account, options=opts)
        except Exception as e:
            raise HubError(f"创建连接器 '{connector}' 失败: {e}") from e


# --------------------------------------------------------------------------- #
# 便捷函数
# --------------------------------------------------------------------------- #
def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json(obj: Any) -> str:
    import json

    return json.dumps(obj or {}, ensure_ascii=False, default=str)


def open_hub(
    db_path: str,
    config: Optional[Dict[str, Any]] = None,
) -> ExpenseHub:
    """开一个 Hub。"""
    return ExpenseHub(db_path=db_path, config=config)


__all__ = [
    "CollectResult",
    "ExpenseHub",
    "open_hub",
]
