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
    Expense,
    RawRecord,
    normalize_dimensions,
)
from ..core.redact import redact_text
from ..connectors import create_connector
from ..normalization.pipeline import Normalizer
from ..normalization.rules import NormalizationRules
from .db import (
    count_expenses,
    delivered_keys as db_delivered_keys,
    finish_run,
    list_deliveries as db_list_deliveries,
    list_anomalies,
    list_archives,
    list_reconciliations,
    log_run,
    open_db,
    record_deliveries as db_record_deliveries,
    record_anomaly,
    record_reconciliation,
    update_run,
)
from .pipeline import IngestPipeline, RunContext, make_source_id
from .query import by_period as query_by_period
from .query import count_records as query_count_records
from .query import export_rows as query_export_rows
from .query import records as query_records
from .query import summary as query_summary
from .query import top_items as query_top_items
from .query import trend as query_trend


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
        self.usage_count: int = 0
        self.balance_count: int = 0
        self.usage_inserted: int = 0
        self.usage_updated: int = 0
        self.balance_inserted: int = 0
        self.balance_updated: int = 0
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
            "usage_count": self.usage_count,
            "balance_count": self.balance_count,
            "usage_inserted": self.usage_inserted,
            "usage_updated": self.usage_updated,
            "balance_inserted": self.balance_inserted,
            "balance_updated": self.balance_updated,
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
        self.pipeline = IngestPipeline(self)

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
        source_id = make_source_id(result.connector, result.account)

        # 采集批次尽早开始：先落一条 running 记录，连接器失败时改写成 failed，
        # 这样费用写入的 first_run_id / last_run_id 有稳定的 run_id 可用。
        run_id = log_run(
            self.conn,
            connector=result.connector,
            account=result.account,
            start_date=start,
            end_date=end,
            granularity=result.granularity,
            status="running",
            message="",
            source_id=source_id,
        )

        try:
            raw_records = self._collect_raw(
                conn_obj, start, end, result.granularity, dimensions
            )
        except Exception as e:  # noqa: BLE001 - 采集失败要先留痕再原样上抛
            # 采集失败也要留痕：把同一个批次改写成 failed，再把原异常抛给调用方。
            message = redact_text(str(e))
            finish_run(
                self.conn,
                run_id,
                status="failed",
                message=message,
                error=message,
                duration_ms=int((time.time() - t0) * 1000),
            )
            raise
        raw_records = list(raw_records or [])

        # 连接器可能按 feed 区分取数流；从原始记录里取首个非空 feed 修正接入点。
        feed = ""
        for r in raw_records:
            if getattr(r, "feed", ""):
                feed = str(r.feed)
                break
        if feed:
            source_id = make_source_id(result.connector, result.account, feed)
            update_run(self.conn, run_id, source_id=source_id, feed=feed)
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

        # ---- 2~9. 第二/三层：标准化、去重、分类、落库、核对、异常、归档 ----
        ctx = RunContext(
            run_id=run_id,
            connector_obj=conn_obj,
            connector=result.connector,
            source_id=source_id,
            account=result.account,
            start=start or "",
            end=end or "",
            granularity=result.granularity,
            raw_records=raw_records,
            warnings=result.warnings,
            errors=result.errors,
            result=result,
            archive=bool(archive),
            feed=feed,
            used_dimensions=used_dims,
            started_monotonic=t0,
        )
        return self.pipeline.run(ctx)

    # ------------------------------------------------------------------ #
    def import_records(
        self,
        records: Iterable[RawRecord],
        source: str = "",
        account: str = "",
        archive: bool = True,
    ) -> CollectResult:
        """导入一批已经拿到的 RawRecord（离线文件、测试数据等）。

        只负责收集原始记录并构造运行上下文，后半段与 ``collect`` 共用
        :class:`costhub.hub.pipeline.IngestPipeline`。
        """
        result = CollectResult()
        result.connector = source
        result.account = account
        raw_records = list(records or [])
        for r in raw_records:
            if not r.account and account:
                r.account = account
        result.raw_count = len(raw_records)
        ctx = RunContext(
            connector=source,
            source_id=make_source_id(source, account),
            account=account,
            start="",
            end="",
            granularity="DAY",
            raw_records=raw_records,
            warnings=result.warnings,
            errors=result.errors,
            result=result,
            archive=bool(archive),
            used_dimensions=[],
            started_monotonic=time.time(),
        )
        return self.pipeline.run(ctx)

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

    # ------------------------------------------------------------------ #
    # 投递幂等账本（Phase 4：按财务目标隔离）
    # ------------------------------------------------------------------ #
    def delivered_keys(self, target_id: str) -> set:
        """某财务目标已成功投递的 ``dedup_key`` 集合（只含 ``status='ok'``）。"""
        return db_delivered_keys(self.conn, target_id)

    def record_deliveries(
        self, target_id: str, integration: str, rows: Iterable[Any]
    ) -> Dict[str, int]:
        """批量记录某目标的投递结果（按 ``(target_id, dedup_key)`` 幂等 upsert）。"""
        return db_record_deliveries(self.conn, target_id, integration, rows)

    def list_deliveries(
        self,
        target_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """查询投递日志（可按目标 / 状态过滤，最新优先）。"""
        return db_list_deliveries(
            self.conn, target_id=target_id, status=status, limit=limit
        )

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
