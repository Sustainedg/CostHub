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
from .core.errors import ConnectorError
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
    gran = (str(granularity).upper() if granularity else gran_default)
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
            targets.append(
                CollectTarget(
                    account=name,
                    connector=connector,
                    options=options,
                    start=str(start or ""),
                    end=str(end or ""),
                    granularity=gran,
                    dimensions=list(dims) if dims else None,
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


__all__ = [
    "CollectTarget",
    "build_collect_targets",
    "run_collect_targets",
    "split_date_span",
]
