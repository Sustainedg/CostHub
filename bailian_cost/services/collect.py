# -*- coding: utf-8 -*-
"""采集编排：账号解析 -> 采集器 -> 归一化 -> 落库。

这一层把「多账号」「多维度」「多粒度」编排起来，
CLI（bailian_cost.cli）和 API（POST /api/collect）共用同一份逻辑。
"""

from __future__ import annotations

import os
import sys
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from ..collectors import CollectorError, create_collector, list_collectors
from ..db import log_run, upsert_records
from ..models import CostRecord

# 老脚本里的账号模块放在仓库根目录，这里做一次柔性导入
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
try:
    import bailian_accounts as accounts_mod
except ImportError:  # pragma: no cover
    accounts_mod = None


class CollectError(Exception):
    """采集编排失败。"""


# --------------------------------------------------------------------------- #
# 时间范围
# --------------------------------------------------------------------------- #
def default_range(granularity: str = "DAY", days: int = 7) -> Dict[str, str]:
    """默认采集「最近 N 天」（今天往前推）。"""
    today = date.today()
    start = today - timedelta(days=max(0, days - 1))
    return {"start": start.strftime("%Y-%m-%d"), "end": today.strftime("%Y-%m-%d")}


def month_range(month: str) -> Dict[str, str]:
    """'2026-12' -> {'start': '2026-12-01', 'end': '2026-12-31'}"""
    y, m = int(month[:4]), int(month[5:7])
    import calendar

    last = calendar.monthrange(y, m)[1]
    return {"start": f"{y:04d}-{m:02d}-01", "end": f"{y:04d}-{m:02d}-{last:02d}"}


# --------------------------------------------------------------------------- #
# 账号
# --------------------------------------------------------------------------- #
def resolve_targets(
    accounts_file: str = "accounts.json",
    account: Optional[str] = None,
    all_accounts: bool = False,
) -> List[Dict[str, Any]]:
    """返回待采集的账号列表 [{name, spec}]。

    没有账号配置文件时，退回官方默认凭证链（账号名 'default'）。
    """
    if accounts_mod is None:  # pragma: no cover
        raise CollectError("缺少 bailian_accounts.py，无法解析多账号配置")

    cfg = accounts_mod.load_accounts_file(accounts_file)
    targets: List[Dict[str, Any]] = []

    if all_accounts:
        if not cfg:
            raise CollectError(f"--all-accounts 需要账号配置文件 {accounts_file}")
        for name in accounts_mod.account_names(cfg):
            targets.append({"name": name, "spec": accounts_mod.get_account_spec(cfg, name)})
        return targets

    if account:
        if not cfg:
            raise CollectError(
                f"未找到账号配置文件 {accounts_file}，无法使用账号 {account}。"
            )
        return [{"name": account, "spec": accounts_mod.get_account_spec(cfg, account)}]

    default_name = accounts_mod.default_account_name(cfg) if cfg else None
    if default_name:
        return [
            {
                "name": default_name,
                "spec": accounts_mod.get_account_spec(cfg, default_name),
            }
        ]
    # 完全没有配置：走官方默认凭证链
    return [{"name": "default", "spec": {}}]


# --------------------------------------------------------------------------- #
# 采集
# --------------------------------------------------------------------------- #
def collect_for_account(
    account: str,
    spec: Dict[str, Any],
    conn,
    start: str,
    end: str,
    granularity: str = "DAY",
    dimensions: Optional[List[str]] = None,
    config: Optional[Any] = None,
    collector_name: str = "modelstudio",
) -> Dict[str, Any]:
    """采集单个账号并落库，返回结果字典。"""
    cfg_data = getattr(config, "data", {}) if config is not None else {}

    # 凭证：账号配置优先，没有则走官方默认凭证链
    credential = None
    if spec:
        try:
            credential = accounts_mod.resolve_credentials(spec, account)
        except Exception as e:  # noqa: BLE001
            raise CollectError(f"[{account}] 凭证不可用: {e}") from e

    options = {
        "region": spec.get("region") or cfg_data.get("region") or "cn-beijing",
        "endpoint": spec.get("endpoint") or cfg_data.get("endpoint"),
        "locale": cfg_data.get("locale") or "zh-CN",
        "top_num": cfg_data.get("top_num") or 20,
        "max_span_days": cfg_data.get("max_span_days") or 31,
        "max_span_months": cfg_data.get("max_span_months") or 12,
        "include_history": cfg_data.get("include_history", False),
        "credential": credential,
    }
    collector = create_collector(collector_name, account=account, options=options)

    dims = dimensions or cfg_data.get("dimensions") or ["MAAS_TYPE"]
    records: List[CostRecord] = []
    errors: List[str] = []
    for dim in dims:
        try:
            part = collector.collect(start, end, granularity, dim)
        except CollectorError as e:
            errors.append(str(e))
            continue
        for r in part:
            r.account = account
            r.source = collector_name
        records.extend(part)

    if errors and not records:
        log_run(
            conn, collector_name, account, start, end, granularity,
            ",".join(dims), "failed", 0, "; ".join(errors),
        )
        raise CollectError(f"[{account}] 采集失败: {'; '.join(errors)}")

    written = upsert_records(conn, records)
    log_run(
        conn, collector_name, account, start, end, granularity,
        ",".join(dims), "ok", written, "; ".join(errors),
    )
    return {
        "account": account,
        "records": len(records),
        "written": written,
        "status": "ok" if not errors else "partial",
        "message": "; ".join(errors) or "ok",
    }


def collect(
    conn,
    accounts_file: str = "accounts.json",
    account: Optional[str] = None,
    all_accounts: bool = False,
    start: Optional[str] = None,
    end: Optional[str] = None,
    granularity: str = "DAY",
    dimensions: Optional[List[str]] = None,
    config: Optional[Any] = None,
    collector_name: str = "modelstudio",
) -> List[Dict[str, Any]]:
    """采集所有目标账号，返回每个账号的结果。"""
    if not start or not end:
        rng = default_range(granularity)
        start = start or rng["start"]
        end = end or rng["end"]

    targets = resolve_targets(accounts_file, account, all_accounts)
    results: List[Dict[str, Any]] = []
    for t in targets:
        try:
            results.append(
                collect_for_account(
                    t["name"],
                    t["spec"],
                    conn,
                    start,
                    end,
                    granularity,
                    dimensions,
                    config,
                    collector_name,
                )
            )
        except Exception as e:  # noqa: BLE001
            results.append(
                {
                    "account": t["name"],
                    "records": 0,
                    "written": 0,
                    "status": "failed",
                    "message": str(e),
                }
            )
    return results
