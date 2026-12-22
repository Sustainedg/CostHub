# -*- coding: utf-8 -*-
"""第三层 · 费用分类。

把标准化后的费用归到统一分类（见 ``core.models.CATEGORIES``）：

    ai_inference    AI 推理
    ai_training     AI 训练
    ai_platform     AI 平台订阅
    cloud_infra     云基础设施
    saas_subscription SaaS 订阅
    payment         支付与手续费
    tax             税费
    other           其它

分类是**规则**驱动的：按 vendor -> fee_type -> 维度/关键字 的优先级判定。
每条费用同时保留判定依据（``expense.flags`` 里追加 ``classified:<category>``），
方便事后复盘为什么被分到这一类。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

from ..core.models import CONNECTOR_VENDOR_CATEGORIES, Expense

# --------------------------------------------------------------------------- #
# 规则表
# --------------------------------------------------------------------------- #
# 供应商 -> 分类
VENDOR_CATEGORY: Dict[str, str] = {
    "aliyun_bailian": "ai_inference",
    "aliyun_cloud": "cloud_infra",
    "deepseek": "ai_inference",
    "openai": "ai_inference",
    "aws": "cloud_infra",
    "stripe": "payment",
    "saas": "saas_subscription",
}

# 费用类型 -> 分类（供应商规则之外的补充）
FEE_TYPE_CATEGORY: Dict[str, str] = {
    "tax": "tax",
    "seat": "saas_subscription",
    "license": "saas_subscription",
    "subscription": "saas_subscription",
    "storage": "cloud_infra",
    "traffic": "cloud_infra",
    "support": "cloud_infra",
    "prepaid": "cloud_infra",
    "postpaid": "cloud_infra",
    "credit": "other",
    "refund": "other",
}

# 关键字 -> 分类（按顺序匹配 item / dimensions 的值）
KEYWORD_RULES: List[tuple] = [
    (("训练", "training", "train", "fine-tune", "finetune"), "ai_training"),
    (("平台", "platform", "workspace", "百炼平台", "model studio"), "ai_platform"),
    (("推理", "inference", "推理", "completion", "chat", "embedding"), "ai_inference"),
    (("手续费", "手续费", "service fee", "platform fee", "payment fee"), "payment"),
    (("税", "tax", "vat", "gst"), "tax"),
    (("存储", "storage", "oss", "s3", "ebs"), "cloud_infra"),
    (("流量", "traffic", "bandwidth", "egress", "cdn"), "cloud_infra"),
]


# --------------------------------------------------------------------------- #
# 判定
# --------------------------------------------------------------------------- #
def _text_of(expense: Expense) -> str:
    parts = [expense.item or "", expense.fee_type or "", expense.source or ""]
    dims = expense.dimensions or {}
    for key in ("MODEL", "BASE_MODEL", "MAAS_TYPE", "SERVICE", "LINE_ITEM", "PRODUCT"):
        if dims.get(key):
            parts.append(str(dims[key]))
    return " ".join(parts).lower()


def classify(
    expense: Expense, vendor_categories: Optional[Dict[str, str]] = None
) -> str:
    """判定一条费用的分类。

    ``vendor_categories`` 可传入配置覆盖（``hub.vendor_categories``），
    优先级高于连接器注册的默认分类与内置映射。
    """
    # 1) 厂商自带的分类优先（标准化层已经映射过）
    if expense.category and expense.category not in ("other", "unknown"):
        return expense.category

    # 2) 关键字
    text = _text_of(expense)
    for keywords, category in KEYWORD_RULES:
        for kw in keywords:
            if kw.lower() in text:
                return category

    # 3) 费用类型
    cat = FEE_TYPE_CATEGORY.get(expense.fee_type or "")
    if cat:
        return cat

    # 4) 供应商
    vendor = expense.vendor or ""
    cat = (vendor_categories or {}).get(vendor) or CONNECTOR_VENDOR_CATEGORIES.get(
        vendor
    ) or VENDOR_CATEGORY.get(vendor)
    if cat:
        return cat

    return "other"


def classify_all(
    expenses: Iterable[Expense],
    mark: bool = True,
    vendor_categories: Optional[Dict[str, str]] = None,
) -> List[Expense]:
    """批量分类；``mark=True`` 时在 flags 里留下分类依据。"""
    out: List[Expense] = []
    for exp in expenses or []:
        category = classify(exp, vendor_categories=vendor_categories)
        if category != exp.category:
            if mark:
                flags = list(exp.flags or [])
                flags.append(f"classified:{exp.category}->{category}")
                exp.flags = flags
            exp.category = category
        out.append(exp)
    return out


def explain(expense: Expense) -> Dict[str, Any]:
    """解释一条费用为什么被分到这个分类（排障用）。"""
    return {
        "transaction_id": expense.transaction_id,
        "item": expense.item,
        "vendor": expense.vendor,
        "fee_type": expense.fee_type,
        "original_category": expense.category,
        "classified": classify(expense),
        "text": _text_of(expense),
    }


__all__ = [
    "VENDOR_CATEGORY",
    "FEE_TYPE_CATEGORY",
    "KEYWORD_RULES",
    "classify",
    "classify_all",
    "explain",
]
