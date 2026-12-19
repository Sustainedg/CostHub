# -*- coding: utf-8 -*-
"""采集器基类与注册表。

新增一个数据源（比如阿里云费用中心 bssopenapi、账单 CSV、其它云厂商）
只需要：
    1. 继承 BaseCollector，实现 collect() 返回 CostRecord 列表；
    2. 在 collector_modules 里注册。
上层（服务 / API / 记账接口）完全不需要改动。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Optional, Type

from ..models import CostRecord


class CollectorError(Exception):
    """采集失败（凭证、接口、网络等）。"""


class BaseCollector:
    """所有采集器的统一接口。"""

    # 采集器唯一标识，落库时写进 source 字段
    name: str = "base"

    def __init__(self, account: str, options: Optional[Dict[str, Any]] = None):
        self.account = account
        self.options = options or {}

    # ------------------------------------------------------------------ #
    def collect(
        self,
        start: str,
        end: str,
        granularity: str = "DAY",
        dimension: Optional[str] = None,
    ) -> List[CostRecord]:
        """采集 [start, end] 区间的成本记录。start/end 形如 YYYY-MM-DD。"""
        raise NotImplementedError

    # ------------------------------------------------------------------ #
    def collect_all_dimensions(
        self,
        start: str,
        end: str,
        granularity: str = "DAY",
        dimensions: Optional[Iterable[str]] = None,
    ) -> List[CostRecord]:
        """按多个维度分别采集（接口一次只能一个维度），逐维度失败不影响其它维度。"""
        records: List[CostRecord] = []
        errors: List[str] = []
        for dim in dimensions or []:
            try:
                records.extend(self.collect(start, end, granularity, dim))
            except Exception as e:  # noqa: BLE001 - 单维度失败不阻断整体
                errors.append(f"{dim}: {e}")
        if errors and not records:
            raise CollectorError("; ".join(errors))
        return records


# --------------------------------------------------------------------------- #
# 注册表
# --------------------------------------------------------------------------- #
_REGISTRY: Dict[str, Type[BaseCollector]] = {}


def register(name: str, cls: Optional[Type[BaseCollector]] = None):
    """注册采集器。两种用法：

        @register("modelstudio")          # 装饰器
        class X(BaseCollector): ...

        register("modelstudio", X)        # 直接调用
    """
    if cls is not None:
        _REGISTRY[name] = cls
        return cls

    def _deco(target: Type[BaseCollector]) -> Type[BaseCollector]:
        _REGISTRY[name] = target
        return target

    return _deco


def get_collector_class(name: str) -> Type[BaseCollector]:
    if name not in _REGISTRY:
        raise CollectorError(
            f"未知采集器: {name}，已注册: {', '.join(sorted(_REGISTRY)) or '(空)'}"
        )
    return _REGISTRY[name]


def create_collector(
    name: str, account: str, options: Optional[Dict[str, Any]] = None
) -> BaseCollector:
    return get_collector_class(name)(account=account, options=options)


def list_collectors() -> List[str]:
    return sorted(_REGISTRY)
