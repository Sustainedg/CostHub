# -*- coding: utf-8 -*-
"""采集器包。导入本包即完成内置采集器注册。"""

from .base import (  # noqa: F401
    BaseCollector,
    CollectorError,
    create_collector,
    get_collector_class,
    list_collectors,
    register,
)
from . import modelstudio  # noqa: F401  触发注册

__all__ = [
    "BaseCollector",
    "CollectorError",
    "create_collector",
    "get_collector_class",
    "list_collectors",
    "register",
    "modelstudio",
]
