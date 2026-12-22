# -*- coding: utf-8 -*-
"""第二层 · 标准化规则。

标准化层要做的事只有一件：**把各家的原始记录，改写成全系统唯一口径。**

六件事（对应用户的六项要求）：
    1. 统一币种   —— 折算到基准币，产出 amount_base / base_currency / exchange_rate
    2. 统一时间   —— 产出 ISO8601 的 occurred_at 与归属期 period
    3. 统一金额   —— 明确含税/不含税/税额三者关系
    4. 统一供应商 —— 厂商原始名 -> 统一 vendor code
    5. 统一费用类型 —— 厂商原始名 -> 统一 fee_type
    6. 统一交易编号 —— 没有就按业务字段生成一个稳定编号

规则本身是数据，不是代码，因此放在 ``NormalizationRules`` 里，
可以整体从配置覆盖。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from ..core.errors import NormalizationError

from . import currency as _currency
from . import taxonomy as _taxonomy
from .timeparse import parse_period

DEFAULT_BASE_CURRENCY = "CNY"


@dataclass
class NormalizationRules:
    """标准化规则集合。"""

    base_currency: str = DEFAULT_BASE_CURRENCY
    # 汇率覆盖：{"USD": 7.2}
    fx_rates: Dict[str, float] = field(default_factory=dict)
    # 供应商别名覆盖：{"saas": {"Notion": "saas"}}
    vendor_aliases: Dict[str, Dict[str, str]] = field(default_factory=dict)
    # 费用类型别名覆盖：{"usage": "按量"}
    fee_type_aliases: Dict[str, Dict[str, str]] = field(default_factory=dict)
    # 分类别名覆盖
    category_aliases: Dict[str, Dict[str, str]] = field(default_factory=dict)
    # 币种缺失时的兜底币种
    default_currency: str = DEFAULT_BASE_CURRENCY
    # 账户缺失时的兜底账户名
    default_account: str = "default"
    # 金额保留小数位
    amount_precision: int = 6

    # ------------------------------------------------------------------ #
    @classmethod
    def from_config(cls, config: Optional[Dict[str, Any]]) -> "NormalizationRules":
        """从配置字典构造（配置在 ``normalization`` 段下）。"""
        cfg = (config or {}).get("normalization", {}) or {}
        fx = cfg.get("fx", {}) or {}
        return cls(
            base_currency=str(cfg.get("base_currency") or DEFAULT_BASE_CURRENCY).upper(),
            fx_rates={str(k).upper(): float(v) for k, v in (fx.get("rates") or {}).items()},
            vendor_aliases=_taxonomy.merge_overrides(
                _taxonomy.VENDOR_ALIASES, cfg.get("vendor_aliases")
            ),
            fee_type_aliases=_taxonomy.merge_overrides(
                {"_": _taxonomy.FEE_TYPE_ALIASES}, cfg.get("fee_type_aliases")
            )["_"],
            category_aliases=_taxonomy.merge_overrides(
                {"_": _taxonomy.CATEGORY_ALIASES}, cfg.get("category_aliases")
            )["_"],
            default_currency=str(
                cfg.get("default_currency") or DEFAULT_BASE_CURRENCY
            ).upper(),
            default_account=str(cfg.get("default_account") or "default"),
            amount_precision=int(cfg.get("amount_precision") or 6),
        )

    # ------------------------------------------------------------------ #
    def rate(self, currency: str) -> float:
        """取 1 单位 ``currency`` 折算成基准币的汇率；不支持的币种抛 NormalizationError。"""
        return _currency.get_rate(currency, self.base_currency, self.fx_rates)

    def convert(self, amount: Optional[float], currency: str) -> tuple:
        """把原币金额折算成基准币，返回 ``(基准币金额, 汇率)``（沿用 amount_precision）。"""
        return _currency.convert(
            amount,
            currency,
            self.base_currency,
            self.fx_rates,
            precision=self.amount_precision,
        )

    def vendor(self, raw: Optional[str], connector: Optional[str]) -> str:
        overrides = (self.vendor_aliases or {}).get(connector or "")
        return _taxonomy.normalize_vendor(raw, connector, overrides)

    def fee_type(self, raw: Optional[str], connector: Optional[str]) -> str:
        overrides = (self.fee_type_aliases or {}).get("_") or self.fee_type_aliases
        return _taxonomy.normalize_fee_type(raw, connector, overrides)

    def category(self, raw: Optional[str]) -> str:
        overrides = (self.category_aliases or {}).get("_") or self.category_aliases
        return _taxonomy.normalize_category(raw, overrides)

    def period_of(self, raw: object, granularity: str) -> Optional[tuple]:
        return parse_period(raw, granularity)


def build_rules(config: Optional[Dict[str, Any]] = None) -> NormalizationRules:
    """便捷函数：构造规则。"""
    return NormalizationRules.from_config(config)


def validate_rules(rules: NormalizationRules) -> None:
    """校验规则可用性（例如基准币是否有汇率）。"""
    try:
        rules.rate(rules.base_currency)
    except NormalizationError:
        raise
    if rules.base_currency not in rules.fx_rates and rules.base_currency != "CNY":
        # 允许，但提示它将使用内置汇率
        pass


__all__ = [
    "NormalizationRules",
    "DEFAULT_BASE_CURRENCY",
    "build_rules",
    "validate_rules",
]
