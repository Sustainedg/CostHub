# -*- coding: utf-8 -*-
"""第三层 · 费用管理中心（Expense Hub）。

这一层负责「费用进来之后的所有事」：

    去重        —— 同一笔费用不会被算两次（dedup.py）
    核对        —— 明细加总 vs 厂商合计行（reconcile.py）
    异常检测    —— 金额缺失、币种缺失、金额尖峰等（anomaly.py）
    账单归档    —— 原始账单留档，可回溯（archive.py）
    费用分类    —— 把费用归到统一分类（classify.py）
    落库与查询  —— SQLite 幂等写入与汇总口径（db.py / query.py）

对外只暴露一个编排入口 :class:`ExpenseHub`。
"""

from .anomaly import Anomaly, detect as detect_anomalies, summarize as summarize_anomalies
from .archive import (
    KIND_NORMALIZED,
    KIND_RAW,
    archive_expenses,
    archive_raw_records,
)
from .classify import classify, classify_all, explain as explain_classification
from .db import (
    count_expenses,
    delivered_keys,
    distinct_values,
    fetch_expenses,
    finish_run,
    init_db,
    last_collect_at,
    list_deliveries,
    list_anomalies,
    list_archives,
    list_reconciliations,
    log_run,
    migrate_legacy,
    has_legacy_table,
    open_db,
    record_deliveries,
    record_anomaly,
    record_archive,
    record_reconciliation,
    update_run,
    upsert_expenses,
)
from .dedup import dedup_expenses, existing_keys, split_new_and_existing
from .migrations import (
    COLUMN_UPGRADES,
    MIGRATIONS,
    apply_migrations,
    current_version,
)
from .pipeline import IngestPipeline, RunContext
from .query import (
    DEFAULT_RECORD_TYPE,
    by_period,
    count_records,
    export_rows,
    records,
    summary,
    top_items,
    trend,
)
from .reconcile import ReconResult, reconcile, summarize as summarize_reconciliation
from .service import CollectResult, ExpenseHub, open_hub

__all__ = [
    # 编排
    "ExpenseHub",
    "CollectResult",
    "open_hub",
    # 去重
    "dedup_expenses",
    "existing_keys",
    "split_new_and_existing",
    # 核对
    "reconcile",
    "summarize_reconciliation",
    "ReconResult",
    # 异常
    "detect_anomalies",
    "summarize_anomalies",
    "Anomaly",
    # 分类
    "classify",
    "classify_all",
    "explain_classification",
    # 归档
    "archive_expenses",
    "archive_raw_records",
    "KIND_RAW",
    "KIND_NORMALIZED",
    # 存储与查询
    "open_db",
    "init_db",
    "apply_migrations",
    "current_version",
    "MIGRATIONS",
    "COLUMN_UPGRADES",
    "RunContext",
    "IngestPipeline",
    "update_run",
    "finish_run",
    "upsert_expenses",
    "fetch_expenses",
    "count_expenses",
    "distinct_values",
    "log_run",
    "last_collect_at",
    "record_anomaly",
    "record_archive",
    "record_reconciliation",
    "delivered_keys",
    "record_deliveries",
    "list_deliveries",
    "list_anomalies",
    "list_archives",
    "list_reconciliations",
    "has_legacy_table",
    "migrate_legacy",
    "summary",
    "by_period",
    "trend",
    "records",
    "count_records",
    "export_rows",
    "top_items",
    "DEFAULT_RECORD_TYPE",
]
