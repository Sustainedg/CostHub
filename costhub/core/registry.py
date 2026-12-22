# -*- coding: utf-8 -*-
"""通用注册表。

第一层的「连接器」和第四层的「业务出口」都是插件式的：
新增一个数据源 / 一个对接目标 = 加一个类 + 注册一行，上层代码零改动。
两类插件共用同一套注册表实现，只是分成两个实例避免名字撞车。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Type


class Registry:
    """名字 -> 类的注册表。"""

    def __init__(self, kind: str = "plugin"):
        self.kind = kind
        self._items: Dict[str, Type[Any]] = {}

    # ------------------------------------------------------------------ #
    def register(self, name: str, cls: Optional[Type[Any]] = None):
        """注册插件。两种用法::

            @registry.register("aliyun_bailian")  # 装饰器
            class X(Base): ...

            registry.register("aliyun_bailian", X)  # 直接调用
        """
        if cls is not None:
            self._items[name] = cls
            return cls

        def _deco(target: Type[Any]) -> Type[Any]:
            self._items[name] = target
            return target

        return _deco

    # ------------------------------------------------------------------ #
    def get(self, name: str) -> Type[Any]:
        """按名字取插件类；未注册时抛 ``KeyError`` 并列出已注册名字。"""
        if name not in self._items:
            raise KeyError(
                f"未知的{self.kind}: {name}，已注册: {', '.join(self.names()) or '(空)'}"
            )
        return self._items[name]

    def create(self, name: str, **kwargs: Any) -> Any:
        """按名字创建插件实例（``cls(**kwargs)``）。"""
        return self.get(name)(**kwargs)

    def names(self) -> List[str]:
        """返回所有已注册名字（排序后的新列表）。"""
        return sorted(self._items)

    def __contains__(self, name: str) -> bool:
        """``name in registry`` 判断是否已注册。"""
        return name in self._items

    def __len__(self) -> int:
        """已注册插件数量。"""
        return len(self._items)


__all__ = ["Registry"]
