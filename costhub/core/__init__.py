# -*- coding: utf-8 -*-
"""core —— 跨层共享契约。

这一层不含任何业务逻辑，只定义四层之间流通的数据结构、枚举与注册表。
依赖方向：core <- {connectors, normalization, hub, integrations}。
core 不依赖任何其它层，保证不会出现循环引用。
"""

from .errors import (
    AuthError,
    ConnectorError,
    CostHubError,
    CredentialError,
    HubError,
    IntegrationError,
    NormalizationError,
    SettingsError,
)
from .models import (
    BUSINESS_LEDGER_FIELDS,
    CATEGORIES,
    CATEGORY_NAMES,
    DIMENSIONS,
    DIMENSION_NAMES,
    FEE_TYPES,
    FEE_TYPE_NAMES,
    GRANULARITIES,
    GRANULARITY_NAMES,
    KEY_DETAIL_DIMENSION,
    LEGACY_DETAIL_DIMENSIONS,
    LEDGER_FIELDS,
    RECORD_TYPES,
    RECORD_TYPE_DETAIL,
    RECORD_TYPE_TOTAL,
    UNSPECIFIED_LABELS,
    VENDORS,
    VENDOR_NAMES,
    Expense,
    RawRecord,
    compute_dedup_key,
    expense_business_fields,
    register_connector_metadata,
    ledger_rows,
    normalize_dimensions,
    period_label,
    expense_to_ledger_row,
)
from .redact import redact_text, redact_url
from .registry import Registry
from .timewindow import split_date_span

__all__ = [
    "redact_url",
    "redact_text",
    "CostHubError",
    "AuthError",
    "ConnectorError",
    "CredentialError",
    "NormalizationError",
    "HubError",
    "IntegrationError",
    "SettingsError",
    "RawRecord",
    "Expense",
    "compute_dedup_key",
    "register_connector_metadata",
    "expense_to_ledger_row",
    "LEDGER_FIELDS",
    "BUSINESS_LEDGER_FIELDS",
    "GRANULARITIES",
    "RECORD_TYPES",
    "RECORD_TYPE_DETAIL",
    "RECORD_TYPE_TOTAL",
    "VENDORS",
    "VENDOR_NAMES",
    "FEE_TYPES",
    "FEE_TYPE_NAMES",
    "CATEGORIES",
    "CATEGORY_NAMES",
    "DIMENSIONS",
    "DIMENSION_NAMES",
    "KEY_DETAIL_DIMENSION",
    "LEGACY_DETAIL_DIMENSIONS",
    "UNSPECIFIED_LABELS",
    "GRANULARITY_NAMES",
    "period_label",
    "normalize_dimensions",
    "expense_business_fields",
    "ledger_rows",
    "Registry",
    "split_date_span",
]
