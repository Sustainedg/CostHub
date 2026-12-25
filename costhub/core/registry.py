# -*- coding: utf-8 -*-
"""通用注册表。

第一层的「连接器」和第四层的「业务出口」都是插件式的：
新增一个数据源 / 一个对接目标 = 加一个类 + 注册一行，上层代码零改动。
两类插件共用同一套注册表实现，只是分成两个实例避免名字撞车。

除名字 -> 类之外，注册表还会记录每项的**来源**（内置 / 外部插件）与
所属插件 id，从而支持：

  * **防覆盖**：外部插件不得静默覆盖内置项或其它外部项；
  * **安全摘除**：插件禁用 / 卸载时按 ``plugin_id`` 精确删除其注册项，
    不影响内置插件。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Type


class Registry:
    """名字 -> 类的注册表（带来源追踪）。"""

    def __init__(self, kind: str = "plugin"):
        self.kind = kind
        self._items: Dict[str, Type[Any]] = {}
        #: name -> {"builtin": bool, "plugin_id": str}
        self._meta: Dict[str, Dict[str, Any]] = {}

    # ------------------------------------------------------------------ #
    def register(
        self,
        name: str,
        cls: Optional[Type[Any]] = None,
        *,
        builtin: bool = True,
        plugin_id: str = "",
        allow_override: bool = False,
    ) -> Any:
        """注册插件。两种用法::

            @registry.register("aliyun_bailian")  # 装饰器
            class X(Base): ...

            registry.register("aliyun_bailian", X)  # 直接调用

        默认 ``builtin=True``，兼容现有 ``@register("xxx")`` 调用。
        外部插件（``builtin=False``）若尝试覆盖已有内置项或其它外部项，
        会抛 :class:`ValueError`（禁止静默覆盖）；显式 ``allow_override=True``
        时允许升级式覆盖。
        """
        if cls is not None:
            self._register(name, cls, builtin, plugin_id, allow_override)
            return cls

        def _deco(target: Type[Any]) -> Type[Any]:
            self._register(name, target, builtin, plugin_id, allow_override)
            return target

        return _deco

    def _register(
        self,
        name: str,
        cls: Type[Any],
        builtin: bool,
        plugin_id: str,
        allow_override: bool,
    ) -> None:
        name = str(name)
        if name in self._items and not builtin and not allow_override:
            existing = self._meta.get(name, {})
            if existing.get("builtin"):
                origin = "内置插件"
            elif existing.get("plugin_id"):
                origin = f"外部插件 {existing.get('plugin_id')!r}"
            else:
                origin = "其它插件"
            raise ValueError(
                f"{self.kind} '{name}' 已被{origin}注册，外部插件禁止覆盖"
                f"（如确需替换请使用 allow_override=True）"
            )
        self._items[name] = cls
        self._meta[name] = {
            "builtin": bool(builtin),
            "plugin_id": str(plugin_id or ""),
        }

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

    def unregister(self, name: str) -> bool:
        """按名字摘除插件；返回是否真的删除了某项。"""
        name = str(name)
        if name not in self._items:
            return False
        del self._items[name]
        self._meta.pop(name, None)
        return True

    def unregister_by_plugin(self, plugin_id: str) -> List[str]:
        """摘除某外部插件注册的全部项，返回被删除的名字列表。

        内置项 ``plugin_id`` 为空，永远不会被本方法误删。
        """
        pid = str(plugin_id or "")
        if not pid:
            return []
        names = [
            name
            for name, meta in self._meta.items()
            if meta.get("plugin_id") == pid
        ]
        for name in names:
            self.unregister(name)
        return names

    def origin(self, name: str) -> Dict[str, Any]:
        """返回某注册项的来源信息：``{name, builtin, plugin_id}``。

        未注册时返回空字典，方便调用方安全判断。
        """
        if name not in self._items:
            return {}
        meta = self._meta.get(name, {})
        return {
            "name": name,
            "builtin": bool(meta.get("builtin", True)),
            "plugin_id": str(meta.get("plugin_id", "") or ""),
        }

    def __contains__(self, name: str) -> bool:
        """``name in registry`` 判断是否已注册。"""
        return name in self._items

    def __len__(self) -> int:
        """已注册插件数量。"""
        return len(self._items)


__all__ = ["Registry"]
