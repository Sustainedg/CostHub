#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阿里云账号（凭证）配置与解析。

一个账号（account）就是一个阿里云主账号或 RAM 子账号，用它来拉百炼账单。
配置文件 `accounts.json` 形如：

{
  "default": "prod",
  "accounts": {
    "prod": {
      "description": "主账号 - 生产",
      "ak_env": "BAILIAN_AK_PROD",
      "sk_env": "BAILIAN_SK_PROD",
      "region": "cn-beijing"
    },
    "sub": {
      "description": "RAM 子账号 - 查账单",
      "profile": "bailian-billing",      // aliyun CLI 的 ~/.aliyun/config.json 里的 profile 名
      "region": "cn-beijing"
    }
  }
}

单个账号内按以下优先级取凭证：
  1) access_key_id / access_key_secret  —— 明文写在 accounts.json（不推荐，会进版本库）
  2) ak_env / sk_env 指定的环境变量     —— 默认 ALIBABA_CLOUD_ACCESS_KEY_ID / _SECRET（推荐）
  3) profile                           —— 复用 aliyun CLI（~/.aliyun/config.json）的 profile
  4) credentials_file (+ profile_name)  —— 复用 SDK 的 credentials.ini
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, List, Optional

DEFAULT_ACCOUNTS_FILE = "accounts.json"
DEFAULT_AK_ENV = "ALIBABA_CLOUD_ACCESS_KEY_ID"
DEFAULT_SK_ENV = "ALIBABA_CLOUD_ACCESS_KEY_SECRET"


class AccountError(Exception):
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
        raise AccountError(f"账号配置文件解析失败（{path}）: {e}")
    if not isinstance(data, dict):
        raise AccountError(f"账号配置文件格式错误（{path}）：顶层必须是对象")
    if not isinstance(data.get("accounts", {}), dict):
        raise AccountError(f"账号配置文件格式错误（{path}）：accounts 必须是对象")
    return data


def account_names(cfg: Optional[Dict[str, Any]]) -> List[str]:
    if not cfg:
        return []
    return list((cfg.get("accounts") or {}).keys())


def default_account_name(cfg: Optional[Dict[str, Any]]) -> Optional[str]:
    if not cfg:
        return None
    name = cfg.get("default")
    if name:
        return name
    names = account_names(cfg)
    return names[0] if len(names) == 1 else None


