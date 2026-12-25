# -*- coding: utf-8 -*-
"""可视化系统设置：读写 config.json / accounts.json，并对敏感字段脱敏。

约定：
  - 密钥、Webhook 请求头等敏感值在 GET 时返回掩码 ``MASK``；
  - 提交时字段值仍是 ``MASK`` 或未提交（None）表示「保持不变」，后端保留旧值；
  - 提交空字符串表示「清空该项」；
  - 写入 config.json 一律原子替换，校验失败不落盘。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from typing import Any, Dict, List, Optional

from ..config import DEFAULTS, Config, config_template
from ..connectors import get_connector_class, list_connectors
from ..core.errors import SettingsError
from ..core.models import (
    DIMENSIONS,
    GRANULARITIES,
    normalize_dimensions,
)
from ..integrations import INTEGRATIONS, list_integrations

MASK = "••••••"
ACCOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,32}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DEFAULT_AK_ENV = "ALIBABA_CLOUD_ACCESS_KEY_ID"
DEFAULT_SK_ENV = "ALIBABA_CLOUD_ACCESS_KEY_SECRET"
ACCOUNT_MODES = (
    "env",
    "ak_env",
    "ak",
    "profile",
    "ini",
    "api_key_env",
    "api_key",
    "token_env",
    "token",
    "none",
)
#: 连接器未声明 ``credential_modes`` 时的兜底（通用 AK/SK、API Key、Token）。
DEFAULT_CREDENTIAL_MODES = [
    "api_key_env",
    "api_key",
    "token_env",
    "token",
    "ak_env",
    "ak",
    "none",
]
SECRET_KEY_PARTS = (
    "secret", "token", "api_key", "credential", "header", "access_key",
    "password",
)
RESERVED_ACCOUNT_KEYS = {"name", "credential_mode"}


# --------------------------------------------------------------------------- #
# 通用读写
# --------------------------------------------------------------------------- #
def _read_json(path: str) -> Dict[str, Any]:
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        raise SettingsError(f"配置文件不是合法 JSON（{path}）：{e}") from e
    except OSError as e:
        raise SettingsError(f"读取配置文件失败（{path}）：{e}") from e
    if not isinstance(data, dict):
        raise SettingsError(f"配置文件顶层必须是对象（{path}）")
    return data


def _atomic_write_json(path: str, data: Any) -> None:
    path = os.path.abspath(path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".costhub-", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - 写盘失败时先清理临时文件再原样上抛
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _config_path(cfg: Config) -> str:
    return cfg.path or "config.json"


def _is_secret_key(key: str) -> bool:
    low = str(key or "").lower()
    if low.endswith("_env"):
        return False
    return any(part in low for part in SECRET_KEY_PARTS)


def _is_credential_field(key: str) -> bool:
    """判断键是否属于账号凭证字段（切换凭证方式时不能保留旧值）。"""
    low = str(key or "").lower()
    return (
        _is_secret_key(key)
        or low.endswith("_env")
        or low in {
            "profile", "profile_name", "credentials_file",
            "aliyun_config_file", "ak", "sk", "credential", "credentials",
        }
    )


# --------------------------------------------------------------------------- #
# 字段校验
# --------------------------------------------------------------------------- #
def _as_text(val: Any, label: str, max_len: int = 255, allow_empty: bool = False) -> str:
    if val is None:
        val = ""
    if not isinstance(val, (str, int, float)):
        raise SettingsError(f"{label} 必须是文本")
    text = str(val).strip()
    if not text and not allow_empty:
        raise SettingsError(f"{label} 不能为空")
    if len(text) > max_len:
        raise SettingsError(f"{label} 不能超过 {max_len} 个字符")
    return text


def _as_int(val: Any, label: str, lo: int, hi: int) -> int:
    if isinstance(val, bool) or val is None:
        raise SettingsError(f"{label} 必须是整数")
    try:
        num = int(str(val).strip())
    except (TypeError, ValueError) as e:
        raise SettingsError(f"{label} 必须是整数") from e
    if not (lo <= num <= hi):
        raise SettingsError(f"{label} 需在 {lo}~{hi} 之间")
    return num


def _as_date(val: Any, label: str) -> str:
    text = _as_text(val, label, 10)
    if not DATE_RE.match(text):
        raise SettingsError(f"{label} 格式应为 YYYY-MM-DD")
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as e:
        raise SettingsError(f"{label} 不是有效日期：{text}") from e
    return text


def _as_url(val: Any, label: str) -> str:
    text = _as_text(val, label, 512)
    if not text.startswith(("http://", "https://")):
        raise SettingsError(f"{label} 需以 http:// 或 https:// 开头")
    return text


def _normalize_dimensions(val: Any) -> List[str]:
    if isinstance(val, str):
        raw = [x.strip() for x in val.split(",") if x.strip()]
    elif isinstance(val, (list, tuple)):
        raw = [str(x).strip() for x in val if str(x).strip()]
    else:
        raise SettingsError("dimensions 必须是字符串数组")
    known = {d["code"] for d in DIMENSIONS}
    out: List[str] = []
    for code in raw:
        if code not in known:
            # 连接器运行期注册的维度也算合法
            from ..core.models import DIMENSION_NAMES

            if code not in DIMENSION_NAMES:
                raise SettingsError(f"不支持的维度：{code}")
        if code not in out:
            out.append(code)
    if not out:
        raise SettingsError("至少需要选择一个采集维度")
    return normalize_dimensions(out)


def _keep_or_new(val: Any, old_val: Any) -> Any:
    """敏感字段的新值：None / MASK 保持旧值；空串显式清空。"""
    if val is None:
        return old_val
    if isinstance(val, str) and val.strip() == MASK:
        return old_val
    if isinstance(val, str) and val.strip() == "":
        return ""
    return val


def _mask_value(value: Any) -> Any:
    return MASK if value not in (None, "") else ""


def _mask_mapping(data: Dict[str, Any]) -> Dict[str, Any]:
    """递归脱敏字典里的敏感键值。"""
    out: Dict[str, Any] = {}
    for key, value in (data or {}).items():
        if _is_secret_key(key):
            if isinstance(value, dict):
                out[key] = {str(k): MASK for k in value}
            else:
                out[key] = _mask_value(value)
        elif isinstance(value, dict):
            out[key] = _mask_mapping(value)
        else:
            out[key] = value
    return out


# --------------------------------------------------------------------------- #
# accounts
# --------------------------------------------------------------------------- #
def _read_accounts(cfg: Config) -> Dict[str, Any]:
    path = cfg.accounts_file
    if not path or not os.path.exists(path):
        return {"default": None, "accounts": {}}
    data = _read_json(path)
    accounts = data.get("accounts")
    if accounts is None:
        accounts = {}
    if not isinstance(accounts, dict):
        raise SettingsError("accounts.json 的 accounts 必须是对象")
    return {"default": data.get("default"), "accounts": accounts}


def _save_accounts(cfg: Config, data: Dict[str, Any]) -> None:
    out: Dict[str, Any] = {}
    if data.get("default"):
        out["default"] = data["default"]
    out["accounts"] = data.get("accounts") or {}
    _atomic_write_json(cfg.accounts_file, out)


def _connector_credential_modes(connector: str) -> List[str]:
    """读取连接器声明的凭证模式（``mode`` 列表）；未声明时用通用兜底。"""
    try:
        cls = get_connector_class(connector) if connector else None
    except Exception:  # noqa: BLE001 - 未知连接器交给兜底
        cls = None
    modes: List[str] = []
    for item in getattr(cls, "credential_modes", None) or []:
        code = item.get("mode") if isinstance(item, dict) else item
        code = str(code or "").strip()
        if code and code not in modes:
            modes.append(code)
    return modes or list(DEFAULT_CREDENTIAL_MODES)


def _account_mode(spec: Dict[str, Any], connector: str = "") -> str:
    """根据账号配置里已填的字段推断凭证模式（元数据驱动，不再对百炼特判）。"""
    spec = spec or {}
    modes = set(_connector_credential_modes(connector))

    def _has(*keys: str) -> bool:
        return any(spec.get(k) not in (None, "") for k in keys)

    if "env" in modes and _has("ak_env", "sk_env", "token_env"):
        return "env"
    if "ak_env" in modes and _has("access_key_id_env", "access_key_secret_env"):
        return "ak_env"
    if "profile" in modes and _has("profile"):
        return "profile"
    if "ini" in modes and _has("credentials_file"):
        return "ini"
    if "ak" in modes and _has("access_key_id", "access_key_secret"):
        return "ak"
    if "api_key_env" in modes and _has("api_key_env"):
        return "api_key_env"
    if "api_key" in modes and _has("api_key"):
        return "api_key"
    if "token_env" in modes and _has("token_env"):
        return "token_env"
    if "token" in modes and _has("token"):
        return "token"
    return "none"


def _mask_account(
    name: str, spec: Dict[str, Any], default_name: Optional[str]
) -> Dict[str, Any]:
    spec = spec or {}
    connector = str(spec.get("connector") or "aliyun_bailian")
    out: Dict[str, Any] = {
        "name": name,
        "connector": connector,
        "description": spec.get("description", ""),
        "region": spec.get("region", ""),
        "endpoint": spec.get("endpoint", ""),
        "credential_mode": _account_mode(spec, connector),
        "default": default_name == name,
    }
    # 阿里云表单兼容字段
    for key in (
        "ak_env", "sk_env", "token_env", "profile",
        "aliyun_config_file", "credentials_file", "profile_name",
        "api_key_env", "access_key_id_env", "access_key_secret_env",
        "session_token_env",
    ):
        out[key] = spec.get(key, "")
    for key in (
        "access_key_id", "access_key_secret", "security_token",
        "api_key", "token",
    ):
        out[key] = MASK if spec.get(key) else ""
    out["access_key_id_set"] = bool(spec.get("access_key_id"))
    out["access_key_secret_set"] = bool(spec.get("access_key_secret"))
    return out


def _validate_connector(name: str) -> str:
    try:
        cls = get_connector_class(name)
    except Exception as e:  # noqa: BLE001 - 转成设置错误，消息带可选值
        raise SettingsError(
            f"不支持的连接器：{name or '(空)'}，可选：{', '.join(list_connectors())}"
        ) from e
    return getattr(cls, "name", name)


def upsert_account(cfg: Config, name: Any, payload: Any) -> Dict[str, Any]:
    name = str(name or "").strip()
    if not ACCOUNT_NAME_RE.match(name):
        raise SettingsError("账号名需为 1~32 位字母、数字、下划线、点或短横线")
    if not isinstance(payload, dict):
        raise SettingsError("请求体必须是对象")
    payload = dict(payload)
    data = _read_accounts(cfg)
    old = dict(data["accounts"].get(name) or {})
    connector_raw = str(payload.get("connector") or old.get("connector") or "aliyun_bailian").strip()
    connector = _validate_connector(connector_raw)
    mode = str(payload.get("credential_mode") or "").strip().lower()
    if not mode:
        has_cred = any(
            payload.get(k) not in (None, "")
            for k in (
                "api_key", "api_key_env", "token", "token_env",
                "access_key_id", "access_key_secret", "security_token",
                "ak_env", "sk_env", "profile", "credentials_file",
                "access_key_id_env", "access_key_secret_env",
            )
        )
        mode = _account_mode(payload, connector) if has_cred else _account_mode(
            old, connector
        )
    if mode not in ACCOUNT_MODES:
        raise SettingsError(f"不支持的凭证方式：{mode}")
    allowed_modes = set(_connector_credential_modes(connector)) | {"none"}
    if mode not in allowed_modes:
        raise SettingsError(
            f"连接器 '{connector}' 不支持凭证方式：{mode}"
            f"（可选：{', '.join(sorted(allowed_modes - {'none'})) or 'none'}）"
        )

    spec: Dict[str, Any] = {"connector": connector}
    desc = _as_text(payload.get("description"), "备注说明", 200, allow_empty=True)
    if desc:
        spec["description"] = desc
    region = _as_text(payload.get("region"), "地域", 64, allow_empty=True)
    if region:
        spec["region"] = region
    endpoint = _as_text(payload.get("endpoint"), "接入点", 512, allow_empty=True)
    if not endpoint:
        endpoint = str(old.get("endpoint") or "")
    if endpoint:
        if not endpoint.startswith(("http://", "https://")):
            raise SettingsError("接入点需以 http:// 或 https:// 开头")
        spec["endpoint"] = endpoint

    # 按凭证模式写入对应字段——所有连接器共用同一套元数据驱动的处理逻辑，
    # 不再有 ``if connector == "aliyun_bailian"`` 之类的硬编码特判。
    if mode == "env":
        spec["ak_env"] = (
            _as_text(payload.get("ak_env"), "AK 环境变量名", 128, allow_empty=True)
            or DEFAULT_AK_ENV
        )
        spec["sk_env"] = (
            _as_text(payload.get("sk_env"), "SK 环境变量名", 128, allow_empty=True)
            or DEFAULT_SK_ENV
        )
        token_env = _as_text(
            payload.get("token_env"), "STS Token 环境变量名", 128, allow_empty=True
        )
        if token_env:
            spec["token_env"] = token_env
    elif mode == "ak_env":
        ak_id_env = _as_text(
            payload.get("access_key_id_env"), "AccessKey ID 环境变量名", 128, allow_empty=True
        )
        ak_secret_env = _as_text(
            payload.get("access_key_secret_env"),
            "AccessKey Secret 环境变量名",
            128,
            allow_empty=True,
        )
        if not ak_id_env:
            ak_id_env = str(old.get("access_key_id_env") or "")
        if not ak_secret_env:
            ak_secret_env = str(old.get("access_key_secret_env") or "")
        if not ak_id_env or not ak_secret_env:
            raise SettingsError(
                "AK 环境变量模式需要填写 access_key_id_env 和 access_key_secret_env"
            )
        spec["access_key_id_env"] = ak_id_env
        spec["access_key_secret_env"] = ak_secret_env
        token_env = _as_text(
            payload.get("session_token_env"),
            "Session Token 环境变量名",
            128,
            allow_empty=True,
        )
        if token_env:
            spec["session_token_env"] = token_env
    elif mode == "ak":
        ak_id = _keep_or_new(payload.get("access_key_id"), old.get("access_key_id"))
        ak_secret = _keep_or_new(
            payload.get("access_key_secret"), old.get("access_key_secret")
        )
        token = _keep_or_new(payload.get("security_token"), old.get("security_token"))
        if not ak_id or not ak_secret:
            raise SettingsError("AK 模式需要填写 AccessKey ID 和 AccessKey Secret")
        spec["access_key_id"] = ak_id
        spec["access_key_secret"] = ak_secret
        if token:
            spec["security_token"] = token
    elif mode == "profile":
        profile = _as_text(payload.get("profile"), "profile 名称", 128)
        spec["profile"] = profile
        cfg_file = _as_text(
            payload.get("aliyun_config_file"), "aliyun 配置文件路径", 512, allow_empty=True
        )
        if cfg_file:
            spec["aliyun_config_file"] = cfg_file
    elif mode == "ini":
        cred_file = _as_text(
            payload.get("credentials_file"), "credentials.ini 路径", 512
        )
        spec["credentials_file"] = cred_file
        pname = _as_text(
            payload.get("profile_name"), "profile 段名", 128, allow_empty=True
        )
        if pname:
            spec["profile_name"] = pname
    elif mode in ("api_key", "api_key_env"):
        api_key_env = _as_text(
            payload.get("api_key_env"), "API Key 环境变量名", 128, allow_empty=True
        )
        # 环境变量模式不继承旧的明文密钥（避免切换到 env 后仍残留明文）。
        old_api_key = old.get("api_key") if mode == "api_key" else None
        api_key = _keep_or_new(payload.get("api_key"), old_api_key)
        if not api_key_env and not api_key:
            raise SettingsError("API Key 模式需要填写 api_key_env 或 api_key")
        if api_key_env:
            spec["api_key_env"] = api_key_env
        if api_key:
            spec["api_key"] = api_key
    elif mode in ("token", "token_env"):
        token_env = _as_text(
            payload.get("token_env"), "Token 环境变量名", 128, allow_empty=True
        )
        # 环境变量模式不继承旧的明文 token。
        old_token = old.get("token") if mode == "token" else None
        token = _keep_or_new(payload.get("token"), old_token)
        if not token_env and not token:
            raise SettingsError("Token 模式需要填写 token_env 或 token")
        if token_env:
            spec["token_env"] = token_env
        if token:
            spec["token"] = token

    # 透传连接器专属的非凭证字段（organization_id / statement_file / metrics ...）
    for key, value in payload.items():
        if key in RESERVED_ACCOUNT_KEYS or key in ("description", "region", "endpoint"):
            continue
        if _is_credential_field(key):
            continue
        if value not in (None, ""):
            spec[key] = value
    # 保留旧账号里手工写的连接器专属字段（不覆盖刚写入的）
    for key, value in old.items():
        if key in ("connector", "description", "region", "endpoint"):
            continue
        if key in spec:
            continue
        if not _is_credential_field(key):
            spec[key] = value

    data["accounts"][name] = spec
    if not data.get("default") and data["accounts"]:
        data["default"] = name
    _save_accounts(cfg, data)
    return _mask_account(name, spec, data.get("default"))


def delete_account(cfg: Config, name: str) -> None:
    data = _read_accounts(cfg)
    if name not in data["accounts"]:
        raise SettingsError(f"账号不存在：{name}")
    data["accounts"].pop(name)
    if data.get("default") == name:
        data["default"] = next(iter(data["accounts"]), None)
    _save_accounts(cfg, data)


def set_default_account(cfg: Config, name: str) -> None:
    data = _read_accounts(cfg)
    if name not in data["accounts"]:
        raise SettingsError(f"账号不存在：{name}")
    data["default"] = name
    _save_accounts(cfg, data)


def describe_accounts(cfg: Config) -> List[Dict[str, Any]]:
    """列出账号的脱敏视图（供设置页/元数据接口使用）。"""
    data = _read_accounts(cfg)
    return [
        _mask_account(name, spec, data.get("default"))
        for name, spec in data["accounts"].items()
    ]


# --------------------------------------------------------------------------- #
# integrations
# --------------------------------------------------------------------------- #
def _validate_integration(
    name: str, spec: Any, old: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    if name not in list_integrations():
        raise SettingsError(
            f"业务出口 '{name}' 不存在，可选：{', '.join(list_integrations())}"
        )
    if not isinstance(spec, dict):
        raise SettingsError(f"业务出口 '{name}' 的配置必须是对象")
    old = old or {}
    out: Dict[str, Any] = dict(old)
    for key, value in spec.items():
        if value is None:
            continue
        if key == "enabled":
            out["enabled"] = bool(value)
            continue
        if _is_secret_key(key):
            if isinstance(value, dict):
                old_map = old.get(key) if isinstance(old.get(key), dict) else {}
                clean: Dict[str, Any] = {}
                for hk, hv in value.items():
                    if isinstance(hv, str) and hv.strip() == MASK:
                        if hk in old_map:
                            clean[str(hk)] = old_map[hk]
                        continue
                    clean[str(hk)] = hv
                if clean:
                    out[key] = clean
                continue
            kept = _keep_or_new(value, old.get(key))
            if kept in (None, ""):
                out.pop(key, None)
            else:
                out[key] = kept
            continue
        if key in ("url",):
            out[key] = _as_url(value, f"业务出口 '{name}' 的 URL")
        elif key in ("timeout", "batch_size"):
            out[key] = _as_int(value, f"业务出口 '{name}' 的 {key}", 1, 300 if key == "timeout" else 5000)
        elif key in ("path", "markdown_path", "sheet", "token_env", "api_key_env", "cost_center"):
            text = _as_text(value, f"业务出口 '{name}' 的 {key}", 512, allow_empty=True)
            if text:
                out[key] = text
            else:
                out.pop(key, None)
        elif value is not None:
            out[key] = value
    return out


def upsert_integration(cfg: Config, name: Any, payload: Any) -> Dict[str, Any]:
    name = str(name or "").strip()
    if name not in list_integrations():
        raise SettingsError(
            f"业务出口不存在：{name or '(空)'}，可选：{', '.join(list_integrations())}"
        )
    if not isinstance(payload, dict):
        raise SettingsError("请求体必须是对象")
    path = _config_path(cfg)
    current = _read_json(path) if os.path.exists(path) else config_template()
    integrations = current.get("integrations")
    if not isinstance(integrations, dict):
        integrations = {}
    integrations = dict(integrations)
    integrations[name] = _validate_integration(
        name, payload, integrations.get(name)
    )
    new_config = _apply_config_patch(current, {"integrations": integrations})
    _atomic_write_json(path, new_config)
    _reload_config(cfg, path)
    return get_settings(cfg)


def delete_integration(cfg: Config, name: str) -> Dict[str, Any]:
    if name not in list_integrations():
        raise SettingsError(f"业务出口不存在：{name}")
    path = _config_path(cfg)
    current = _read_json(path) if os.path.exists(path) else config_template()
    integrations = current.get("integrations")
    if not isinstance(integrations, dict):
        integrations = {}
    integrations = dict(integrations)
    spec = dict(integrations.get(name) or {})
    spec["enabled"] = False
    integrations[name] = spec
    new_config = _apply_config_patch(current, {"integrations": integrations})
    _atomic_write_json(path, new_config)
    _reload_config(cfg, path)
    return get_settings(cfg)


# --------------------------------------------------------------------------- #
# 读写 config
# --------------------------------------------------------------------------- #
def _apply_config_patch(current: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    """把前端提交的 patch 校验后合并进现有 config（保留未知字段）。"""
    if not isinstance(patch, dict):
        raise SettingsError("config 必须是对象")
    out = json.loads(json.dumps(current or {}))
    if not isinstance(out.get("integrations"), dict):
        out["integrations"] = {}
    if not isinstance(out.get("connectors"), dict):
        out["connectors"] = {}

    # 旧版百炼兼容字段（顶层扁平键由 accounts.connector_options 读取）
    if "region" in patch:
        out["region"] = _as_text(patch["region"], "地域 (region)", 64)
    if "endpoint" in patch:
        ep = _as_text(patch["endpoint"], "接入点 (endpoint)", 512, allow_empty=True)
        if ep and not ep.startswith(("http://", "https://")):
            raise SettingsError("接入点 (endpoint) 需以 http:// 或 https:// 开头")
        out["endpoint"] = ep or None
    if "locale" in patch:
        out["locale"] = _as_text(patch["locale"], "语言 (locale)", 32)
    if "top_num" in patch:
        out["top_num"] = _as_int(patch["top_num"], "TopN 分组数", 1, 20)
    if "dimensions" in patch:
        out["dimensions"] = _normalize_dimensions(patch["dimensions"])
    if "granularity" in patch:
        g = str(patch["granularity"] or "").strip().upper()
        if g not in GRANULARITIES:
            raise SettingsError(f"默认粒度只能是 {' / '.join(GRANULARITIES)}")
        out["granularity"] = g
    if "data_start_date" in patch:
        out["data_start_date"] = _as_date(patch["data_start_date"], "数据起始日")
    if "max_span_days" in patch:
        out["max_span_days"] = _as_int(patch["max_span_days"], "单次最大跨度（天）", 1, 31)
    if "max_span_months" in patch:
        out["max_span_months"] = _as_int(
            patch["max_span_months"], "单次最大跨度（月）", 1, 12
        )
    if "max_drill_calls" in patch:
        out["max_drill_calls"] = _as_int(
            patch["max_drill_calls"], "明细下钻请求预算", 1, 2000
        )
    if "db_path" in patch:
        out["db_path"] = _as_text(patch["db_path"], "数据库路径 (db_path)", 512)
    if "accounts_file" in patch:
        out["accounts_file"] = _as_text(patch["accounts_file"], "账号文件 (accounts_file)", 512)
    if "server" in patch:
        srv = patch["server"]
        if not isinstance(srv, dict):
            raise SettingsError("server 必须是对象")
        cur_srv = out.get("server") if isinstance(out.get("server"), dict) else {}
        merged = dict(cur_srv)
        if "host" in srv:
            merged["host"] = _as_text(srv["host"], "监听地址 (host)", 128)
        if "port" in srv:
            merged["port"] = _as_int(srv["port"], "监听端口 (port)", 1, 65535)
        out["server"] = merged
    if "connectors" in patch:
        connectors = patch["connectors"]
        if not isinstance(connectors, dict):
            raise SettingsError("connectors 必须是对象（连接器名 -> 默认参数）")
        cleaned_connectors: Dict[str, Any] = dict(out.get("connectors") or {})
        for cname, cspec in connectors.items():
            canonical = _validate_connector(str(cname))
            if not isinstance(cspec, dict):
                raise SettingsError(f"连接器 '{cname}' 的默认参数必须是对象")
            clean_spec = dict(cleaned_connectors.get(canonical) or {})
            for key, value in cspec.items():
                if _is_secret_key(key):
                    raise SettingsError(
                        f"连接器 '{cname}' 的默认参数不允许包含凭证字段：{key}"
                    )
                if value is None:
                    clean_spec.pop(key, None)
                else:
                    clean_spec[key] = value
            cleaned_connectors[canonical] = clean_spec
        out["connectors"] = cleaned_connectors
    if "integrations" in patch:
        integrations = patch["integrations"]
        if not isinstance(integrations, dict):
            raise SettingsError("integrations 必须是对象（名称 -> 配置）")
        cleaned_integrations: Dict[str, Any] = dict(out.get("integrations") or {})
        for iname, ispec in integrations.items():
            cleaned_integrations[str(iname)] = _validate_integration(
                str(iname), ispec, cleaned_integrations.get(str(iname))
            )
        out["integrations"] = cleaned_integrations
    return out


def _reload_config(cfg: Config, path: str) -> None:
    fresh = Config.load(path)
    cfg.data.clear()
    cfg.data.update(fresh.data)
    cfg.path = fresh.path


def update_config(cfg: Config, patch: Dict[str, Any]) -> Dict[str, Any]:
    path = _config_path(cfg)
    current = _read_json(path) if os.path.exists(path) else config_template()
    new_config = _apply_config_patch(current, patch)
    _atomic_write_json(path, new_config)
    _reload_config(cfg, path)
    return get_settings(cfg)


# --------------------------------------------------------------------------- #
# 读取视图
# --------------------------------------------------------------------------- #
def get_settings(cfg: Config) -> Dict[str, Any]:
    config_view = json.loads(json.dumps(cfg.data))
    # 旧版百炼采集表单的展示兜底：用连接器自身声明的默认值填充未配置项
    try:
        aliyun_cls = get_connector_class("aliyun_bailian")
        aliyun_defaults = dict(getattr(aliyun_cls, "default_options", {}) or {})
        aliyun_dims = list(getattr(aliyun_cls, "default_dimensions", []) or [])
        caps = dict(getattr(aliyun_cls, "capabilities", {}) or {})
    except Exception:  # noqa: BLE001 - 连接器缺失时不做兜底
        aliyun_defaults, aliyun_dims, caps = {}, [], {}
    for key, fallback in (
        ("region", aliyun_defaults.get("region", "cn-beijing")),
        ("locale", aliyun_defaults.get("locale", "zh-CN")),
        ("top_num", aliyun_defaults.get("top_num", 20)),
        ("max_span_days", aliyun_defaults.get("max_span_days", 31)),
        ("max_span_months", aliyun_defaults.get("max_span_months", 12)),
        ("max_drill_calls", aliyun_defaults.get("max_drill_calls", 60)),
        ("data_start_date", caps.get("data_start_date") or ""),
    ):
        if config_view.get(key) in (None, ""):
            config_view[key] = fallback
    if not config_view.get("dimensions"):
        config_view["dimensions"] = aliyun_dims or ["API_KEY_DETAIL"]
    integrations = config_view.get("integrations")
    if isinstance(integrations, dict):
        config_view["integrations"] = {
            k: _mask_mapping(v) if isinstance(v, dict) else v
            for k, v in integrations.items()
        }
    acc = _read_accounts(cfg)
    accounts = [
        _mask_account(name, spec, acc.get("default"))
        for name, spec in acc["accounts"].items()
    ]
    return {
        "config": config_view,
        "accounts": accounts,
        "default_account": acc.get("default"),
        "meta": {
            "config_file": os.path.abspath(_config_path(cfg)),
            "accounts_file": os.path.abspath(cfg.accounts_file),
            "db_path": os.path.abspath(cfg.db_path),
            "dimensions": DIMENSIONS,
            "granularities": GRANULARITIES,
            "connectors": list_connectors(),
            "integrations": [
                {
                    "name": name,
                    "label": getattr(INTEGRATIONS.get(name), "label", name),
                    "required_options": list(
                        getattr(INTEGRATIONS.get(name), "required_options", []) or []
                    ),
                }
                for name in list_integrations()
            ],
            "default_granularity": (cfg.get("granularity") or "DAY").upper(),
            "default_region": DEFAULTS.get("region") or "cn-beijing",
            "default_ak_env": DEFAULT_AK_ENV,
            "default_sk_env": DEFAULT_SK_ENV,
            # 连接器 -> 可用凭证模式（前端据此渲染凭证方式下拉框，避免硬编码）
            "connector_credential_modes": {
                name: _connector_credential_modes(name) for name in list_connectors()
            },
        },
    }


__all__ = [
    "MASK",
    "SettingsError",
    "get_settings",
    "update_config",
    "upsert_account",
    "delete_account",
    "set_default_account",
    "describe_accounts",
    "upsert_integration",
    "delete_integration",
]
