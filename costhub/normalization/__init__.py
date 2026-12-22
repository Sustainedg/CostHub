# -*- coding: utf-8 -*-
"""第二层：数据标准化。

职责：**统一币种、时间、金额、供应商、费用类型、交易编号**。

    RawRecord --(normalize)--> Expense

导入本包即拿到 ``Normalizer`` 与规则对象。
"""

from .currency import convert, get_rate, normalize_currency
from .pipeline import Normalizer, normalize_records, synthesize_transaction_id
from .rules import DEFAULT_BASE_CURRENCY, NormalizationRules, build_rules
from .taxonomy import (
    normalize_category,
    normalize_fee_type,
    normalize_vendor,
)
from .timeparse import parse_datetime, parse_period

__all__ = [
    "Normalizer",
    "NormalizationRules",
    "build_rules",
    "normalize_records",
    "synthesize_transaction_id",
    "normalize_currency",
    "get_rate",
    "convert",
    "normalize_vendor",
    "normalize_fee_type",
    "normalize_category",
    "parse_datetime",
    "parse_period",
    "DEFAULT_BASE_CURRENCY",
]
