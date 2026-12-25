# -*- coding: utf-8 -*-
"""入口层 · 统一采集作业编排。

把「账号解析 → 凭证/配置解析 → 窗口/粒度参数 → 调 Hub 采集」从 CLI 与 HTTP
接口里抽出来，保证 ``cli.py``、``api/app.py`` 共用同一套行为。

本模块属于入口层，只做参数校验与编排，不直接访问数据库或实现业务口径。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

from . import accounts as accounts_mod
from . import targets as targets_mod
from .core.errors import ConnectorError
from .core.models import Expense, compute_dedup_key
from .core.redact import redact_text
from .core.timewindow import split_date_span
from .hub import ExpenseHub


@dataclass
class CollectTarget:
    """一次采集的目标账号与参数。"""

    account: str
    connector: str
    options: Dict[str, Any] = field(default_factory=dict)
    start: str = ""
    end: str = ""
    granularity: str = "DAY"
    dimensions: Optional[List[str]] = None


def _config_data(cfg: Any) -> Dict[str, Any]:
    data = getattr(cfg, "data", None)
    if isinstance(data, dict):
        return data
    if isinstance(cfg, dict):
        return cfg
    return {}


def _cfg_get(cfg: Any, attr: str, key: str, default: Any = None) -> Any:
    value = getattr(cfg, attr, None)
    if value is not None:
        return value
    return _config_data(cfg).get(key, default)


def _failed_result(account: str, connector: str, message: str) -> Dict[str, Any]:
    msg = redact_text(str(message))
    return {
        "account": account,
        "connector": connector,
        "records": 0,
        "expense_count": 0,
        "inserted": 0,
        "updated": 0,
        "duplicates": 0,
        "cleaned": 0,
        "amount_base": 0.0,
        "base_currency": "CNY",
        "anomalies": 0,
        "reconcile_mismatch": 0,
        "warnings": [],
        "errors": [msg],
        "status": "failed",
        "message": msg,
    }


def build_collect_targets(
    cfg: Any,
    accounts: Optional[Iterable[str]] = None,
    connector_override: Optional[str] = None,
    start: str = "",
    end: str = "",
    granularity: Optional[str] = None,
    dimensions: Optional[Iterable[str]] = None,
    strict: bool = True,
    errors: Optional[List[Dict[str, Any]]] = None,
) -> List[CollectTarget]:
    """根据配置与账号解析出一批 :class:`CollectTarget`。

    * ``accounts=None`` 表示配置里的全部账号；传入字符串或列表则只取指定账号；
    * ``connector_override`` 覆盖账号上的 ``connector``，并按覆盖后的连接器解析凭证；
    * 默认遇到某个账号解析失败立即抛异常；``strict=False`` 且传入 ``errors`` 时，
      把失败结果写入 ``errors`` 并继续解析其它账号（供 CLI / API 汇总展示）。
    """
    data = _config_data(cfg)
    accounts_file = str(
        _cfg_get(cfg, "accounts_file", "accounts_file", "accounts.json") or ""
    )
    loaded = accounts_mod.load_accounts_file(accounts_file) or {}
    if isinstance(accounts, str):
        names = [accounts]
    elif accounts is None:
        names = accounts_mod.account_names(loaded)
    else:
        names = [str(a) for a in accounts]

    gran_default = str(
        _cfg_get(cfg, "granularity", "granularity", "DAY") or "DAY"
    ).upper()
    explicit_gran = str(granularity).strip().upper() if granularity else ""
    dims = [str(d) for d in dimensions] if dimensions else None
    targets: List[CollectTarget] = []

    for name in names:
        connector = str(connector_override or "").strip()
        try:
            spec = accounts_mod.get_account_spec(loaded, name)
            connector = connector or str(spec.get("connector") or "").strip()
            if not connector:
                raise ConnectorError(
                    f"账号 '{name}' 没有指定 connector"
                    "（accounts.json 里加 connector 字段或用 --connector 指定）"
                )
            spec_for_options = dict(spec)
            if connector_override:
                spec_for_options["connector"] = connector
            options = accounts_mod.connector_options(
                spec_for_options, name, config=data
            )
            # 账号级采集偏好（Web 设置保存）低于显式 CLI/API 参数、高于全局默认。
            account_gran = str(
                spec.get("collect_granularity") or ""
            ).strip().upper()
            target_gran = explicit_gran or account_gran or gran_default
            account_dims = spec.get("collect_dimensions")
            target_dims = list(dims) if dims is not None else (
                [str(d) for d in account_dims]
                if isinstance(account_dims, (list, tuple)) and account_dims
                else None
            )
            targets.append(
                CollectTarget(
                    account=name,
                    connector=connector,
                    options=options,
                    start=str(start or ""),
                    end=str(end or ""),
                    granularity=target_gran,
                    dimensions=target_dims,
                )
            )
        except Exception as exc:  # noqa: BLE001
            if strict or errors is None:
                raise
            errors.append(_failed_result(name, connector, str(exc)))

    return targets


def _target_field(target: Any, name: str, default: Any = None) -> Any:
    if isinstance(target, dict):
        return target.get(name, default)
    return getattr(target, name, default)


def run_collect_targets(
    cfg: Any,
    targets: Iterable[Any],
    archive: bool = True,
) -> List[Dict[str, Any]]:
    """依次执行采集目标，返回每项的接口兼容结果字典。

    单个目标失败不会中断其余目标：异常被脱敏后记录为 ``status='failed'``。
    """
    target_list = list(targets or [])
    db_path = str(
        _cfg_get(cfg, "db_path", "db_path", "data/costhub.db") or "data/costhub.db"
    )
    hub = ExpenseHub(db_path=db_path, config=_config_data(cfg))
    results: List[Dict[str, Any]] = []
    try:
        for target in target_list:
            account = str(_target_field(target, "account", "") or "")
            connector = str(_target_field(target, "connector", "") or "")
            options = _target_field(target, "options", {}) or {}
            start = str(_target_field(target, "start", "") or "")
            end = str(_target_field(target, "end", "") or "")
            granularity = str(
                _target_field(target, "granularity", "") or "DAY"
            ).upper()
            dimensions = _target_field(target, "dimensions", None)
            try:
                result = hub.collect(
                    connector=connector,
                    account=account,
                    start=start,
                    end=end,
                    granularity=granularity,
                    dimensions=list(dimensions) if dimensions else None,
                    connector_options=dict(options) if options else {},
                    archive=bool(archive),
                )
                d = (
                    result.to_dict()
                    if hasattr(result, "to_dict")
                    else dict(result or {})
                )
                item: Dict[str, Any] = dict(d)
                item["account"] = account
                item["connector"] = connector
                item["records"] = int(item.get("expense_count") or 0)
                item["status"] = item.get("status") or "ok"
                item.setdefault("warnings", [])
                item.setdefault("errors", [])
                for key, default in (
                    ("expense_count", item["records"]),
                    ("inserted", 0),
                    ("updated", 0),
                    ("duplicates", 0),
                    ("cleaned", 0),
                    ("amount_base", 0.0),
                    ("base_currency", "CNY"),
                    ("anomalies", 0),
                    ("reconcile_mismatch", 0),
                ):
                    item.setdefault(key, default)
                if not item.get("message"):
                    item["message"] = (
                        f"新增 {item.get('inserted', 0)} / 更新 {item.get('updated', 0)}"
                    )
                results.append(item)
            except Exception as exc:  # noqa: BLE001
                results.append(_failed_result(account, connector, str(exc)))
    finally:
        hub.close()
    return results


def _dedup_key(expense: Expense) -> str:
    """稳定取一条费用的去重键（缺失时按统一规则补算）。"""
    return expense.dedup_key or compute_dedup_key(expense)


def _scope_str_list(scope: Dict[str, Any], key: str) -> List[str]:
    value = scope.get(key)
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [x.strip() for x in value.split(",") if x.strip()]
    return [str(x).strip() for x in value if str(x).strip()]


def _query_target_expenses(
    hub: ExpenseHub,
    scope: Dict[str, Any],
    start: str = "",
    end: str = "",
) -> List[Expense]:
    """按目标 scope 从 Hub 查询活跃账本行（DAY/MONTH 严格过滤）。"""
    accounts = _scope_str_list(scope, "accounts")
    vendors = set(_scope_str_list(scope, "vendors"))
    categories = set(_scope_str_list(scope, "categories"))
    granularity = str(scope.get("granularity") or "").strip().upper()
    if granularity not in ("", "DAY", "MONTH"):
        from .core.errors import HubError

        raise HubError(f"目标粒度非法: {granularity}")
    raw_record_type = scope.get("record_type")
    record_type = (
        "detail"
        if raw_record_type is None
        else str(raw_record_type).strip().lower()
    )
    if record_type == "all":
        record_type = ""
    if record_type not in ("", "detail", "total"):
        from .core.errors import HubError

        raise HubError(f"目标 record_type 非法: {record_type}")

    rows: List[Expense] = []
    seen: set = set()
    # accounts 为空 = 全部账号；非空时按账号分别查（SQL 走索引），再按
    # vendors / categories 集合过滤（AND 跨维度、OR 维度内）。
    for account in (accounts or [""]):
        found = hub.records(
            start=start or "",
            end=end or "",
            account=account,
            record_type=record_type,
            granularity=granularity,
        )
        for expense in found:
            if vendors and expense.vendor not in vendors:
                continue
            if categories and expense.category not in categories:
                continue
            key = _dedup_key(expense)
            if key in seen:
                continue
            seen.add(key)
            rows.append(expense)
    return rows


def run_push_target(
    cfg: Any,
    target_id: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
    dry_run: bool = False,
    force: bool = False,
) -> Dict[str, Any]:
    """按 ``targets.json`` 的某个财务目标执行一次投递。

    流程：按 scope 查活跃费用 → 增量追加型目标按 ``(target_id, dedup_key)``
    账本过滤已成功项 → 调用出口 ``deliver()`` → 仅把成功项写 ``ok``（失败可写
    ``failed`` 但不阻断重试）。支持 ``dry_run``（只算不投）与 ``force``（忽略
    已投递账本重发）。返回结构化结果字典，失败时不抛异常而是 ``ok=False``。
    """
    from .integrations import get_integration_class

    data = _config_data(cfg)
    targets_file = str(
        _cfg_get(cfg, "targets_file", "targets_file", "targets.json") or "targets.json"
    )
    loaded = targets_mod.load_targets_file(targets_file) or targets_mod.targets_template()
    target_id = str(target_id or "").strip()
    spec = targets_mod.get_target_spec(loaded, target_id)
    integration_name = str(spec.get("integration") or "").strip()
    if not integration_name:
        raise targets_mod.TargetError(f"财务目标 '{target_id}' 未配置 integration")
    enabled_raw = spec.get("enabled", True)
    if isinstance(enabled_raw, str):
        enabled_flag = enabled_raw.strip().lower() not in ("false", "0", "no", "off", "")
    else:
        enabled_flag = bool(enabled_raw)
    if not enabled_flag and not force and not dry_run:
        raise targets_mod.TargetError(
            f"财务目标 '{target_id}' 已停用，不能推送"
            "（如确需推送请使用 force=True，或先启用目标）"
        )
    cls = get_integration_class(integration_name)
    options = targets_mod.resolve_target_options(spec, cls)
    mode = str(getattr(cls, "delivery_mode", "append") or "append").strip().lower()
    scope = spec.get("scope") if isinstance(spec.get("scope"), dict) else {}

    db_path = str(
        _cfg_get(cfg, "db_path", "db_path", "data/costhub.db") or "data/costhub.db"
    )
    hub = ExpenseHub(db_path=db_path, config=data)
    try:
        expenses = _query_target_expenses(
            hub, scope, start=start or "", end=end or ""
        )
        selected = len(expenses)
        skipped = 0
        if mode == "append" and not force:
            already = hub.delivered_keys(target_id)
            filtered: List[Expense] = []
            for expense in expenses:
                if _dedup_key(expense) in already:
                    skipped += 1
                    continue
                filtered.append(expense)
            expenses = filtered
        candidate_keys = [_dedup_key(e) for e in expenses]
        base_result: Dict[str, Any] = {
            "ok": True,
            "target_id": target_id,
            "target": target_id,
            "integration": integration_name,
            "delivery_mode": mode,
            "dry_run": bool(dry_run),
            "force": bool(force),
            "selected": selected,
            "count": 0,
            "skipped": skipped,
            "delivered_keys": [],
            "failed_keys": [],
            "report": None,
            "message": "",
        }

        if dry_run:
            base_result["count"] = len(expenses)
            base_result["delivered_keys"] = list(candidate_keys)
            base_result["message"] = (
                f"dry-run: 将投递 {len(expenses)} 条，跳过已投递 {skipped} 条"
            )
            return base_result

        # 追加型目标若没有新数据，不发空请求；快照型仍重新生成产物。
        if not expenses and mode == "append":
            base_result["message"] = f"没有待投递记录（已跳过 {skipped} 条）"
            return base_result

        integration = cls(options=options)
        context = {
            "generated_at": _now_iso(),
            "start": start or "",
            "end": end or "",
            "target_id": target_id,
            "target_name": str(spec.get("name") or target_id),
            "integration": integration_name,
            "scope": dict(scope),
            "force": bool(force),
            "dry_run": False,
            "base_currency": (data.get("normalization") or {}).get("base_currency", "CNY"),
        }

        try:
            report = integration.deliver(expenses, context=context)
        except Exception as exc:  # noqa: BLE001 - 失败要精确记账后返回结构化结果
            report_obj = getattr(exc, "report", None)
            delivered_keys = [
                str(k) for k in (getattr(exc, "delivered_keys", None) or [])
            ]
            failed_keys = [
                str(k) for k in (getattr(exc, "failed_keys", None) or [])
            ]
            if not failed_keys and not delivered_keys:
                failed_keys = list(candidate_keys)
            elif not failed_keys:
                delivered_set = set(delivered_keys)
                failed_keys = [k for k in candidate_keys if k not in delivered_set]
            message = redact_text(str(exc))
            if delivered_keys:
                hub.record_deliveries(
                    target_id,
                    integration_name,
                    [{"dedup_key": k, "status": "ok"} for k in delivered_keys],
                )
            if failed_keys:
                hub.record_deliveries(
                    target_id,
                    integration_name,
                    [
                        {"dedup_key": k, "status": "failed", "message": message}
                        for k in failed_keys
                    ],
                )
            base_result.update(
                {
                    "ok": False,
                    "count": len(delivered_keys),
                    "delivered_keys": delivered_keys,
                    "failed_keys": failed_keys,
                    "report": report_obj,
                    "message": message,
                }
            )
            return base_result

        report_dict: Dict[str, Any] = (
            dict(report) if isinstance(report, dict) else {}
        )
        ok = bool(report_dict.get("ok", True))
        reported_delivered = report_dict.get("delivered_keys")
        reported_failed = report_dict.get("failed_keys")
        if isinstance(reported_delivered, list):
            delivered_keys = [str(k) for k in reported_delivered]
            failed_keys = [str(k) for k in (reported_failed or [])]
        elif ok:
            delivered_keys = list(candidate_keys)
            failed_keys = []
        else:
            failed_keys = [str(k) for k in (reported_failed or [])] or list(
                candidate_keys
            )
            delivered_keys = []
        message = str(report_dict.get("message") or "")
        if delivered_keys:
            hub.record_deliveries(
                target_id,
                integration_name,
                [{"dedup_key": k, "status": "ok"} for k in delivered_keys],
            )
        if failed_keys:
            hub.record_deliveries(
                target_id,
                integration_name,
                [
                    {
                        "dedup_key": k,
                        "status": "failed",
                        "message": redact_text(message or "投递失败"),
                    }
                    for k in failed_keys
                ],
            )
        base_result.update(
            {
                "ok": ok,
                "count": len(delivered_keys),
                "delivered_keys": delivered_keys,
                "failed_keys": failed_keys,
                "report": report_dict,
                "message": message or ("" if ok else "投递失败"),
            }
        )
        return base_result
    finally:
        hub.close()


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


__all__ = [
    "CollectTarget",
    "build_collect_targets",
    "run_collect_targets",
    "run_push_target",
    "split_date_span",
]
