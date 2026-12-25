# -*- coding: utf-8 -*-
"""下游财务目标（多实例出口）配置与选项解析。

``targets.json`` 描述「把费用投递到哪个财务系统」，一个目标 = 一个出口插件实例 +
一组筛选范围（scope）+ 一份出口专属配置（options）::

    {
      "targets": {
        "kingdee_cn": {
          "name": "国内主体-金蝶凭证",
          "integration": "custom_tabular",
          "enabled": true,
          "scope": {
            "accounts": ["prod"],
            "vendors": [],
            "categories": [],
            "granularity": "MONTH",
            "record_type": "detail"
          },
          "options": {
            "path": "out/kingdee_voucher.csv",
            "account_mapping": {"ai_inference": "6602.01-AI算力费"}
          }
        }
      }
    }

本模块镜像 ``accounts.py``：负责配置文件读写、运行期选项解析（``*_env`` 环境变量
只在目标显式声明时解析，不静默回落）与按出口 ``config_schema`` 脱敏。

架构边界：只允许导入 ``core`` / ``integrations``；不访问 Hub、SQLite 或连接器。
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from typing import Any, Dict, List, Optional

from .core.errors import CostHubError, SettingsError
from .core.plugins import (
    DEFAULT_MASK,
    mask_config_by_schema,
    schema_fields,
    validate_config_schema,
)
from .integrations import get_integration_class

DEFAULT_TARGETS_FILE = "targets.json"

#: 目标 id 允许的字符（与账号名风格一致，支持中文主体拼音/下划线）。
TARGET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")

#: 目标范围里允许的粒度 / 记录类型。
TARGET_GRANULARITIES = ("", "DAY", "MONTH")
TARGET_RECORD_TYPES = ("", "detail", "total")


class TargetError(CostHubError, ValueError):
    """财务目标配置或运行期选项解析失败。"""


# --------------------------------------------------------------------------- #
# 配置文件
# --------------------------------------------------------------------------- #
def load_targets_file(path: str) -> Optional[Dict[str, Any]]:
    """读取 ``targets.json``；文件不存在返回 ``None``。

    非法 JSON / 顶层不是对象 / ``targets`` 不是对象时抛 :class:`TargetError`。
    """
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except json.JSONDecodeError as exc:
        raise TargetError(f"财务目标配置文件解析失败（{path}）: {exc}") from exc
    except OSError as exc:
        raise TargetError(f"读取财务目标配置文件失败（{path}）: {exc}") from exc
    if not isinstance(data, dict):
        raise TargetError(f"财务目标配置文件格式错误（{path}）：顶层必须是对象")
    targets = data.get("targets", {})
    if targets is None:
        targets = {}
    if not isinstance(targets, dict):
        raise TargetError(
            f"财务目标配置文件格式错误（{path}）：targets 必须是对象"
        )
    data = dict(data)
    data["targets"] = targets
    return data


def save_targets_file(path: str, data: Dict[str, Any]) -> str:
    """原子写出 ``targets.json``；写入失败不留下半截文件。"""
    if not path:
        raise TargetError("财务目标文件路径不能为空")
    if not isinstance(data, dict):
        raise TargetError("财务目标配置必须是对象")
    targets = data.get("targets", {})
    if targets is None:
        targets = {}
    if not isinstance(targets, dict):
        raise TargetError("targets 必须是对象（target_id -> 配置）")
    payload: Dict[str, Any] = copy.deepcopy(data)
    payload["targets"] = targets
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".costhub-targets-", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, abs_path)
    except Exception:  # noqa: BLE001 - 写盘失败先清理临时文件再原样上抛
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def targets_template() -> Dict[str, Any]:
    """``targets.json`` 模板：空目标列表，不预置任何演示目标。"""
    return {"targets": {}}


def write_template(path: str, overwrite: bool = False) -> str:
    """写出 ``targets.json`` 模板；已存在且未指定 overwrite 时不覆盖。"""
    if os.path.exists(path) and not overwrite:
        raise TargetError(f"{path} 已存在，未覆盖（如需覆盖请先删除该文件）")
    return save_targets_file(path, targets_template())


def target_names(cfg: Optional[Dict[str, Any]]) -> List[str]:
    """列出配置文件里的全部目标 id；没有配置时返回空列表。"""
    if not cfg:
        return []
    return list((cfg.get("targets") or {}).keys())


def get_target_spec(cfg: Dict[str, Any], target_id: str) -> Dict[str, Any]:
    """取指定目标的配置对象；不存在或格式不对抛 :class:`TargetError`。"""
    targets = (cfg or {}).get("targets") or {}
    if target_id not in targets:
        raise TargetError(
            f"财务目标不存在：'{target_id}'。可用目标: "
            f"{', '.join(target_names(cfg)) or '(空)'}"
        )
    spec = targets[target_id]
    if not isinstance(spec, dict):
        raise TargetError(f"财务目标 '{target_id}' 的配置必须是对象")
    return spec


# --------------------------------------------------------------------------- #
# 运行期选项解析与脱敏
# --------------------------------------------------------------------------- #
def _resolve_class(integration: Any, spec: Optional[Dict[str, Any]] = None) -> type:
    if isinstance(integration, type):
        return integration
    if isinstance(integration, str) and integration.strip():
        try:
            return get_integration_class(integration.strip())
        except Exception as exc:  # noqa: BLE001 - 统一转成 TargetError
            raise TargetError(str(exc)) from exc
    if isinstance(integration, list):
        # 允许直接传 schema 列表（见 mask_target）。
        raise TypeError("schema list is not an integration class")
    if spec is not None:
        name = str((spec or {}).get("integration") or "").strip()
        if name:
            try:
                return get_integration_class(name)
            except Exception as exc:  # noqa: BLE001
                raise TargetError(str(exc)) from exc
    raise TargetError("缺少业务出口名（integration）")


def _schema_of(cls: Any, integration: Any) -> List[Any]:
    if isinstance(integration, list):
        return integration
    return list(getattr(cls, "config_schema", None) or [])


def _raw_options(spec: Any) -> Dict[str, Any]:
    if not isinstance(spec, dict):
        return {}
    nested = spec.get("options")
    if isinstance(nested, dict):
        return copy.deepcopy(nested)
    # 兼容直接把 options 字典传进来的调用方式。
    return copy.deepcopy(
        {
            k: v
            for k, v in spec.items()
            if k not in ("integration", "name", "enabled", "scope")
        }
    )


def resolve_target_options(
    spec: Dict[str, Any], integration_cls: Any = None
) -> Dict[str, Any]:
    """解析目标的运行期 options。

    只解析出口 ``config_schema`` 中声明了 ``env_fallback=True`` 的 ``secret``
    字段所绑定的 ``<key>_env`` 环境变量：变量存在时把真实值注入
    ``options[key]``；变量不存在且也没有直接填明文时显式抛
    :class:`TargetError`。**不会**按字段名猜测或静默回落到未声明的默认环境变量。
    """
    spec = spec or {}
    cls: Any = None
    if integration_cls is not None and not isinstance(integration_cls, list):
        cls = _resolve_class(integration_cls, spec)
        schema = _schema_of(cls, integration_cls)
    elif isinstance(integration_cls, list):
        schema = integration_cls
    else:
        cls = _resolve_class("", spec)
        schema = _schema_of(cls, None)

    options = _raw_options(spec)
    for item in schema_fields(schema):
        if item.type != "secret" or not item.env_fallback:
            continue
        env_key = f"{item.key}_env"
        env_name = str(options.get(env_key) or "").strip()
        if not env_name:
            continue
        plain = options.get(item.key)
        has_plain = plain not in (None, "", DEFAULT_MASK)
        if has_plain:
            continue
        value = os.environ.get(env_name)
        if value in (None, ""):
            raise TargetError(
                f"目标选项 {item.key} 绑定的环境变量 '{env_name}' 未设置"
                f"（不会静默回落到其它默认环境变量）"
            )
        options[item.key] = value
    return options


_SECRET_HINT_PARTS = (
    "secret",
    "token",
    "api_key",
    "password",
    "credential",
    "authorization",
)


def _fallback_mask(options: Dict[str, Any], mask: str) -> Dict[str, Any]:
    """出口未声明 schema 时的兜底脱敏（只按常见敏感键名判断）。"""
    out: Dict[str, Any] = {}
    for key, value in (options or {}).items():
        low = str(key or "").lower()
        if not low.endswith("_env") and any(
            part in low for part in _SECRET_HINT_PARTS
        ):
            out[key] = mask if value not in (None, "") else ""
        else:
            out[key] = value
    return out


def mask_target(
    spec: Dict[str, Any],
    integration_cls: Any = None,
    mask: str = DEFAULT_MASK,
) -> Dict[str, Any]:
    """按出口 ``config_schema`` 脱敏目标配置副本（secret 值替换成掩码）。"""
    spec = copy.deepcopy(spec or {})
    schema: List[Any] = []
    cls: Any = None
    if isinstance(integration_cls, list):
        schema = integration_cls
    else:
        try:
            cls = (
                _resolve_class(integration_cls, spec)
                if integration_cls is not None
                else _resolve_class("", spec)
            )
            schema = _schema_of(cls, integration_cls)
        except TargetError:
            schema = []
    options = spec.get("options")
    if isinstance(options, dict):
        if schema:
            masked = mask_config_by_schema(schema, options, mask=mask)
        else:
            masked = _fallback_mask(options, mask)
        spec["options"] = masked
    return spec


# --------------------------------------------------------------------------- #
# 校验与归一（供 Web 设置接口复用）
# --------------------------------------------------------------------------- #
def _normalize_str_list(value: Any, label: str) -> List[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        items = [x.strip() for x in value.split(",") if x.strip()]
    elif isinstance(value, (list, tuple)):
        items = [str(x).strip() for x in value if str(x).strip()]
    else:
        raise SettingsError(f"目标范围 {label} 必须是字符串数组")
    out: List[str] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def normalize_target(
    target_id: str,
    payload: Any,
    old: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """校验并归一一个财务目标配置（Web PUT / 文件管理共用）。"""
    target_id = str(target_id or "").strip()
    if not TARGET_ID_RE.match(target_id):
        raise SettingsError(
            "目标 id 需为 1~64 位字母、数字、下划线、点或短横线"
        )
    if not isinstance(payload, dict):
        raise SettingsError("目标配置必须是对象")
    old = dict(old or {})

    integration = str(
        payload.get("integration") or old.get("integration") or ""
    ).strip()
    if not integration:
        raise SettingsError("目标必须指定 integration（业务出口名）")
    try:
        cls = get_integration_class(integration)
    except Exception as exc:  # noqa: BLE001 - 列出可用出口
        from .integrations import list_integrations

        raise SettingsError(
            f"业务出口 '{integration}' 不存在，可选：{', '.join(list_integrations())}"
        ) from exc

    name = str(payload.get("name") or old.get("name") or target_id).strip()
    if len(name) > 100:
        raise SettingsError("目标名称不能超过 100 个字符")
    enabled_val = payload.get("enabled")
    if enabled_val is None:
        enabled_val = old.get("enabled", True)
    if isinstance(enabled_val, str):
        enabled = enabled_val.strip().lower() not in ("false", "0", "no", "off", "")
    else:
        enabled = bool(enabled_val)

    old_scope = old.get("scope") if isinstance(old.get("scope"), dict) else {}
    raw_scope = payload.get("scope")
    if raw_scope is None:
        raw_scope = {}
    if not isinstance(raw_scope, dict):
        raise SettingsError("目标范围 scope 必须是对象")
    scope_in = dict(old_scope)
    scope_in.update(raw_scope)
    granularity = str(scope_in.get("granularity") or "").strip().upper()
    if granularity not in TARGET_GRANULARITIES:
        raise SettingsError(
            f"目标粒度只能是 {' / '.join(g for g in TARGET_GRANULARITIES if g)} 或留空"
        )
    raw_record_type = scope_in.get("record_type")
    record_type = (
        "detail"
        if raw_record_type is None
        else str(raw_record_type).strip().lower()
    )
    if record_type == "all":
        record_type = ""
    if record_type not in TARGET_RECORD_TYPES:
        raise SettingsError("目标 record_type 只能是 detail / total / all")
    scope = {
        "accounts": _normalize_str_list(scope_in.get("accounts"), "accounts"),
        "vendors": _normalize_str_list(scope_in.get("vendors"), "vendors"),
        "categories": _normalize_str_list(scope_in.get("categories"), "categories"),
        "granularity": granularity,
        "record_type": record_type,
    }

    same_integration = str(old.get("integration") or "").strip() == integration
    old_options = (
        old.get("options")
        if same_integration and isinstance(old.get("options"), dict)
        else {}
    )
    raw_options = payload.get("options")
    if raw_options is None:
        raw_options = {}
    if not isinstance(raw_options, dict):
        raise SettingsError("目标 options 必须是对象")
    schema = list(getattr(cls, "config_schema", None) or [])
    schema_keys = {item.key for item in schema_fields(schema)}
    # 兼容把 schema 字段直接放在请求顶层（与 options 同时出现时 options 优先）。
    merged_payload = dict(raw_options)
    for key in schema_keys:
        if key not in merged_payload and key in payload and payload[key] is not None:
            merged_payload[key] = payload[key]
    # secret 的 <key>_env 也允许出现在请求顶层。
    for item in schema_fields(schema):
        if item.type == "secret" and item.env_fallback:
            env_key = f"{item.key}_env"
            if (
                env_key not in merged_payload
                and env_key in payload
                and payload[env_key] is not None
            ):
                merged_payload[env_key] = payload[env_key]
    if schema:
        validated = validate_config_schema(schema, merged_payload, old=old_options)
        # 显式 null（如清空可选数字字段）表示移除该覆盖项，回落到出口默认值。
        validated = {
            key: value for key, value in validated.items() if value is not None
        }
    else:
        validated = dict(old_options)
        for key, value in merged_payload.items():
            if value is None:
                continue
            if key in validated and isinstance(value, str) and value.strip() == DEFAULT_MASK:
                continue
            validated[key] = value

    return {
        "name": name,
        "integration": integration,
        "enabled": bool(enabled),
        "scope": scope,
        "options": validated,
    }


__all__ = [
    "TargetError",
    "DEFAULT_TARGETS_FILE",
    "TARGET_ID_RE",
    "load_targets_file",
    "save_targets_file",
    "targets_template",
    "write_template",
    "target_names",
    "get_target_spec",
    "resolve_target_options",
    "mask_target",
    "normalize_target",
]
