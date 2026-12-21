# -*- coding: utf-8 -*-
"""应用配置：config.json + 环境变量覆盖。

配置优先级（从低到高）：
    内置默认值  <  config.json  <  环境变量 (BAILIAN_COST_*)

设计意图：把「账号、维度、账期、存储位置」等易变项从代码里抽出来，
新增一个数据源/一个记账系统只需要改配置，不用改代码。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

DEFAULT_CONFIG_FILE = "config.json"
DEFAULT_DB_PATH = os.path.join("data", "cost.db")

DEFAULTS: Dict[str, Any] = {
    # 采集相关
    "region": "cn-beijing",
    "endpoint": None,
    "locale": "zh-CN",
    "top_num": 20,
    # 默认采集哪些维度（一次请求只能一个维度，所以是列表）。
    # API_KEY_DETAIL 是复合维度：一条明细同时带 Key / 业务类型 / 基础模型，
    # 避免旧版三维度并采时同一笔费用被拆成互相对不上的多套记录。
    "dimensions": ["API_KEY_DETAIL"],
    "granularity": "DAY",
    # 数据可用起始日（百炼 OpenAPI 只支持 2026-04-01 之后）
    "data_start_date": "2026-04-01",
    # 单次请求最大跨度（天 / 月），接口限制：日 <= 31 天，月 <= 12 个月
    "max_span_days": 31,
    "max_span_months": 12,
    # 复合维度（API_KEY_DETAIL）下钻的请求预算，防止 Key 很多时请求爆炸
    "max_drill_calls": 60,
    # 存储
    "db_path": DEFAULT_DB_PATH,
    "accounts_file": "accounts.json",
    # 记账系统对接
    "sinks": {
        "csv": {"type": "csv", "path": "out/cost.csv"},
        "jsonl": {"type": "jsonl", "path": "out/cost.jsonl"},
    },
    # HTTP 服务
    "server": {"host": "127.0.0.1", "port": 8000},
}

ENV_PREFIX = "BAILIAN_COST_"


def config_template() -> Dict[str, Any]:
    """生成 config.json 模板（可直接写盘给用户改）。"""
    return {
        "region": DEFAULTS["region"],
        "endpoint": None,
        "locale": DEFAULTS["locale"],
        "top_num": DEFAULTS["top_num"],
        "dimensions": list(DEFAULTS["dimensions"]),
        "granularity": DEFAULTS["granularity"],
        "data_start_date": DEFAULTS["data_start_date"],
        "max_span_days": DEFAULTS["max_span_days"],
        "max_span_months": DEFAULTS["max_span_months"],
        "max_drill_calls": DEFAULTS["max_drill_calls"],
        "db_path": DEFAULTS["db_path"],
        "accounts_file": DEFAULTS["accounts_file"],
        "sinks": json.loads(json.dumps(DEFAULTS["sinks"])),
        "server": json.loads(json.dumps(DEFAULTS["server"])),
    }


@dataclass
class Config:
    """运行期配置对象。"""

    data: Dict[str, Any] = field(default_factory=lambda: json.loads(json.dumps(DEFAULTS)))
    path: Optional[str] = None

    # ------------------------------------------------------------------ #
    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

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
    def region(self) -> str:
        return self.get("region", "cn-beijing")

    @property
    def dimensions(self) -> List[str]:
        dims = self.get("dimensions") or []
        return list(dims)

    @property
    def sinks(self) -> Dict[str, Any]:
        return dict(self.get("sinks") or {})

    @property
    def data_start_date(self) -> str:
        return self.get("data_start_date", "2026-04-01")

    # ------------------------------------------------------------------ #
    @staticmethod
    def _apply_env(data: Dict[str, Any]) -> Dict[str, Any]:
        """环境变量覆盖：BAILIAN_COST_DB_PATH / BAILIAN_COST_REGION / ... """
        mapping = {
            "DB_PATH": "db_path",
            "REGION": "region",
            "ENDPOINT": "endpoint",
            "LOCALE": "locale",
            "TOP_NUM": "top_num",
            "MAX_DRILL_CALLS": "max_drill_calls",
            "ACCOUNTS_FILE": "accounts_file",
            "GRANULARITY": "granularity",
            "DATA_START_DATE": "data_start_date",
        }
        for env_key, cfg_key in mapping.items():
            val = os.environ.get(ENV_PREFIX + env_key)
            if val is None or val == "":
                continue
            if cfg_key in ("top_num", "max_drill_calls"):
                try:
                    data[cfg_key] = int(val)
                except ValueError:
                    pass
            elif cfg_key == "dimensions":
                data[cfg_key] = [d.strip() for d in val.split(",") if d.strip()]
            else:
                data[cfg_key] = val

        dims = os.environ.get(ENV_PREFIX + "DIMENSIONS")
        if dims:
            data["dimensions"] = [d.strip() for d in dims.split(",") if d.strip()]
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
                raise ValueError(f"配置文件 {path} 不是合法 JSON: {e}")
            if not isinstance(user_cfg, dict):
                raise ValueError(f"配置文件 {path} 顶层必须是对象")
            data = _deep_merge(data, user_cfg)
        data = cls._apply_env(data)
        return cls(data=data, path=path if os.path.exists(path) else None)

    @classmethod
    def write_template(cls, path: str, overwrite: bool = False) -> str:
        if os.path.exists(path) and not overwrite:
            raise FileExistsError(f"配置文件已存在，未覆盖: {path}")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(config_template(), f, ensure_ascii=False, indent=2)
        return path


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out
