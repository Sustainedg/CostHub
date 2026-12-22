#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""账号（数据源接入点）配置与凭证解析。

一个「账号」= 一个数据源的接入点（阿里云 RAM 子账号、OpenAI 组织、
AWS IAM 用户、Stripe 账号、某个 SaaS 的账单文件夹……）。
连接器按账号名去取自己的凭证。

配置文件 `accounts.json` 形如::

{
  "default": "prod",
  "accounts": {
    "prod": {
      "description": "阿里云 RAM 子账号 - 生产",
      "connector": "aliyun_bailian",
      "ak_env": "ALIBABA_CLOUD_ACCESS_KEY_ID",
      "sk_env": "ALIBABA_CLOUD_ACCESS_KEY_SECRET",
      "region": "cn-beijing"
    },
    "ds": {
      "description": "DeepSeek 开放平台",
      "connector": "deepseek",
      "api_key_env": "DEEPSEEK_API_KEY"
    },
    "oa": {
      "connector": "openai",
      "api_key_env": "OPENAI_API_KEY",
      "organization_id": "org-xxxx"
    },
    "aws": {
      "connector": "aws",
      "access_key_id_env": "AWS_ACCESS_KEY_ID",
      "access_key_secret_env": "AWS_SECRET_ACCESS_KEY",
      "region": "us-east-1"
    },
    "saas": {
      "connector": "saas",
      "statements_dir": "statements"
    }
  }
}

凭证解析由账号的 ``connector`` 委托给对应连接器插件完成：
  * 通用连接器默认支持 api_key/api_key_env、token/token_env、通用 AK/SK；
  * 云厂商专属凭证链（例如阿里云的 profile / credentials_file）由该连接器
    覆盖 ``BaseConnector.resolve_credentials`` 实现；
  * 本地文件型连接器可声明 ``requires_credentials = False``。

**永远不要把明文密钥写进 accounts.json 并提交到版本库。**
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, List, Optional

from .connectors import get_connector_class
from .connectors.base import BaseConnector
from .core.errors import CostHubError, CredentialError

DEFAULT_ACCOUNTS_FILE = "accounts.json"

# 账号配置里的元字段，不透传给连接器 options
RESERVED_ACCOUNT_KEYS = {"description", "connector"}
# 凭证字段（由连接器自己的 resolve_credentials 解析），不会透传给 options
CREDENTIAL_KEYS = {
    "api_key",
    "token",
    "secret_key",
    "access_key_id",
    "access_key_secret",
    "security_token",
    "session_token",
    "profile",
    "profile_name",
    "credentials_file",
    "aliyun_config_file",
    "ak",
    "sk",
    "secret",
    "credential",
    "credentials",
}
# 旧版全局连接器默认键（仅 aliyun_bailian 为向后兼容读取）
LEGACY_CONNECTOR_KEYS = (
    "region",
    "endpoint",
    "locale",
    "top_num",
    "dimensions",
    "dimension",
    "max_span_days",
    "max_span_months",
    "include_history",
    "data_start_date",
)


class AccountError(CostHubError):
    """账号配置或凭证解析失败。"""


# --------------------------------------------------------------------------- #
# 配置文件
# --------------------------------------------------------------------------- #
def load_accounts_file(path: str) -> Optional[Dict[str, Any]]:
    """读取 accounts.json；文件不存在返回 None。"""
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        raise AccountError(f"账号配置文件解析失败（{path}）: {e}") from e
    if not isinstance(data, dict):
        raise AccountError(f"账号配置文件格式错误（{path}）：顶层必须是对象")
    if not isinstance(data.get("accounts", {}), dict):
        raise AccountError(f"账号配置文件格式错误（{path}）：accounts 必须是对象")
    return data


def account_names(cfg: Optional[Dict[str, Any]]) -> List[str]:
    """列出配置里的全部账号名；没有配置时返回空列表。"""
    if not cfg:
        return []
    return list((cfg.get("accounts") or {}).keys())


def default_account_name(cfg: Optional[Dict[str, Any]]) -> Optional[str]:
    """返回默认账号名：显式 ``default`` 优先，仅一个账号时取它，否则 None。"""
    if not cfg:
        return None
    name = cfg.get("default")
    if name:
        return name
    names = account_names(cfg)
    return names[0] if len(names) == 1 else None


def get_account_spec(cfg: Dict[str, Any], name: str) -> Dict[str, Any]:
    """取指定账号的配置对象；账号不存在或格式不对抛 :class:`AccountError`。"""
    accounts = cfg.get("accounts") or {}
    if name not in accounts:
        raise AccountError(
            f"账号配置里没有 '{name}'。可用账号: {', '.join(account_names(cfg)) or '(空)'}"
        )
    spec = accounts[name]
    if not isinstance(spec, dict):
        raise AccountError(f"账号 '{name}' 的配置必须是对象")
    return spec


