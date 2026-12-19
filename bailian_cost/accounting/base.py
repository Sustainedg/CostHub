# -*- coding: utf-8 -*-
"""记账系统对接接口（Sink 插件）。

设计原则：
  - 上层只认「把一批 CostRecord 推出去」这一件事，具体推到哪里由插件决定；
  - 插件可插拔：新增一个记账系统 = 加一个类 + 注册一行，不改上层代码；
  - 每次推送都带一个幂等键（Idempotency-Key），接收方据此去重，
    避免「定时任务重跑」导致重复记账。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Iterable, List, Optional, Type

from ..models import CostRecord


class SinkError(Exception):
    """推送失败。"""


class BaseSink:
    """所有记账输出端的统一接口。"""

    type: str = "base"
    name: str = "base"

    def __init__(self, options: Optional[Dict[str, Any]] = None):
        self.options = options or {}

    # ------------------------------------------------------------------ #
    def push(
        self,
        records: Iterable[CostRecord],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """推送记录，返回 {sink, pushed, ok, message}。"""
        raise NotImplementedError

    # ------------------------------------------------------------------ #
    # 工具
    # ------------------------------------------------------------------ #
    @staticmethod
    def idempotency_key(records: List[CostRecord], context: Optional[Dict[str, Any]] = None) -> str:
        """由记录主键算出稳定的幂等键（同一批数据重推得到同一个 key）。"""
        h = hashlib.sha256()
        for r in sorted(records, key=lambda x: x.key()):
            h.update("|".join(str(p) for p in r.key()).encode("utf-8"))
        if context:
            h.update(json.dumps(context, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        return h.hexdigest()

    @staticmethod
    def payload(
        records: List[CostRecord],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Webhook 通用报文格式。"""
        ctx = dict(context or {})
        return {
            "generated_at": ctx.pop("generated_at", None),
            "source": ctx.pop("source", None),
            "count": len(records),
            "idempotency_key": BaseSink.idempotency_key(records, ctx),
            "context": ctx,
            "records": [r.to_dict() for r in records],
        }


# --------------------------------------------------------------------------- #
# 注册表
# --------------------------------------------------------------------------- #
_REGISTRY: Dict[str, Type[BaseSink]] = {}


def register(type_name: str, cls: Type[BaseSink]) -> Type[BaseSink]:
    _REGISTRY[type_name] = cls
    return cls


def list_sink_types() -> List[str]:
    return sorted(_REGISTRY)


def create_sink(name: str, spec: Dict[str, Any]) -> BaseSink:
    """按配置创建一个 sink。

    spec 形如 {"type": "csv", "path": "out/cost.csv"}
    """
    spec = dict(spec or {})
    type_name = spec.pop("type", None) or name
    if type_name not in _REGISTRY:
        raise SinkError(
            f"未知的输出类型: {type_name}，已支持: {', '.join(sorted(_REGISTRY))}"
        )
    sink = _REGISTRY[type_name](options=spec)
    sink.name = name
    return sink
