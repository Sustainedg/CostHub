# -*- coding: utf-8 -*-
"""第三层 · 统一入库流水线。

``ExpenseHub.collect()`` 与 ``ExpenseHub.import_records()`` 只负责拿到
``RawRecord`` 列表并构造 :class:`RunContext`，之后的处理全部委托给
:class:`IngestPipeline`：

    normalize -> dedup -> classify -> upsert -> reconcile -> detect -> archive -> finish_run

两条路径共用同一套口径，新增处理步骤只需改这里。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..core.models import (
    KEY_DETAIL_DIMENSION,
    LEGACY_DETAIL_DIMENSIONS,
    Expense,
    RawRecord,
)
from ..core.redact import redact_text
from .anomaly import detect as detect_anomalies
from .archive import (
    KIND_NORMALIZED,
    KIND_RAW,
    archive_expenses,
    archive_raw_records,
)
from .classify import classify_all
from .db import (
    delete_expenses_by_dimension_keys,
    finish_run,
    log_run,
    upsert_expenses,
)
from .dedup import dedup_expenses
from .reconcile import reconcile as reconcile_expenses
from .reconcile import summarize as summarize_reconciliation


def make_source_id(connector: str, account: str = "", feed: str = "") -> str:
    """接入点标识：``connector:account[:feed]``。"""
    base = f"{connector or ''}:{account or ''}"
    return f"{base}:{feed}" if feed else base


@dataclass
class RunContext:
    """一次采集 / 导入运行的上下文。

    ``expenses`` 由流水线在标准化后回填；``run_id`` 是 ``collect_runs`` 行号。
    """

    run_id: Optional[int] = None
    connector: str = ""
    source_id: str = ""
    account: str = ""
    start: str = ""
    end: str = ""
    granularity: str = "DAY"
    raw_records: List[RawRecord] = field(default_factory=list)
    expenses: List[Expense] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    result: Any = None
    # ---- 以下为编排辅助字段（有默认值，不影响按位置构造） ----
    feed: str = ""
    archive: bool = True
    used_dimensions: List[str] = field(default_factory=list)
    started_monotonic: float = 0.0


class IngestPipeline:
    """把一批 ``RawRecord`` 走完费用管理中心的统一入库流水线。"""

    def __init__(self, hub: Any):
        self.hub = hub

    def _sync_messages(self, ctx: RunContext, result: Any) -> None:
        """让 ``ctx.warnings/errors`` 与 ``CollectResult`` 保持同步。"""
        for msg in list(result.warnings or []):
            if msg not in ctx.warnings:
                ctx.warnings.append(msg)
        for msg in list(ctx.warnings or []):
            if msg not in result.warnings:
                result.warnings.append(msg)
        for msg in list(result.errors or []):
            if msg not in ctx.errors:
                ctx.errors.append(msg)
        for msg in list(ctx.errors or []):
            if msg not in result.errors:
                result.errors.append(msg)

    def run(self, ctx: RunContext, archive: Optional[bool] = None) -> Any:
        """执行完整流水线并返回 ``CollectResult``。

        若 ``ctx.run_id`` 为空会先写一条 ``status='running'`` 的 ``collect_runs``
        记录，结束时更新为 ``ok`` / ``partial`` / ``failed``。
        """
        from .service import CollectResult

        t0 = float(ctx.started_monotonic or time.time())
        result = ctx.result if ctx.result is not None else CollectResult()
        ctx.result = result
        result.connector = ctx.connector or result.connector
        result.account = ctx.account or result.account
        result.start = ctx.start or result.start
        result.end = ctx.end or result.end
        result.granularity = (ctx.granularity or "DAY").upper()
        result.base_currency = getattr(self.hub.rules, "base_currency", "CNY")

        connector = ctx.connector or result.connector
        account = ctx.account or result.account
        source_id = ctx.source_id or make_source_id(connector, account, ctx.feed)
        ctx.connector = connector
        ctx.account = account
        ctx.source_id = source_id

        if ctx.run_id is None:
            ctx.run_id = log_run(
                self.hub.conn,
                connector=connector,
                account=account,
                start_date=ctx.start,
                end_date=ctx.end,
                granularity=result.granularity,
                status="running",
                message="",
                source_id=source_id,
                feed=ctx.feed,
                warnings_count=len(ctx.warnings),
            )

        try:
            # ---- 1. 标准化 ----
            raw_records = list(ctx.raw_records or [])
            for r in raw_records:
                if not r.account and account:
                    r.account = account
            expenses = self.hub.normalizer.normalize_many(
                raw_records, warnings=ctx.warnings
            )
            result.raw_count = len(raw_records)
            result.expense_count = len(expenses)
            ctx.expenses = expenses
            self._sync_messages(ctx, result)

            # ---- 2. 批内去重 ----
            expenses, dropped = dedup_expenses(expenses)
            result.duplicates = len(dropped)
            ctx.expenses = expenses

            if not expenses:
                duration = int((time.time() - t0) * 1000)
                result.duration_ms = duration
                finish_run(
                    self.hub.conn,
                    ctx.run_id,
                    status="partial" if result.errors else "ok",
                    message="没有采到任何记录",
                    inserted=0,
                    updated=0,
                    skipped=0,
                    duration_ms=duration,
                    warnings_count=len(result.warnings),
                )
                self._sync_messages(ctx, result)
                return result

            # ---- 3. 费用分类 ----
            classify_all(
                expenses,
                mark=True,
                vendor_categories=self.hub.vendor_categories,
            )
            result.classified = len(expenses)

            # ---- 4. 幂等落库 ----
            write = upsert_expenses(self.hub.conn, expenses)
            result.inserted = int(write.get("inserted", 0))
            result.updated = int(write.get("updated", 0))
            result.skipped = int(write.get("skipped", 0))
            if KEY_DETAIL_DIMENSION in (ctx.used_dimensions or []):
                result.cleaned = delete_expenses_by_dimension_keys(
                    self.hub.conn,
                    LEGACY_DETAIL_DIMENSIONS,
                    source=connector,
                    account=account,
                )

            # ---- 5. 核对 ----
            recon = reconcile_expenses(
                expenses,
                tolerance=self.hub.reconcile_tolerance,
                tolerance_ratio=self.hub.reconcile_tolerance_ratio,
            )
            self.hub._record_reconciliations(recon)
            recon_summary = summarize_reconciliation(recon)
            result.reconciliations = recon_summary["checked"]
            result.reconcile_ok = recon_summary["ok"]
            result.reconcile_mismatch = recon_summary["mismatch"]
            result.reconcile_missing = recon_summary["missing_total"]

            # ---- 6. 异常检测 ----
            anomalies = detect_anomalies(
                expenses,
                spike_multiplier=self.hub.spike_multiplier,
                spike_min_samples=self.hub.spike_min_samples,
            )
            self.hub._record_anomalies(anomalies)
            result.anomalies = len(anomalies)

            # ---- 7. 账单归档 ----
            do_archive = ctx.archive if archive is None else bool(archive)
            if do_archive:
                archive_dir = self.hub.config.get("archive_dir") or "data/archive"
                try:
                    archive_raw_records(
                        self.hub.conn,
                        raw_records,
                        archive_dir,
                        source=connector,
                        account=account,
                        kind=KIND_RAW,
                    )
                    archive_expenses(
                        self.hub.conn,
                        expenses,
                        archive_dir,
                        source=connector,
                        account=account,
                        kind=KIND_NORMALIZED,
                    )
                    result.archives = 1
                except OSError as exc:
                    result.errors.append(f"归档失败: {exc}")
                self._sync_messages(ctx, result)

            # ---- 8. 金额合计（只算明细） ----
            result.amount_base = sum(
                float(e.amount_base or 0)
                for e in expenses
                if e.record_type == "detail"
            )

            # ---- 9. 收尾：写回采集批次日志 ----
            duration = int((time.time() - t0) * 1000)
            result.duration_ms = duration
            status = "partial" if result.errors else "ok"
            finish_run(
                self.hub.conn,
                ctx.run_id,
                status=status,
                message=f"新增 {result.inserted} / 更新 {result.updated}",
                error="; ".join(result.errors[:3]) if result.errors else "",
                inserted=result.inserted,
                updated=result.updated,
                skipped=result.skipped,
                duration_ms=duration,
                warnings_count=len(result.warnings),
            )
            self._sync_messages(ctx, result)
            return result
        except Exception as exc:
            duration = int((time.time() - t0) * 1000)
            result.duration_ms = duration
            try:
                finish_run(
                    self.hub.conn,
                    ctx.run_id,
                    status="failed",
                    message="采集处理失败",
                    error=redact_text(str(exc)),
                    inserted=result.inserted,
                    updated=result.updated,
                    skipped=result.skipped,
                    duration_ms=duration,
                    warnings_count=len(result.warnings),
                )
            except Exception:  # noqa: BLE001 - 原始异常优先
                pass
            raise


__all__ = ["RunContext", "IngestPipeline", "make_source_id"]