def accounts_template() -> Dict[str, Any]:
    """accounts.json 模板（不含任何真实密钥）。"""
    return {
        "default": "prod",
        "accounts": {
            "prod": {
                "description": "阿里云 RAM 子账号 - 生产（只读账单）",
                "connector": "aliyun_bailian",
                "ak_env": "ALIBABA_CLOUD_ACCESS_KEY_ID",
                "sk_env": "ALIBABA_CLOUD_ACCESS_KEY_SECRET",
                "region": "cn-beijing",
            },
            "ds": {
                "description": "DeepSeek 开放平台",
                "connector": "deepseek",
                "api_key_env": "DEEPSEEK_API_KEY",
            },
            "oa": {
                "description": "OpenAI 组织",
                "connector": "openai",
                "api_key_env": "OPENAI_API_KEY",
                "organization_id": "org-xxxxxxxx",
            },
            "aws": {
                "description": "AWS IAM 用户",
                "connector": "aws",
                "access_key_id_env": "AWS_ACCESS_KEY_ID",
                "access_key_secret_env": "AWS_SECRET_ACCESS_KEY",
                "region": "us-east-1",
            },
            "st": {
                "description": "Stripe 账号",
                "connector": "stripe",
                "api_key_env": "STRIPE_API_KEY",
            },
            "saas": {
                "description": "SaaS 手工账单目录",
                "connector": "saas",
                "statements_dir": "statements",
            },
        },
    }


def write_template(path: str, overwrite: bool = False) -> str:
    """写出 accounts.json 模板；已存在且未指定 overwrite 时不覆盖。"""
    if os.path.exists(path) and not overwrite:
        raise AccountError(f"{path} 已存在，未覆盖（如需覆盖请先删除该文件）")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(accounts_template(), f, ensure_ascii=False, indent=2)
        f.write("\n")
    return path


# --------------------------------------------------------------------------- #
# 凭证解析（委托连接器插件）
# --------------------------------------------------------------------------- #
def _connector_class(connector: str) -> Optional[type]:
    """按名字取连接器类；空名字返回 None。未知连接器抛 ConnectorError。"""
    if not connector:
        return None
    return get_connector_class(connector)


def resolve_credentials(spec: Dict[str, Any], name: str = "") -> Dict[str, Any]:
    """按账号的 ``connector`` 委托给对应连接器解析凭证。

    返回扁平 dict（至少含不含密钥的 ``source`` 说明）；连接器未实现专属解析时
    使用 ``BaseConnector.resolve_credentials`` 的通用 API Key / token / AK+SK 规则。
    凭证解析失败抛 :class:`AccountError`（保留底层 ``CredentialError`` 因果链）。
    """
    spec = spec or {}
    connector = str(spec.get("connector") or "").strip()
    try:
        if connector:
            cls = get_connector_class(connector)
            return cls.resolve_credentials(spec, name)
        try:
            return BaseConnector.resolve_credentials(spec, name)
        except CredentialError:
            return {"source": "无需凭证（未指定连接器且未配置凭证）"}
    except AccountError:
        raise
    except CredentialError as e:
        raise AccountError(str(e)) from e
    except Exception as e:  # noqa: BLE001 - 未知连接器等，保留因果链
        raise AccountError(f"账号 '{name}' 凭证解析失败: {e}") from e


def resolve_aliyun_credentials(spec: Dict[str, Any], name: str = "") -> Dict[str, Any]:
    """兼容旧接口：委托给 aliyun_bailian 连接器的凭证解析。

    失败抛 :class:`AccountError`，并保留底层异常因果链。
    """
    try:
        cls = get_connector_class("aliyun_bailian")
        return cls.resolve_credentials(spec or {}, name)
    except CredentialError as e:
        raise AccountError(str(e)) from e
    except Exception as e:  # noqa: BLE001 - 保留因果链
        raise AccountError(f"账号 '{name}' 凭证解析失败: {e}") from e


def _is_credential_key(key: str) -> bool:
    """判断账号配置键是否属于凭证/元字段（不透传给连接器 options）。"""
    k = str(key or "")
    low = k.lower()
    if k in RESERVED_ACCOUNT_KEYS:
        return True
    if k in CREDENTIAL_KEYS or low in CREDENTIAL_KEYS:
        return True
    if low.endswith("_env"):
        return True
    return any(
        part in low for part in ("secret", "token", "api_key", "credential")
    )


def _connector_config_defaults(
    config: Optional[Dict[str, Any]], connector: str
) -> Dict[str, Any]:
    """读取某连接器的配置默认值。

    优先级（低到高）：连接器类 default_options < 旧版全局 connector 分节
    （仅 ``aliyun_bailian`` 兼容读取）< ``config.json`` 的 ``connectors.<name>`` 分节。
    这些默认值随后会被账号配置里的同名字段覆盖。
    """
    cfg = config or {}
    out: Dict[str, Any] = {}
    if connector == "aliyun_bailian":
        section = cfg.get("connector")
        if isinstance(section, dict):
            out.update(section)
        for key in LEGACY_CONNECTOR_KEYS:
            if key in cfg and cfg[key] is not None:
                out[key] = cfg[key]
    sections = cfg.get("connectors")
    if isinstance(sections, dict):
        sec = sections.get(connector)
        if isinstance(sec, dict):
            out.update(sec)
    return out


