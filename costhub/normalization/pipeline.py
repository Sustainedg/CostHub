# -*- coding: utf-8 -*-
"""第二层 · 标准化流水线。

    RawRecord  --->  Normalizer  --->  Expense

这一层是全系统**唯一**允许改写金额/时间/币种/供应商/费用类型/交易编号的地方。
上游连接器保持厂商原样，下游（费用管理中心 / 业务出口）只认统一后的 Expense。
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from ..core.errors import NormalizationError
from ..core.models import (
    RECORD_TYPE_DETAIL,
    RECORD_TYPE_TOTAL,
    Expense,
    RawRecord,
    compute_dedup_key,
)
from .rules import NormalizationRules

# --------------------------------------------------------------------------- #
# 交易编号
# --------------------------------------------------------------------------- #
def synthesize_transaction_id(
    raw: RawRecord, period: str, currency: Optional[str] = None
) -> str:
    """厂商没给交易编号时，按业务字段生成一个稳定编号。

    稳定性很重要：同一个账单条目被反复采集，生成的编号必须一样，
    否则去重会失效。

    币种是业务身份的一部分：同一个周期、同一个条目如果分别以 CNY 和 USD
    上报，是两笔不同的消费，生成的编号必须不同。``currency`` 未显式传入时
    回落到 ``raw.currency``（大写去空白）。
    """
    dims = "&".join(
        f"{k}={v}" for k, v in sorted((raw.dimensions or {}).items()) if v not in (None, "")
    )
    cur = (currency if currency is not None else (raw.currency or ""))
    cur = str(cur or "").strip().upper()
    payload = "|".join([
        raw.connector,
        raw.account or "",
        period,
        raw.granularity,
        raw.record_type,
        raw.item or "",
        cur,
        dims,
    ])
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]
    return f"{raw.connector}-{digest}"


# --------------------------------------------------------------------------- #
# 标准化器
# --------------------------------------------------------------------------- #
class Normalizer:
    """RawRecord -> Expense。"""

    def __init__(self, rules: Optional[NormalizationRules] = None):
        self.rules = rules or NormalizationRules()

    # ------------------------------------------------------------------ #
    def normalize_many(
        self,
        records: Iterable[RawRecord],
        warnings: Optional[List[str]] = None,
    ) -> List[Expense]:
        """批量标准化。

        单条坏数据不应拖垮整批采集：抛 ``NormalizationError`` 的记录会被跳过，
        并把「第几条 + connector/account/occurred_at/item + 原因」写进
        ``warnings``（如果调用方传了列表），保证坏行可定位。
        """
        out: List[Expense] = []
        for index, raw in enumerate(records or [], start=1):
            try:
                out.append(self.normalize(raw))
            except NormalizationError as exc:
                if warnings is not None:
                    locator = (
                        f"标准化第 {index} 条记录"
                        f"（connector={getattr(raw, 'connector', '')}, "
                        f"account={getattr(raw, 'account', '')}, "
                        f"occurred_at={getattr(raw, 'occurred_at', '')}, "
                        f"item={getattr(raw, 'item', '')}）失败: {exc}"
                    )
                    warnings.append(locator)
                continue
        return out

    # ------------------------------------------------------------------ #
    def normalize(self, raw: RawRecord) -> Expense:
        """把一条 RawRecord 标准化为 Expense。

        交接约定：
          * 缺失时间时 ``occurred_at`` / ``period`` 留空并打 ``time_missing`` 标记，
            **不使用当前时间兜底**（否则同一份原始数据每次采集身份都会变）；
          * 缺失金额时为 0.0 并打 ``amount_missing`` 标记，保证可被查询发现；
          * 缺失币种时用规则里的 ``default_currency`` 并打 ``currency_missing`` 标记；
          * 缺失交易编号时用 ``synthesize_transaction_id`` 生成稳定编号并打
            ``transaction_id_synthesized`` 标记。
        抽取失败等不可恢复错误抛 ``NormalizationError``。
        """
        r = self.rules
        flags: List[str] = []

        # ---- 1. 时间 ------------------------------------------------- #
        gran = (raw.granularity or "DAY").upper()
        parsed = r.period_of(raw.occurred_at, gran)
        if parsed is None:
            flags.append("time_missing")
            occurred_at = ""
            period = ""
        else:
            occurred_at, period = parsed

        # ---- 2. 币种 ------------------------------------------------- #
        currency = (raw.currency or "").strip().upper()
        if not currency:
            currency = r.default_currency
            flags.append("currency_missing")

        # ---- 3. 金额 ------------------------------------------------- #
        amount = raw.amount
        if amount is None:
            amount = 0.0
            flags.append("amount_missing")
        amount = round(float(amount), r.amount_precision)

        tax = raw.tax_amount
        pretax = raw.pretax_amount
        if pretax is None and tax is not None:
            pretax = round(amount - float(tax), r.amount_precision)
            flags.append("pretax_derived")
        elif pretax is not None and tax is None:
            tax = round(amount - float(pretax), r.amount_precision)
            flags.append("tax_derived")

        amount_base, rate = r.convert(amount, currency)

        # ---- 4. 供应商 ----------------------------------------------- #
        vendor = r.vendor(raw.vendor, raw.connector)

        # ---- 5. 费用类型 / 分类 -------------------------------------- #
        fee_type = r.fee_type(raw.fee_type, raw.connector)
        category = r.category(raw.category)

        # ---- 6. 交易编号 --------------------------------------------- #
        txn = (raw.transaction_id or "").strip()
        if not txn:
            txn = synthesize_transaction_id(raw, period, currency)
            flags.append("transaction_id_synthesized")

        record_type = raw.record_type if raw.record_type in (RECORD_TYPE_DETAIL, RECORD_TYPE_TOTAL) else RECORD_TYPE_DETAIL

        expense = Expense(
            transaction_id=txn,
            source=raw.connector,
            vendor=vendor,
            account=raw.account or r.default_account,
            occurred_at=occurred_at,
            period=period,
            granularity=gran,
            record_type=record_type,
            amount=amount,
            currency=currency,
            amount_base=amount_base,
            base_currency=r.base_currency,
            exchange_rate=rate,
            tax_amount=None if tax is None else round(float(tax), r.amount_precision),
            pretax_amount=None if pretax is None else round(float(pretax), r.amount_precision),
            fee_type=fee_type,
            category=category,
            item=raw.item or "",
            quantity=raw.quantity,
            unit=raw.unit or None,
            dimensions=dict(raw.dimensions or {}),
            flags=flags,
            raw=dict(raw.raw or {}),
            ingested_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        expense.dedup_key = compute_dedup_key(expense)
        return expense


# --------------------------------------------------------------------------- #
# 便捷函数
# --------------------------------------------------------------------------- #
def normalize_records(
    records: Iterable[RawRecord],
    config: Optional[Dict[str, Any]] = None,
    warnings: Optional[List[str]] = None,
) -> List[Expense]:
    """一次性标准化一批原始记录；``warnings`` 收集被跳过记录的可定位说明。"""
    return Normalizer(NormalizationRules.from_config(config)).normalize_many(
        records, warnings=warnings
    )


__all__ = [
    "Normalizer",
    "normalize_records",
    "synthesize_transaction_id",
]
