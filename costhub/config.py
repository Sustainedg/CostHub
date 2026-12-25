# -*- coding: utf-8 -*-
"""应用配置：config.json + 环境变量覆盖。

配置优先级（从低到高）::

    内置默认值  <  config.json  <  环境变量 (COSTHUB_*)

配置文件按四层架构分组：

    {
      "connectors": {"aws": {...}}, # 第一层：按连接器名分组的默认参数
      "normalization": {...}, # 第二层：标准化规则（基准币、汇率、别名）
      "hub":        {...},   # 第三层：费用管理中心（存储、归档、核对容差）
      "integrations": {...}  # 第四层：业务出口（Excel / 记账系统 / API）
    }

连接器默认参数由连接器的 ``default_options`` 声明；``connectors.<name>`` 与账号
配置可覆盖。旧版 ``connector`` 分节和顶层扁平连接器键仅对 ``aliyun_bailian``
保留向后兼容。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

DEFAULT_CONFIG_FILE = "config.json"
DEFAULT_DB_PATH = os.path.join("data", "costhub.db")
DEFAULT_ARCHIVE_DIR = os.path.join("data", "archive")

# 第一层：连接器默认参数由各连接器自己声明（BaseConnector.default_options）。
# 这里保留空字典只为兼容旧导入；新平台不要再往全局配置里塞平台专属默认值。
CONNECTOR_DEFAULTS: Dict[str, Any] = {}

DEFAULTS: Dict[str, Any] = {
    # ---------------- 全局快捷键 ---------------- #
    "db_path": DEFAULT_DB_PATH,
    "accounts_file": "accounts.json",
    "targets_file": "targets.json",
    "archive_dir": DEFAULT_ARCHIVE_DIR,
    "granularity": "DAY",

    # ---------------- 第一层：连接器 ---------------- #
    # 旧版全局连接器参数分节（仅 aliyun_bailian 向后兼容读取）
    "connector": {},
    # 按连接器名分组的新配置分节：{"connectors": {"aws": {"region": "us-east-1"}}}
    "connectors": {},

    # ---------------- 第二层：标准化 ---------------- #
    "normalization": {
        "base_currency": "CNY",
        "default_currency": "CNY",
        "default_account": "",
        "amount_precision": 6,
        "fx": {
            # 汇率表（1 单位原币 = ? 基准币），可用环境变量或 config.json 覆盖
            "rates": {
                "CNY": 1.0,
                "USD": 7.10,
                "EUR": 7.75,
                "GBP": 9.05,
                "JPY": 0.0475,
                "HKD": 0.91,
                "KRW": 0.0052,
                "SGD": 5.30,
            }
        },
        "vendor_aliases": {},
        "fee_type_aliases": {},
        "category_aliases": {},
    },

    # ---------------- 第三层：费用管理中心 ---------------- #
    "hub": {
        "archive": True,
        "vendor_categories": {},
        "reconcile_tolerance": 0.01,
        "reconcile_tolerance_ratio": 0.001,
        "spike_multiplier": 5.0,
        "spike_min_samples": 5,
    },

    # ---------------- 第四层：业务出口 ---------------- #
    "integrations": {
        "excel": {
            "enabled": True,
            "path": "out/costhub.xlsx",
            "sheet": "费用明细",
        },
        "personal": {
            "enabled": False,
            "path": "out/personal.csv",
        },
        "enterprise": {
            "enabled": False,
            "path": "out/enterprise.csv",
            "cost_center": "",
        },
        "analytics": {
            "enabled": True,
            "path": "out/analytics.json",
        },
    },

    # ---------------- HTTP 服务 ---------------- #
    "server": {"host": "127.0.0.1", "port": 8000},

    # ---------------- 插件系统（Phase 3） ---------------- #
    "plugins": {
        "dir": os.path.join("data", "plugins"),
        "enabled": True,
        "registry_urls": [],
        "allow_unverified_zip": True,
    },
}

ENV_PREFIX = "COSTHUB_"


def config_template() -> Dict[str, Any]:
    """生成 config.json 模板（可直接写盘给用户改）。

    模板按四层分节输出；连接器默认参数由连接器自身声明，模板里只保留
    ``connectors`` 空分节与旧版兼容用的 ``connector`` 空分节。
    """
    tpl = json.loads(json.dumps(DEFAULTS))
    for key in CONNECTOR_DEFAULTS:
        tpl.pop(key, None)
    return tpl


@dataclass
class Config:
    """运行期配置对象。"""

    data: Dict[str, Any] = field(default_factory=lambda: json.loads(json.dumps(DEFAULTS)))
    path: Optional[str] = None

    # ------------------------------------------------------------------ #
    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def section(self, name: str) -> Dict[str, Any]:
        """取某个分节，例如 ``config.section('normalization')``。"""
        val = self.data.get(name)
        return dict(val) if isinstance(val, dict) else {}

    def __getitem__(self, key: str) -> Any:
        return self.data[key]

    # 常用快捷方式 --------------------------------------------------- #
    @property
    def db_path(self) -> str:
        return self.get("db_path", DEFAULT_DB_PATH)

    @property
    def accounts_file(self) -> str:
        return self.get("accounts_file", "accounts.json")

    @property
    def targets_file(self) -> str:
        return self.get("targets_file", "targets.json")

    @property
    def archive_dir(self) -> str:
        return self.get("archive_dir", DEFAULT_ARCHIVE_DIR)

    @property
    def region(self) -> str:
        return self.get("region") or ""

    @property
    def dimensions(self) -> List[str]:
        dims = self.get("dimensions") or []
        return list(dims)

    @property
    def granularity(self) -> str:
        return str(self.get("granularity", "DAY")).upper()

    @property
    def integrations(self) -> Dict[str, Any]:
        return dict(self.get("integrations") or {})

    @property
    def plugins(self) -> Dict[str, Any]:
        return dict(self.get("plugins") or {})

    @property
    def hub(self) -> Dict[str, Any]:
        return dict(self.get("hub") or {})

    @property
    def normalization(self) -> Dict[str, Any]:
        return dict(self.get("normalization") or {})

    @property
    def data_start_date(self) -> str:
        return self.get("data_start_date") or ""

    # ------------------------------------------------------------------ #
    @staticmethod
    def _sync_connector(data: Dict[str, Any]) -> Dict[str, Any]:
        """归一旧版配置结构：保证 ``connector`` 分节始终是字典。

        平台专属默认参数现在由连接器类声明，不再把顶层扁平键同步进
        ``connector`` 分节；顶层键只由 ``accounts.connector_options`` 在
        ``aliyun_bailian`` 的兼容分支里读取。
        """
        section = data.get("connector")
        if not isinstance(section, dict):
            section = {}
        for key, default_val in CONNECTOR_DEFAULTS.items():
            flat_val = data.get(key, default_val)
            sec_val = section.get(key, default_val)
            if flat_val == default_val and sec_val != default_val:
                data[key] = sec_val
            else:
                section[key] = data.get(key, default_val)
        data["connector"] = section
        return data

    @staticmethod
    def _apply_env(data: Dict[str, Any]) -> Dict[str, Any]:
        """环境变量覆盖：COSTHUB_DB_PATH / COSTHUB_REGION / ... """
        mapping = {
            "DB_PATH": "db_path",
            "ACCOUNTS_FILE": "accounts_file",
            "TARGETS_FILE": "targets_file",
            "ARCHIVE_DIR": "archive_dir",
            "REGION": "region",
            "ENDPOINT": "endpoint",
            "LOCALE": "locale",
            "TOP_NUM": "top_num",
            "GRANULARITY": "granularity",
            "DATA_START_DATE": "data_start_date",
            "MAX_DRILL_CALLS": "max_drill_calls",
            "BASE_CURRENCY": None,      # 写到 normalization.base_currency
        }
        for env_key, cfg_key in mapping.items():
            val = os.environ.get(ENV_PREFIX + env_key)
            if val is None or val == "":
                continue
            if cfg_key is None:
                continue
            if cfg_key in ("top_num", "max_drill_calls"):
                try:
                    data[cfg_key] = int(val)
                except ValueError:
                    pass
            else:
                data[cfg_key] = val

        dims = os.environ.get(ENV_PREFIX + "DIMENSIONS")
        if dims:
            data["dimensions"] = [d.strip() for d in dims.split(",") if d.strip()]

        base = os.environ.get(ENV_PREFIX + "BASE_CURRENCY")
        if base:
            data.setdefault("normalization", {})
            data["normalization"]["base_currency"] = base.upper()

        return data

    @classmethod
    def load(cls, path: Optional[str] = None) -> "Config":
        """读取配置；文件不存在就用默认值（不报错，方便零配置启动）。"""
        path = path or DEFAULT_CONFIG_FILE
        data = json.loads(json.dumps(DEFAULTS))
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    user_cfg = json.load(f)
            except json.JSONDecodeError as e:
                raise ValueError(f"配置文件 {path} 不是合法 JSON: {e}") from e
            if not isinstance(user_cfg, dict):
                raise ValueError(f"配置文件 {path} 顶层必须是对象")
            data = _deep_merge(data, user_cfg)
        data = cls._sync_connector(data)
        data = cls._apply_env(data)
        data = cls._sync_connector(data)
        return cls(data=data, path=path if os.path.exists(path) else None)

    @classmethod
    def write_template(cls, path: str, overwrite: bool = False) -> str:
        if os.path.exists(path) and not overwrite:
            raise FileExistsError(f"配置文件已存在，未覆盖: {path}")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(config_template(), f, ensure_ascii=False, indent=2)
            f.write("\n")
        return path


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


__all__ = [
    "DEFAULT_CONFIG_FILE",
    "DEFAULT_DB_PATH",
    "DEFAULT_ARCHIVE_DIR",
    "DEFAULTS",
    "CONNECTOR_DEFAULTS",
    "ENV_PREFIX",
    "Config",
    "config_template",
]