def connector_options(
    spec: Dict[str, Any],
    name: str = "",
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """把账号配置 + 连接器默认参数 + 配置默认值合成连接器 options。

    优先级（低到高）：连接器 ``default_options`` < ``connectors.<name>`` 配置
    < 账号里的非凭证字段（任意连接器专属 key 都透传，不再依赖共享白名单）。
    无论哪种连接器，凭证都由该连接器自己的 ``resolve_credentials`` 解析，
    不会因为账号里出现 ``access_key_id`` 就被误判成某个平台。
    凭证缺失或解析失败抛 :class:`AccountError`。
    """
    spec = spec or {}
    connector = str(spec.get("connector") or "").strip()
    cls = None
    if connector:
        try:
            cls = _connector_class(connector)
        except Exception:  # noqa: BLE001 - 交给 resolve_credentials 报明确错误
            cls = None  # 让后续 resolve_credentials / create_connector 报明确错误
    canonical = getattr(cls, "name", "") if cls is not None else connector

    options: Dict[str, Any] = {}
    if cls is not None:
        options.update(dict(getattr(cls, "default_options", {}) or {}))
    options.update(_connector_config_defaults(config, canonical))

    for key, value in spec.items():
        if _is_credential_key(key):
            continue
        if value is None:
            continue
        options[key] = value

    nested = spec.get("options")
    if isinstance(nested, dict):
        for key, value in nested.items():
            if _is_credential_key(key):
                continue
            if value is not None:
                options[key] = value

    options["credentials"] = resolve_credentials(spec, name)
    options["account"] = name
    return options


# --------------------------------------------------------------------------- #
# 展示
# --------------------------------------------------------------------------- #
def describe_account(spec: Dict[str, Any]) -> str:
    """给账号列表用的一行描述（不含密钥）。"""
    bits = []
    if spec.get("description"):
        bits.append(spec["description"])
    if spec.get("connector"):
        bits.append(f"connector={spec['connector']}")
    if spec.get("access_key_id"):
        # 只说明「配了明文 AK」，不回显任何前缀（前缀也属于凭证片段）。
        bits.append("AK=已配置")
    if spec.get("ak_env") or spec.get("sk_env"):
        bits.append(f"env={spec.get('ak_env') or ''}/{spec.get('sk_env') or ''}")
    if spec.get("api_key_env"):
        bits.append(f"env={spec['api_key_env']}")
    if spec.get("profile"):
        bits.append(f"profile={spec['profile']}")
    if spec.get("credentials_file"):
        bits.append(f"ini={spec['credentials_file']}")
    if spec.get("region"):
        bits.append(f"region={spec['region']}")
    return " | ".join(bits) if bits else "(空配置)"


def check_credentials(
    cfg: Optional[Dict[str, Any]], names: Optional[List[str]] = None
) -> List[Dict[str, Any]]:
    """逐个账号检查凭证是否可用（只回报来源，不打印密钥）。"""
    out = []
    for name in names or account_names(cfg):
        spec = get_account_spec(cfg or {}, name)
        row: Dict[str, Any] = {
            "name": name,
            "connector": spec.get("connector") or "",
            "description": describe_account(spec),
        }
        try:
            cred = resolve_credentials(spec, name)
            row["ok"] = True
            row["source"] = cred.get("source", "")
            row["ak_configured"] = bool(cred.get("access_key_id"))
        except AccountError as e:
            row["ok"] = False
            row["source"] = str(e).splitlines()[0]
        out.append(row)
    return out


def print_accounts(cfg: Optional[Dict[str, Any]], path: str) -> None:
    """打印账号清单（不打印任何密钥）。"""
    if not cfg:
        print(f"未找到账号配置文件 {path}", file=sys.stderr)
        print(
            "可用做法：\n"
            f"  1) cp accounts.example.json {DEFAULT_ACCOUNTS_FILE} 然后填写；\n"
            "  2) 每个账号用 connector 指定连接器，并按该连接器声明的凭证字段配置环境变量。",
            file=sys.stderr,
        )
        return
    default = default_account_name(cfg)
    print(f"账号配置文件: {path}    默认账号: {default or '(未指定)'}")
    print("-" * 72)
    for row in check_credentials(cfg):
        flag = "OK  " if row["ok"] else "FAIL"
        print(f"[{flag}] {row['name']}: {row['description']}")
        print(f"         凭证来源: {row['source']}")
        if row.get("ak_configured"):
            print("         AK: (已配置)")


__all__ = [
    "AccountError",
    "DEFAULT_ACCOUNTS_FILE",
    "load_accounts_file",
    "account_names",
    "default_account_name",
    "get_account_spec",
    "accounts_template",
    "write_template",
    "resolve_credentials",
    "resolve_aliyun_credentials",
    "connector_options",
    "describe_account",
    "check_credentials",
    "print_accounts",
]