def get_account_spec(cfg: Dict[str, Any], name: str) -> Dict[str, Any]:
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
                "description": "主账号 - 生产",
                "ak_env": "BAILIAN_AK_PROD",
                "sk_env": "BAILIAN_SK_PROD",
                "region": "cn-beijing",
            },
            "sub": {
                "description": "RAM 子账号 - 只读账单",
                "profile": "bailian-billing",
                "region": "cn-beijing",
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
# 凭证解析
# --------------------------------------------------------------------------- #
def _from_provider(provider, kind: str) -> Dict[str, Any]:
    """从 alibabacloud_credentials 的 provider 取凭证。"""
    try:
        cred = provider.get_credentials()
    except Exception as e:  # CredentialException 等
        raise AccountError(f"{kind} 凭证解析失败: {e}")
    ak = cred.get_access_key_id()
    sk = cred.get_access_key_secret()
    if not ak or not sk:
        raise AccountError(f"{kind} 凭证解析失败：未取到 AccessKey")
    return {
        "access_key_id": ak,
        "access_key_secret": sk,
        "security_token": cred.get_security_token(),
        "source": kind,
    }


def resolve_credentials(spec: Dict[str, Any], name: str = "") -> Dict[str, Any]:
    """按优先级解析某个账号的 AccessKey。

    返回 {access_key_id, access_key_secret, security_token, source}。
    """
    # 1) 明文写在 accounts.json
    ak = spec.get("access_key_id")
    sk = spec.get("access_key_secret")
    if ak and sk:
        return {
            "access_key_id": ak,
            "access_key_secret": sk,
            "security_token": spec.get("security_token"),
            "source": f"账号 '{name or spec.get('name', '?')}' 的 access_key_id/access_key_secret",
        }

    # 2) 环境变量（先按账号指定的名字，再回落到默认名字）
    ak_env = spec.get("ak_env")
    sk_env = spec.get("sk_env")
    candidates = []
    if ak_env:
        candidates.append((ak_env, sk_env or DEFAULT_SK_ENV))
    candidates.append((DEFAULT_AK_ENV, DEFAULT_SK_ENV))
    for a_env, s_env in candidates:
        env_ak = os.environ.get(a_env)
        env_sk = os.environ.get(s_env)
        if env_ak and env_sk:
            return {
                "access_key_id": env_ak,
                "access_key_secret": env_sk,
                "security_token": os.environ.get(spec.get("token_env") or "ALIBABA_CLOUD_SECURITY_TOKEN"),
                "source": f"环境变量 {a_env} / {s_env}",
            }

    # 3) aliyun CLI profile（~/.aliyun/config.json），支持 AK / STS / RAM Role / OIDC / CloudSSO 等模式
    profile = spec.get("profile")
    if profile:
        try:
            from alibabacloud_credentials.provider.cli_profile import CLIProfileCredentialsProvider
        except Exception as e:
            raise AccountError(f"导入 aliyun CLI 凭证模块失败: {e}")
        provider = CLIProfileCredentialsProvider(
            profile_name=profile,
            profile_file=spec.get("aliyun_config_file"),
        )
        return _from_provider(provider, f"aliyun CLI profile '{profile}'")

    # 4) SDK 风格的 credentials.ini
    ini_file = spec.get("credentials_file")
    if ini_file:
        try:
            from alibabacloud_credentials.provider.profile import ProfileCredentialsProvider
        except Exception as e:
            raise AccountError(f"导入 SDK 凭证模块失败: {e}")
        section = spec.get("profile_name") or spec.get("profile")
        provider = ProfileCredentialsProvider(
            profile_file=ini_file,
            profile_name=section,
        )
        return _from_provider(provider, f"credentials.ini '{section}'（{ini_file}）")

    raise AccountError(
        f"账号 '{name}' 没有可用凭证。请任选其一：\n"
        f"  a) 在 accounts.json 里配置 ak_env/sk_env 指向的环境变量，并 export；\n"
        f"  b) 配置 access_key_id/access_key_secret（不推荐，会进版本库）；\n"
        f"  c) 配置 profile（aliyun CLI 的 ~/.aliyun/config.json 里的 profile 名）；\n"
        f"  d) 配置 credentials_file（SDK 的 credentials.ini）。"
    )


def describe_account(spec: Dict[str, Any]) -> str:
    """给 accounts 列表用的一行描述（不含密钥）。"""
    bits = []
    if spec.get("description"):
        bits.append(spec["description"])
    if spec.get("access_key_id"):
        bits.append(f"AK={spec['access_key_id'][:6]}***")
    if spec.get("ak_env") or spec.get("sk_env"):
        bits.append(
            f"env={spec.get('ak_env') or DEFAULT_AK_ENV}/{spec.get('sk_env') or DEFAULT_SK_ENV}"
        )
    if spec.get("profile"):
        bits.append(f"profile={spec['profile']}")
    if spec.get("credentials_file"):
        bits.append(f"ini={spec['credentials_file']}")
    if spec.get("region"):
        bits.append(f"region={spec['region']}")
    return " | ".join(bits) if bits else "(空配置)"


def check_credentials(cfg: Optional[Dict[str, Any]], names: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """逐个账号检查凭证是否可用（只回报来源，不打印密钥）。"""
    out = []
    for name in names or account_names(cfg):
        spec = get_account_spec(cfg or {}, name)
        row: Dict[str, Any] = {"name": name, "description": describe_account(spec)}
        try:
            cred = resolve_credentials(spec, name)
            row["ok"] = True
            row["source"] = cred["source"]
            row["ak_prefix"] = (cred["access_key_id"] or "")[:6] + "***"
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
            f"  2) 或直接 export {DEFAULT_AK_ENV}=xxx {DEFAULT_SK_ENV}=xxx（走默认凭证链）。",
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
        if row.get("ak_prefix"):
            print(f"         AK: {row['ak_prefix']}")
