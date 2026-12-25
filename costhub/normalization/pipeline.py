# -*- coding: utf-8 -*-
"""第二层 · 标准化流水线。

    RawRecord  --->  Normalizer  --->  Expense

这一层是全系统**唯一**允许改写金额/时间/币种/供应商/费用类型/交易编号的地方。
上游连接器保持厂商原样，下游（费用管理中心 / 业务出口）只认统一后的 Expense。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from ..core.errors import NormalizationError
from ..core.models import (
    CONNECTOR_METADATA,
    FACT_KIND_BALANCE,
    FACT_KIND_COST,
    FACT_KIND_USAGE,
    RECORD_TYPE_DETAIL,
    RECORD_TYPE_TOTAL,
    TXN_SCOPE_ACCOUNT,
    BalanceSnapshot,
    Expense,
    RawRecord,
    UsageFact,
    compute_balance_dedup_key,
    compute_dedup_key,
    compute_usage_dedup_key,
    make_source_id,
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
@dataclass
class NormalizedBatch:
    """一批原始记录按事实类型（cost / usage / balance）分诊后的结果。"""

    expenses: List[Expense] = field(default_factory=list)
    usage_facts: List[UsageFact] = field(default_factory=list)
    balance_snapshots: List[BalanceSnapshot] = field(default_factory=list)


class Normalizer:
    """RawRecord -> Expense。"""

    def __init__(self, rules: Optional[NormalizationRules] = None):
        self.rules = rules or NormalizationRules()

    # ------------------------------------------------------------------ #
    # 连接器语义（从 core 注册表读取，L2 不依赖连接器实现）
    # ------------------------------------------------------------------ #
    def _connector_meta(self, connector: str) -> Dict[str, Any]:
        """取连接器登记的元数据（未注册时返回空字典，保持旧行为）。"""
        return CONNECTOR_METADATA.get(str(connector or ""), {}) or {}

    def _txn_scope(self, connector: str) -> str:
        """连接器的交易号作用域。"""
        return str(self._connector_meta(connector).get("txn_scope") or "global")

    def _attributes_from(self, raw: RawRecord) -> Dict[str, Any]:
        """按连接器 ``dimension_mapping`` 把厂商维度映射成规范属性。"""
        mapping = self._connector_meta(raw.connector).get("dimension_mapping") or {}
        dims = raw.dimensions or {}
        attrs: Dict[str, Any] = {}
        for key, canonical in mapping.items():
            value = dims.get(key)
            if value not in (None, ""):
                attrs[str(canonical)] = value
        return attrs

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
        account = raw.account or r.default_account
        txn = (raw.transaction_id or "").strip()
        if not txn:
            txn = synthesize_transaction_id(raw, period, currency)
            flags.append("transaction_id_synthesized")
        elif self._txn_scope(raw.connector) == TXN_SCOPE_ACCOUNT:
            # 局部唯一交易号（文件型 / SaaS）在入库前带上账号前缀，跨账号零撞键；
            # 原始交易号仍完整保留在 raw 里，便于追溯。
            txn = f"{account}:{txn}"

        record_type = raw.record_type if raw.record_type in (RECORD_TYPE_DETAIL, RECORD_TYPE_TOTAL) else RECORD_TYPE_DETAIL
        attributes = self._attributes_from(raw)

        expense = Expense(
            transaction_id=txn,
            source=raw.connector,
            vendor=vendor,
            account=account,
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
            source_id=make_source_id(raw.connector, account, raw.feed),
            attributes=attributes,
        )
        expense.dedup_key = compute_dedup_key(expense)
        return expense

    # ------------------------------------------------------------------ #
    def normalize_batch(
        self,
        records: Iterable[RawRecord],
        warnings: Optional[List[str]] = None,
    ) -> "NormalizedBatch":
        """按 ``RawRecord.kind`` 分诊：cost -> Expense，usage/balance -> 事实对象。

        用量与余额不再进入 ``expenses``，因此不会产生 0 元明细、也不会污染对账与
        异常检测。坏行会被跳过并把可定位说明写进 ``warnings``。
        """
        batch = NormalizedBatch()
        for index, raw in enumerate(records or [], start=1):
            kind = str(getattr(raw, "kind", FACT_KIND_COST) or FACT_KIND_COST).lower()
            try:
                if kind == FACT_KIND_USAGE:
                    batch.usage_facts.append(self._usage_fact_from_raw(raw))
                elif kind == FACT_KIND_BALANCE:
                    batch.balance_snapshots.append(self._balance_snapshot_from_raw(raw))
                else:
                    batch.expenses.append(self.normalize(raw))
            except NormalizationError as exc:
                if warnings is not None:
                    warnings.append(
                        f"标准化第 {index} 条记录（connector={getattr(raw, 'connector', '')}, "
                        f"account={getattr(raw, 'account', '')}, "
                        f"occurred_at={getattr(raw, 'occurred_at', '')}, "
                        f"item={getattr(raw, 'item', '')}）失败: {exc}"
                    )
                continue
        return batch

    def _usage_fact_from_raw(self, raw: RawRecord) -> UsageFact:
        """``kind == usage`` 的 RawRecord -> UsageFact（不进入费用主表）。"""
        r = self.rules
        gran = (raw.granularity or "DAY").upper()
        parsed = r.period_of(raw.occurred_at, gran)
        period = parsed[1] if parsed else str(raw.occurred_at or "")
        account = raw.account or r.default_account
        fact = UsageFact(
            source=raw.connector,
            vendor=r.vendor(raw.vendor, raw.connector),
            account=account,
            occurred_at=(parsed[0] if parsed else str(raw.occurred_at or "")),
            period=period,
            granularity=gran,
            metric=str(raw.fee_type or "usage"),
            item=str(raw.item or ""),
            quantity=raw.quantity,
            unit=str(raw.unit or ""),
            dimensions=dict(raw.dimensions or {}),
            attributes=self._attributes_from(raw),
            source_id=make_source_id(raw.connector, account, raw.feed),
            raw=dict(raw.raw or {}),
            ingested_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        fact.dedup_key = compute_usage_dedup_key(fact)
        return fact

    def _balance_snapshot_from_raw(self, raw: RawRecord) -> BalanceSnapshot:
        """``kind == balance`` 的 RawRecord -> BalanceSnapshot（不进入费用主表）。"""
        r = self.rules
        parsed = r.period_of(raw.occurred_at, "DAY")
        as_of = parsed[0] if parsed else str(raw.occurred_at or "")
        account = raw.account or r.default_account
        snap = BalanceSnapshot(
            source=raw.connector,
            vendor=r.vendor(raw.vendor, raw.connector),
            account=account,
            as_of=as_of,
            currency=str(raw.currency or r.default_currency or "CNY").upper(),
            balance=float(raw.amount or 0),
            source_id=make_source_id(raw.connector, account, raw.feed),
            raw=dict(raw.raw or {}),
            ingested_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        snap.dedup_key = compute_balance_dedup_key(snap)
        return snap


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


def normalize_batch(
    records: Iterable[RawRecord],
    config: Optional[Dict[str, Any]] = None,
    warnings: Optional[List[str]] = None,
) -> "NormalizedBatch":
    """便捷函数：按事实类型分诊一批原始记录（cost/usage/balance 分表）。"""
    return Normalizer(NormalizationRules.from_config(config)).normalize_batch(
        records, warnings=warnings
    )


__all__ = [
    "NormalizedBatch",
    "Normalizer",
    "normalize_records",
    "normalize_batch",
    "synthesize_transaction_id",
]
