# -*- coding: utf-8 -*-
"""可视化系统设置：读写 config.json / accounts.json，并对敏感字段脱敏。

面板（前端）通过 /api/settings 读写这里的视图。约定：
  - 密钥、Webhook 请求头等敏感值在 GET 时返回掩码 ``MASK``；
  - 提交时若字段值仍等于 ``MASK``，表示「保持不变」，后端保留旧值；
  - 提交空字符串表示「清空该项」。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from typing import Any, Dict, List, Optional

from .accounting import list_sink_types
from .config import DEFAULTS, Config, config_template
from .models import DIMENSIONS, DIMENSION_NAMES, GRANULARITIES, normalize_dimensions

MASK = "••••••"
ACCOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,32}$")
SINK_NAME_RE = ACCOUNT_NAME_RE
ACCOUNT_MODES = ("env", "ak", "profile", "ini", "none")
SINK_FILE_TYPES = ("csv", "jsonl")

DEFAULT_AK_ENV = "ALIBABA_CLOUD_ACCESS_KEY_ID"
DEFAULT_SK_ENV = "ALIBABA_CLOUD_ACCESS_KEY_SECRET"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class SettingsError(ValueError):
    """配置校验失败。"""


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
    out: List[str] = []
    for code in raw:
        if code not in DIMENSION_NAMES:
            raise SettingsError(f"不支持的维度：{code}")
        if code not in out:
            out.append(code)
    if not out:
        raise SettingsError("至少需要选择一个采集维度")
    # 三维度同时采集 = 同一笔钱拆成三套对不上的明细，统一合并为复合维度
    return normalize_dimensions(out)


# --------------------------------------------------------------------------- #
# sinks
# --------------------------------------------------------------------------- #
def _validate_sink(name: str, spec: Any, old: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if not SINK_NAME_RE.match(name or ""):
        raise SettingsError(
            "输出端名称需为 1~32 位字母、数字、下划线、点或短横线"
        )
    if not isinstance(spec, dict):
        raise SettingsError(f"输出端 '{name}' 的配置必须是对象")
    old = old or {}
    stype = str(spec.get("type") or "").strip().lower()
    if not stype:
        stype = old.get("type", "")
    if stype not in list_sink_types():
        raise SettingsError(
            f"输出端 '{name}' 的类型不支持：{stype or '(空)'}，"
            f"可选：{', '.join(list_sink_types())}"
        )
    out: Dict[str, Any] = {"type": stype}
    if stype in SINK_FILE_TYPES:
        out["path"] = _as_text(spec.get("path"), f"输出端 '{name}' 的文件路径", 512)
    elif stype == "webhook":
        out["url"] = _as_url(spec.get("url"), f"输出端 '{name}' 的 URL")
        old_headers = old.get("headers") if isinstance(old.get("headers"), dict) else {}
        headers = spec.get("headers")
        if headers is not None:
            if not isinstance(headers, dict):
                raise SettingsError(f"输出端 '{name}' 的 headers 必须是对象")
            clean: Dict[str, str] = {}
            for k, v in headers.items():
                key = str(k).strip()
                if not key:
                    continue
                val = "" if v is None else str(v)
                if val == MASK:
                    if key not in old_headers:
                        continue
                    val = str(old_headers[key])
                clean[key] = val
            if clean:
                out["headers"] = clean
        elif old_headers:
            out["headers"] = old_headers
        timeout = spec.get("timeout")
        if timeout not in (None, ""):
            out["timeout"] = _as_int(timeout, f"输出端 '{name}' 的超时秒数", 1, 300)
        elif old.get("timeout") not in (None, ""):
            out["timeout"] = old["timeout"]
    return out


def _mask_sink(spec: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(spec or {})
    headers = out.get("headers")
    if isinstance(headers, dict):
        out["headers"] = {str(k): MASK for k in headers}
        out["headers_masked"] = True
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


def _account_mode(spec: Dict[str, Any]) -> str:
    if spec.get("access_key_id") or spec.get("access_key_secret"):
        return "ak"
    if spec.get("ak_env") or spec.get("sk_env") or spec.get("token_env"):
        return "env"
    if spec.get("profile"):
        return "profile"
    if spec.get("credentials_file"):
        return "ini"
    return "none"


def _mask_account(name: str, spec: Dict[str, Any], default_name: Optional[str]) -> Dict[str, Any]:
    spec = spec or {}
    return {
        "name": name,
        "description": spec.get("description", ""),
        "region": spec.get("region", ""),
        "endpoint": spec.get("endpoint", ""),
        "credential_mode": _account_mode(spec),
        "ak_env": spec.get("ak_env", ""),
        "sk_env": spec.get("sk_env", ""),
        "token_env": spec.get("token_env", ""),
        "profile": spec.get("profile", ""),
        "aliyun_config_file": spec.get("aliyun_config_file", ""),
        "credentials_file": spec.get("credentials_file", ""),
        "profile_name": spec.get("profile_name", ""),
        "access_key_id": MASK if spec.get("access_key_id") else "",
        "access_key_secret": MASK if spec.get("access_key_secret") else "",
        "security_token": MASK if spec.get("security_token") else "",
        "access_key_id_set": bool(spec.get("access_key_id")),
        "access_key_secret_set": bool(spec.get("access_key_secret")),
        "default": default_name == name,
    }


def _keep_or_new(val: Any, old_val: Any) -> str:
    """决定敏感字段的新值。

    - ``None``（本次没提交这个字段）-> 保留旧值，避免编辑其它字段时误删密钥；
    - 掩码 ``••••••``（原样回传）-> 保留旧值；
    - 空串 -> 显式清空该项。
    """
    if val is None:
        return str(old_val or "")
    text = str(val).strip()
    if text == MASK:
        return str(old_val or "")
    return text


def upsert_account(cfg: Config, name: Any, payload: Any) -> Dict[str, Any]:
    name = str(name or "").strip()
    if not ACCOUNT_NAME_RE.match(name):
        raise SettingsError("账号名需为 1~32 位字母、数字、下划线、点或短横线")
    if not isinstance(payload, dict):
        raise SettingsError("请求体必须是对象")

    data = _read_accounts(cfg)
    old = data["accounts"].get(name) or {}
    mode = str(payload.get("credential_mode") or "").strip().lower()
    if not mode:
        mode = _account_mode(payload)
    if mode not in ACCOUNT_MODES:
        raise SettingsError(f"不支持的凭证方式：{mode}")

    spec: Dict[str, Any] = {}
    desc = _as_text(payload.get("description"), "备注说明", 200, allow_empty=True)
    if desc:
        spec["description"] = desc
    region = _as_text(payload.get("region"), "地域", 64, allow_empty=True)
    if region:
        spec["region"] = region
    endpoint = _as_text(payload.get("endpoint"), "接入点", 512, allow_empty=True)
    if not endpoint:
        # 看板表单没有接入点输入框，编辑账号时要保住手工写进 accounts.json 的值
        endpoint = str(old.get("endpoint") or "")
    if endpoint:
        if not endpoint.startswith(("http://", "https://")):
            raise SettingsError("接入点需以 http:// 或 https:// 开头")
        spec["endpoint"] = endpoint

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
    elif mode == "ak":
        ak_id = _keep_or_new(payload.get("access_key_id"), old.get("access_key_id"))
        ak_secret = _keep_or_new(payload.get("access_key_secret"), old.get("access_key_secret"))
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
        cred_file = _as_text(payload.get("credentials_file"), "credentials.ini 路径", 512)
        spec["credentials_file"] = cred_file
        pname = _as_text(payload.get("profile_name"), "profile 段名", 128, allow_empty=True)
        if pname:
            spec["profile_name"] = pname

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


# --------------------------------------------------------------------------- #
# 读写 config
# --------------------------------------------------------------------------- #
def _apply_config_patch(current: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    """把前端提交的 patch 校验后合并进现有 config（保留未知字段）。"""
    if not isinstance(patch, dict):
        raise SettingsError("config 必须是对象")
    out = json.loads(json.dumps(current or {}))
    if not isinstance(out.get("sinks"), dict):
        out["sinks"] = {}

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
    if "sinks" in patch:
        sinks = patch["sinks"]
        if not isinstance(sinks, dict):
            raise SettingsError("sinks 必须是对象（名称 -> 配置）")
        cleaned: Dict[str, Any] = {}
        for sname, sspec in sinks.items():
            cleaned[str(sname)] = _validate_sink(str(sname), sspec, out["sinks"].get(sname))
        out["sinks"] = cleaned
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


def upsert_sink(cfg: Config, name: Any, payload: Any) -> Dict[str, Any]:
    name = str(name or "").strip()
    if not isinstance(payload, dict):
        raise SettingsError("请求体必须是对象")
    path = _config_path(cfg)
    current = _read_json(path) if os.path.exists(path) else config_template()
    sinks = current.get("sinks")
    if not isinstance(sinks, dict):
        sinks = {}
    sinks = dict(sinks)
    sinks[name] = _validate_sink(name, payload, sinks.get(name))
    new_config = _apply_config_patch(current, {"sinks": sinks})
    _atomic_write_json(path, new_config)
    _reload_config(cfg, path)
    return get_settings(cfg)


def delete_sink(cfg: Config, name: str) -> Dict[str, Any]:
    path = _config_path(cfg)
    current = _read_json(path) if os.path.exists(path) else config_template()
    sinks = current.get("sinks")
    if not isinstance(sinks, dict) or name not in sinks:
        raise SettingsError(f"输出端不存在：{name}")
    new_sinks = {k: v for k, v in sinks.items() if k != name}
    new_config = _apply_config_patch(current, {"sinks": new_sinks})
    _atomic_write_json(path, new_config)
    _reload_config(cfg, path)
    return get_settings(cfg)


# --------------------------------------------------------------------------- #
# 读取视图
# --------------------------------------------------------------------------- #
def get_settings(cfg: Config) -> Dict[str, Any]:
    config_view = json.loads(json.dumps(cfg.data))
    raw_sinks = config_view.get("sinks")
    if not isinstance(raw_sinks, dict):
        raw_sinks = {}
    config_view["sinks"] = {k: _mask_sink(v) for k, v in raw_sinks.items()}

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
            "sink_types": list_sink_types(),
            "default_region": DEFAULTS.get("region"),
            "default_ak_env": DEFAULT_AK_ENV,
            "default_sk_env": DEFAULT_SK_ENV,
        },
    }
