# -*- coding: utf-8 -*-
"""第二层 · 供应商 / 费用类型 / 分类的统一词典。

第一层连接器只负责「拿到厂商叫什么」，第二层负责「它到底是谁」。

    vendor      统一供应商 code（见 core.models.VENDORS）
    fee_type    统一费用类型（见 core.models.FEE_TYPES）
    category    统一费用分类（见 core.models.CATEGORIES）

映射表允许被配置覆盖：``config.json`` 里的
``normalization.vendor_aliases`` / ``fee_type_aliases``。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from ..core.models import (
    CATEGORIES,
    CONNECTOR_DEFAULT_VENDORS,
    CONNECTOR_VENDOR_ALIASES,
    FEE_TYPES,
    VENDOR_NAMES,
    VENDORS,
)

# --------------------------------------------------------------------------- #
# 供应商别名表
# --------------------------------------------------------------------------- #
# key = 连接器名；value = {厂商原始标识: 统一 code}
VENDOR_ALIASES: Dict[str, Dict[str, str]] = {
    "aliyun_bailian": {
        "aliyun_bailian": "aliyun_bailian",
        "modelstudio": "aliyun_bailian",
        "aliyun": "aliyun_bailian",
        "dashscope": "aliyun_bailian",
        "阿里云百炼": "aliyun_bailian",
        "百炼": "aliyun_bailian",
    },
    "aliyun_cloud": {
        "aliyun_cloud": "aliyun_cloud",
        "alicloud": "aliyun_cloud",
        "aliyun": "aliyun_cloud",
        "阿里云": "aliyun_cloud",
    },
    "deepseek": {
        "deepseek": "deepseek",
        "DeepSeek": "deepseek",
        "深度求索": "deepseek",
        "api.deepseek.com": "deepseek",
    },
    "openai": {
        "openai": "openai",
        "OpenAI": "openai",
        "azure_openai": "openai",
        "AzureOpenAI": "openai",
    },
    "aws": {
        "aws": "aws",
        "AWS": "aws",
        "Amazon Web Services": "aws",
        "amazon": "aws",
    },
    "stripe": {
        "stripe": "stripe",
        "Stripe": "stripe",
    },
    "saas": {
        "saas": "saas",
        "SaaS": "saas",
        "saas_app": "saas",
    },
}

# 连接器名 -> 默认统一供应商（厂商标识缺失时的兜底）
DEFAULT_VENDOR_BY_CONNECTOR: Dict[str, str] = {
    "aliyun_bailian": "aliyun_bailian",
    "aliyun_cloud": "aliyun_cloud",
    "deepseek": "deepseek",
    "openai": "openai",
    "aws": "aws",
    "stripe": "stripe",
    "saas": "saas",
}

# --------------------------------------------------------------------------- #
# 费用类型别名表
# --------------------------------------------------------------------------- #
FEE_TYPE_ALIASES: Dict[str, str] = {
    # 用量计费
    "usage": "usage", "metered": "usage", "按量": "usage", "按量付费": "usage",
    "usage_fee": "usage", "token": "usage", "tokens": "usage",
    "inference": "usage", "推理": "usage", "调用量": "usage",
    # 订阅
    "subscription": "subscription", "sub": "subscription", "订阅": "subscription",
    "monthly": "subscription", "annual": "subscription", "年费": "subscription",
    "月费": "subscription", "recurring": "subscription", "mrr": "subscription",
    # 预付费 / 后付费
    "prepaid": "prepaid", "预付费": "prepaid", "预付": "prepaid",
    "prepaid_package": "prepaid", "upfront": "prepaid", "包年包月": "prepaid",
    "postpaid": "postpaid", "后付费": "postpaid", "后付": "postpaid",
    "payg": "postpaid", "按量后付费": "postpaid",
    # 席位 / 存储 / 流量 / 许可 / 支持
    "seat": "seat", "席位": "seat", "licenses": "seat", "user": "seat",
    "per_user": "seat", "storage": "storage", "存储": "storage",
    "storage_fee": "storage", "traffic": "traffic", "流量": "traffic",
    "bandwidth": "traffic", "egress": "traffic", "license": "license",
    "许可": "license", "licence": "license", "support": "support",
    "技术支持": "support", "fee": "fee", "服务费": "fee",
    "service_fee": "fee", "platform_fee": "fee", "手续费": "fee",
    # 税 / 退款 / 抵扣
    "tax": "tax", "vat": "tax", "gst": "tax", "税": "tax", "税金": "tax",
    "refund": "refund", "退款": "refund", "credit": "credit",
    "抵扣": "credit", "credits": "credit", "discount": "credit", "折扣": "credit",
    # 其它
    "unknown": "unknown", "other": "unknown", "其它": "unknown", "其他": "unknown",
}

# --------------------------------------------------------------------------- #
# 分类别名表（第三层可覆盖，但标准化层先做一次厂商自带的分类映射）
# --------------------------------------------------------------------------- #
CATEGORY_ALIASES: Dict[str, str] = {
    "ai_inference": "ai_inference", "inference": "ai_inference",
    "ai_training": "ai_training", "training": "ai_training",
    "ai_platform": "ai_platform", "platform": "ai_platform",
    "cloud_infra": "cloud_infra", "infra": "cloud_infra",
    "saas_subscription": "saas_subscription", "saas": "saas_subscription",
    "payment": "payment", "手续费": "payment", "payment_fee": "payment",
    "tax": "tax", "税费": "tax",
}

VALID_VENDORS = {v["code"] for v in VENDORS}
VALID_FEE_TYPES = {f["code"] for f in FEE_TYPES}
VALID_CATEGORIES = {c["code"] for c in CATEGORIES}


# --------------------------------------------------------------------------- #
# 对外接口
# --------------------------------------------------------------------------- #
def normalize_vendor(
    raw: Optional[str],
    connector: Optional[str] = None,
    overrides: Optional[Dict[str, str]] = None,
) -> str:
    """把厂商原始标识映射成统一供应商 code。"""
    if overrides and raw and raw in overrides:
        return overrides[raw]
    connector = connector or ""
    dynamic_aliases = CONNECTOR_VENDOR_ALIASES.get(connector, {})
    if raw:
        key = str(raw).strip()
        table = dict(VENDOR_ALIASES.get(connector, {}))
        table.update(dynamic_aliases)
        if key in table:
            return table[key]
        # 全局兜底：忽略大小写匹配
        for aliases in list(VENDOR_ALIASES.values()) + list(
            CONNECTOR_VENDOR_ALIASES.values()
        ):
            for alias, code in aliases.items():
                if alias.lower() == key.lower():
                    return code
        if key.lower() in VENDOR_NAMES:
            return key.lower()
    if connector:
        return CONNECTOR_DEFAULT_VENDORS.get(connector) or DEFAULT_VENDOR_BY_CONNECTOR.get(
            connector, "other"
        )
    return "other"


def normalize_fee_type(
    raw: Optional[str],
    connector: Optional[str] = None,
    overrides: Optional[Dict[str, str]] = None,
) -> str:
    """把厂商费用类型映射成统一 fee_type。"""
    if not raw:
        return "unknown"
    key = str(raw).strip()
    if overrides and key in overrides:
        return overrides[key]
    low = key.lower()
    if low in FEE_TYPE_ALIASES:
        return FEE_TYPE_ALIASES[low]
    for alias, code in FEE_TYPE_ALIASES.items():
        if alias.lower() == low:
            return code
    # 连接器级的默认
    if connector == "stripe":
        return "subscription"
    return "unknown"


def normalize_category(
    raw: Optional[str],
    overrides: Optional[Dict[str, str]] = None,
) -> str:
    """把厂商分类映射成统一 category。"""
    if not raw:
        return "other"
    key = str(raw).strip()
    if overrides and key in overrides:
        return overrides[key]
    low = key.lower()
    if low in CATEGORY_ALIASES:
        return CATEGORY_ALIASES[low]
    for alias, code in CATEGORY_ALIASES.items():
        if alias.lower() == low:
            return code
    return "other"


def vendor_name(code: Optional[str]) -> str:
    """统一供应商 code -> 中文名。"""
    from ..core.models import VENDOR_NAMES

    return VENDOR_NAMES.get(code or "", code or "")


def fee_type_name(code: Optional[str]) -> str:
    from ..core.models import FEE_TYPE_NAMES

    return FEE_TYPE_NAMES.get(code or "", code or "")


def category_name(code: Optional[str]) -> str:
    from ..core.models import CATEGORY_NAMES

    return CATEGORY_NAMES.get(code or "", code or "")


def merge_overrides(
    base: Dict[str, Any], overrides: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """把配置里的覆盖项合并进默认映射表。"""
    merged = {k: dict(v) for k, v in base.items()}
    if not overrides:
        return merged
    for key, mapping in overrides.items():
        merged.setdefault(key, {})
        merged[key].update({str(k): str(v) for k, v in (mapping or {}).items()})
    return merged


__all__ = [
    "VENDOR_ALIASES",
    "FEE_TYPE_ALIASES",
    "CATEGORY_ALIASES",
    "DEFAULT_VENDOR_BY_CONNECTOR",
    "VALID_VENDORS",
    "VALID_FEE_TYPES",
    "VALID_CATEGORIES",
    "normalize_vendor",
    "normalize_fee_type",
    "normalize_category",
    "vendor_name",
    "fee_type_name",
    "category_name",
    "merge_overrides",
]
