# -*- coding: utf-8 -*-
"""社区插件公开 SDK —— 第三方开发者唯一需要 import 的稳定入口。

外部数据源 / 财务出口插件只应 ``import costhub.plugin_sdk``，不要直接依赖
``costhub.core`` / ``costhub.connectors`` / ``costhub.integrations`` 的内部路径，
这样主程序重构内部实现时不会打断社区插件。

示例（数据源插件 ``plugin.py``）::

    from costhub.plugin_sdk import BaseConnector, RawRecord

    class MyConnector(BaseConnector):
        name = "my_source"
        label = "我的数据源"
        ...

然后在 ``plugin.json`` 里写 ``"entrypoint": "plugin:MyConnector"``，
插件管理器在加载时自动完成注册，插件无需自己调用 ``register``。

架构边界：本模块只能导入 ``core`` / ``connectors`` / ``integrations``。
"""

from __future__ import annotations

from .connectors._http import paginate, request_json
from .connectors.base import BaseConnector
from .core.errors import ConnectorError, CredentialError, IntegrationError
from .core.models import (
    FACT_KIND_BALANCE,
    FACT_KIND_COST,
    FACT_KIND_USAGE,
    RECORD_TYPE_DETAIL,
    RECORD_TYPE_TOTAL,
    TXN_SCOPE_ACCOUNT,
    TXN_SCOPE_GLOBAL,
    Expense,
    RawRecord,
)
from .core.plugins import (
    PLUGIN_API_VERSION,
    FieldSchema,
    PluginManifest,
)
from .core.redact import redact_text, redact_url
from .integrations.base import (
    BaseIntegration,
    ensure_parent,
    format_number,
    granularity_breakdown,
    http_post_json,
    load_delivered,
    pick_granularity,
    save_delivered,
    split_new,
    state_file_path,
)

__all__ = [
    # 清单 / Schema
    "PLUGIN_API_VERSION",
    "FieldSchema",
    "PluginManifest",
    # 数据源
    "BaseConnector",
    "RawRecord",
    "RECORD_TYPE_DETAIL",
    "RECORD_TYPE_TOTAL",
    "FACT_KIND_COST",
    "FACT_KIND_USAGE",
    "FACT_KIND_BALANCE",
    "TXN_SCOPE_GLOBAL",
    "TXN_SCOPE_ACCOUNT",
    # 财务出口
    "BaseIntegration",
    "Expense",
    "pick_granularity",
    "split_new",
    "granularity_breakdown",
    "http_post_json",
    "load_delivered",
    "save_delivered",
    "state_file_path",
    "ensure_parent",
    "format_number",
    # HTTP 工具
    "request_json",
    "paginate",
    # 错误与脱敏
    "ConnectorError",
    "CredentialError",
    "IntegrationError",
    "redact_text",
    "redact_url",
]
