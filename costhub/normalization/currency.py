# -*- coding: utf-8 -*-
"""第二层 · 币种统一与折算。

系统里所有金额最终都有一个「基准币金额」``amount_base``，
所有跨来源的汇总、对账、异常检测都在基准币上做。

汇率来源优先级：
    1. 调用方显式传入的 ``rates``（配置 ``fx.rates``）；
    2. 内置静态表 ``DEFAULT_RATES_TO_CNY``（以 CNY 为基准维护）。

静态汇率只是「能跑起来」的默认值，不是实时报价。
要精确对账，请把当期汇率表写进配置文件覆盖它。
"""

from __future__ import annotations

from typing import Dict, Optional, Tuple

from ..core.errors import NormalizationError

# --------------------------------------------------------------------------- #
# 静态汇率表：1 单位外币 ≈ 多少 CNY
# --------------------------------------------------------------------------- #
DEFAULT_RATES_TO_CNY: Dict[str, float] = {
    "CNY": 1.0,
    "USD": 7.10,
    "EUR": 7.75,
    "GBP": 9.05,
    "JPY": 0.0475,
    "HKD": 0.91,
    "KRW": 0.0052,
    "SGD": 5.30,
    "AUD": 4.70,
    "CAD": 5.15,
    "NZD": 4.30,
    "CHF": 8.00,
    "TWD": 0.22,
    "THB": 0.20,
    "MYR": 1.60,
    "IDR": 0.00044,
    "PHP": 0.125,
    "VND": 0.00028,
    "INR": 0.085,
    "PKR": 0.025,
    "BDT": 0.071,
    "LKR": 0.0045,
    "AED": 1.93,
    "SAR": 1.89,
    "QAR": 1.99,
    "ILS": 2.05,
    "EGP": 0.22,
    "NGN": 0.0086,
    "KES": 0.0093,
    "ZAR": 0.38,
    "BRL": 1.30,
    "MXN": 0.40,
    "ARS": 0.0090,
    "CLP": 0.0092,
    "COP": 0.0022,
    "PEN": 2.60,
    "RUB": 0.080,
    "TRY": 0.18,
    "PLN": 1.80,
    "CZK": 0.30,
    "HUF": 0.023,
    "RON": 1.62,
    "SEK": 0.68,
    "NOK": 0.68,
    "DKK": 4.70,
    "RUB ": 0.080,
}

# 零小数币种（没有小数位），只在展示层有用
ZERO_DECIMAL_CURRENCIES = {"JPY", "KRW", "VND", "CLP", "ISK", "TWD"}


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def normalize_currency(code: Optional[str], default: str = "CNY") -> str:
    """币种码归一化：大写、去空白；空值返回 default。"""
    if not code:
        return default.upper()
    c = str(code).strip().upper()
    if not c:
        return default.upper()
    return c


def _base_rate_table(base: str, rates: Optional[Dict[str, float]]) -> Dict[str, float]:
    """构造「1 单位该币 = 多少基准币」的表。"""
    base = base.upper()
    table = dict(DEFAULT_RATES_TO_CNY)
    if rates:
        table.update({normalize_currency(k): float(v) for k, v in rates.items()})
    if base != "CNY":
        # 用户把基准币换成了 USD：把以 CNY 为基准的表整体换算过去
        base_to_cny = table.get(base)
        if not base_to_cny:
            raise NormalizationError(
                f"缺少基准币 {base} 的汇率，无法换算；请在配置 fx.rates 中补充"
            )
        table = {k: (v / base_to_cny) for k, v in table.items()}
    table.setdefault(base, 1.0)
    return table


# --------------------------------------------------------------------------- #
# 对外接口
# --------------------------------------------------------------------------- #
def get_rate(
    currency: str,
    base: str = "CNY",
    rates: Optional[Dict[str, float]] = None,
) -> float:
    """取汇率：1 单位 ``currency`` 等于多少 ``base``。"""
    cur = normalize_currency(currency, base)
    base = normalize_currency(base, "CNY")
    table = _base_rate_table(base, rates)
    if cur not in table:
        raise NormalizationError(
            f"不支持的币种 {cur}（基准币 {base}）；请在配置 fx.rates 中补充汇率"
        )
    return float(table[cur])


def convert(
    amount: Optional[float],
    currency: str,
    base: str = "CNY",
    rates: Optional[Dict[str, float]] = None,
    precision: int = 6,
) -> Tuple[float, float]:
    """把原币金额折算成基准币。

    返回 ``(基准币金额, 汇率)``。金额为空时按 0 处理。
    ``precision`` 由调用方传入（标准化规则里的 ``amount_precision``），
    避免这里写死 6 位与规则脱节。
    """
    rate = get_rate(currency, base, rates)
    if amount is None:
        return 0.0, rate
    return round(float(amount) * rate, precision), rate


def is_zero_decimal(currency: Optional[str]) -> bool:
    return normalize_currency(currency) in ZERO_DECIMAL_CURRENCIES


__all__ = [
    "DEFAULT_RATES_TO_CNY",
    "ZERO_DECIMAL_CURRENCIES",
    "normalize_currency",
    "get_rate",
    "convert",
    "is_zero_decimal",
]
