# -*- coding: utf-8 -*-
"""记账系统对接接口包。"""

from .base import (  # noqa: F401
    BaseSink,
    SinkError,
    create_sink,
    list_sink_types,
    register,
)
from . import sinks  # noqa: F401  触发注册

__all__ = [
    "BaseSink",
    "SinkError",
    "create_sink",
    "list_sink_types",
    "register",
    "sinks",
]
