# -*- coding: utf-8 -*-
"""领域模型：一条成本记录 + 维度字典。

所有采集器（百炼 OpenAPI / 账单文件 / 其它云产品）最终都归一化成 CostRecord，
再由存储层统一落库。这样上层（看板、记账系统对接）不需要知道数据来自哪个接口。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

# --------------------------------------------------------------------------- #
# 维度字典：账单可用的分组维度（一次查询只能选一个）
# --------------------------------------------------------------------------- #
DIMENSIONS: List[Dict[str, str]] = [
    {"code": "MAAS_TYPE", "name": "业务类型"},
    {"code": "BASE_MODEL", "name": "基础模型"},
    {"code": "API_KEY_ID", "name": "API Key"},
    {"code": "WORKSPACE_ID", "name": "业务空间"},
    {"code": "FEE_TYPE", "name": "费用类型"},
    {"code": "CHARGE_TYPE", "name": "付费方式"},
    {"code": "BUSINESS_REGION", "name": "地域"},
    {"code": "SERVICE_SITE", "name": "服务站点"},
    {"code": "ARTICLE_CODE", "name": "商品 Code"},
    {"code": "TOTAL", "name": "账期合计"},
]

DIMENSION_NAMES: Dict[str, str] = {d["code"]: d["name"] for d in DIMENSIONS}

GRANULARITIES = ["DAY", "MONTH"]

# 记录主键：来源 + 账号 + 日期 + 粒度 + 维度 + 分组
RECORD_KEY = ("source", "account", "date", "granularity", "dimension", "group_key")


@dataclass
class CostRecord:
    """一条成本记录（幂等写入的最小单元）。"""

    source: str                     # 数据来源，如 modelstudio
    account: str                    # 账号标识（accounts.json 里的账号名）
    date: str                       # 归属日期：DAY=YYYY-MM-DD，MONTH=该月 1 号
    granularity: str                # DAY | MONTH
    dimension: str                  # MAAS_TYPE / BASE_MODEL / ... / TOTAL
    group_key: str                  # 分组键，如 inference / qwen-plus
    group_name: Optional[str] = None
    amount: Optional[float] = None          # 含税金额
    pretax_amount: Optional[float] = None   # 不含税金额
    tax_amount: Optional[float] = None      # 税额
    currency: Optional[str] = None
    bill_month: Optional[str] = None        # 账期 YYYY-MM（overview 类记录用）
    attrs: Dict[str, Any] = field(default_factory=dict)   # 维度特有字段
    ingested_at: Optional[str] = None

    # ------------------------------------------------------------------ #
    def key(self) -> tuple:
        return (
            self.source,
            self.account,
            self.date,
            self.granularity,
            self.dimension,
            self.group_key,
        )

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["attrs"] = self.attrs or {}
        return d

    def to_row(self) -> tuple:
        return (
            self.source,
            self.account,
            self.date,
            self.granularity,
            self.dimension,
            self.group_key,
            self.group_name or "",
            self.amount,
            self.pretax_amount,
            self.tax_amount,
            self.currency or "",
            self.bill_month or "",
            json.dumps(self.attrs or {}, ensure_ascii=False),
            self.ingested_at or "",
        )

    @staticmethod
    def from_row(row) -> "CostRecord":
        try:
            attrs = json.loads(row["attrs"]) if row["attrs"] else {}
        except (json.JSONDecodeError, TypeError):
            attrs = {}
        return CostRecord(
            source=row["source"],
            account=row["account"],
            date=row["date"],
            granularity=row["granularity"],
            dimension=row["dimension"],
            group_key=row["group_key"],
            group_name=row["group_name"] or None,
            amount=row["amount"],
            pretax_amount=row["pretax_amount"],
            tax_amount=row["tax_amount"],
            currency=row["currency"] or None,
            bill_month=row["bill_month"] or None,
            attrs=attrs,
            ingested_at=row["ingested_at"] or None,
        )


# 账本（CSV）列定义 —— 老的 bailian_billing.py --ledger 也用这套，保证列一致
LEDGER_FIELDS = [
    "date",
    "account",
    "granularity",
    "dimension",
    "group_key",
    "group_name",
    "amount",
    "pretax_amount",
    "tax_amount",
    "currency",
]


def record_to_ledger_row(record: CostRecord) -> Dict[str, Any]:
    """CostRecord -> 账本行（字典，值已转成字符串/数字）。"""
    return {
        "date": record.date,
        "account": record.account,
        "granularity": record.granularity,
        "dimension": record.dimension,
        "group_key": record.group_key,
        "group_name": record.group_name or "",
        "amount": "" if record.amount is None else record.amount,
        "pretax_amount": "" if record.pretax_amount is None else record.pretax_amount,
        "tax_amount": "" if record.tax_amount is None else record.tax_amount,
        "currency": record.currency or "",
    }
