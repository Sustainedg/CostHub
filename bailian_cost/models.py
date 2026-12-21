# -*- coding: utf-8 -*-
"""领域模型：一条成本记录 + 维度字典。

所有采集器（百炼 OpenAPI / 账单文件 / 其它云产品）最终都归一化成 CostRecord，
再由存储层统一落库。这样上层（看板、记账系统对接）不需要知道数据来自哪个接口。
"""

from __future__ import annotations

import calendar
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional

# --------------------------------------------------------------------------- #
# 维度字典：账单可用的分组维度（一次查询只能选一个）
# --------------------------------------------------------------------------- #
KEY_DETAIL_DIMENSION = "API_KEY_DETAIL"
# 旧版同时采集这三个维度时，同一笔费用会被拆成三套对不上的明细；
# 合并成 API_KEY_DETAIL 后，每条记录同时归属到具体 API Key / 业务类型 / 基础模型。
LEGACY_DETAIL_DIMENSIONS = ("MAAS_TYPE", "BASE_MODEL", "API_KEY_ID")

DIMENSIONS: List[Dict[str, str]] = [
    {"code": "MAAS_TYPE", "name": "业务类型"},
    {"code": "BASE_MODEL", "name": "基础模型"},
    {"code": "API_KEY_ID", "name": "API Key"},
    {"code": KEY_DETAIL_DIMENSION, "name": "Key 模型明细"},
    {"code": "WORKSPACE_ID", "name": "业务空间"},
    {"code": "FEE_TYPE", "name": "费用类型"},
    {"code": "CHARGE_TYPE", "name": "付费方式"},
    {"code": "BUSINESS_REGION", "name": "地域"},
    {"code": "SERVICE_SITE", "name": "服务站点"},
    {"code": "ARTICLE_CODE", "name": "商品 Code"},
    {"code": "TOTAL", "name": "账期合计"},
]

DIMENSION_NAMES: Dict[str, str] = {d["code"]: d["name"] for d in DIMENSIONS}

# 复合维度下钻没问到某一层时的兜底文案（集中在这里，禁止散落到采集器）。
UNSPECIFIED_LABELS: Dict[str, str] = {
    "api_key": "未命名 Key",
    "maas_type": "未细分业务类型",
    "base_model": "未细分模型",
    "amount": "未拆分金额",
}

# 粒度展示名：明细里必须写清这一行是「某一天」还是「整月汇总」，
# 否则月记录挂在当月 1 号，会被误读成 12 月 1 日一天的花费。
GRANULARITY_NAMES: Dict[str, str] = {
    "DAY": "日数据",
    "MONTH": "月数据",
}


def period_label(date: str, granularity: str) -> str:
    """把 (date, granularity) 说成人能看懂的口径描述。

    DAY   -> 2026-12-04（当天数据）
    MONTH -> 2026-12（整月汇总，数据截止到 2026-12-31）

    月记录的 date 存在当月 1 号（唯一键与 MONTH 归一的既有约定），
    这里只做展示翻译，不改存储值。
    """
    g = (granularity or "").upper()
    if g == "MONTH" and date and len(date) >= 7:
        month = date[:7]
        try:
            last = calendar.monthrange(int(date[:4]), int(date[5:7]))[1]
            return f"{month}（整月汇总，截止 {month}-{last:02d}）"
        except (ValueError, TypeError):
            return f"{month}（整月汇总）"
    if g == "DAY":
        return f"{date}（当天数据）"
    return date or ""



def normalize_dimensions(dims: Optional[List[str]]) -> List[str]:
    """把旧版「API Key + 业务类型 + 基础模型」三维度合并为复合维度。

    背景：这三者分别 groupBy 时，同一笔钱会被拆成三套互不对应的记录
    （Key 一行、业务类型一行、模型一行），既看不出归属，求和还会重复。
    三者同时配置时合并成 API_KEY_DETAIL，每条明细同时带三层归属；
    只配了其中一个/两个维度的用户保持原样，不改变既有口径。
    """
    out: List[str] = []
    for d in dims or []:
        if d and d not in out:
            out.append(d)
    if all(d in out for d in LEGACY_DETAIL_DIMENSIONS):
        out = [d for d in out if d not in LEGACY_DETAIL_DIMENSIONS]
        if KEY_DETAIL_DIMENSION not in out:
            out.append(KEY_DETAIL_DIMENSION)
    return out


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


# 渠道（source）-> 展示名。账本/明细对外用业务叫法，不暴露内部 source 代号。
CHANNEL_NAMES: Dict[str, str] = {
    "modelstudio": "阿里云",
}


def channel_name(source: Optional[str]) -> str:
    """内部 source 转业务渠道名；未知来源原样返回，不丢信息。"""
    if not source:
        return ""
    return CHANNEL_NAMES.get(source, source)


# 账本（CSV）列定义 —— 业务视角，一行一笔可对账的费用：
#   渠道 / 账号 / Key / 业务类型 / 名称 / 数据口径 / 日期 / 金额 / 税
#
# 「数据口径 + 日期」两列不能省：月记录的 date 是当月 1 号，只是存储约定，
# 不带口径列的话，导出后没人能分清这是「12 月 1 日的花费」还是「12 月整月花费」。
# granularity_name 给人看（日数据/月数据），period_label 给出可读日期范围。
LEDGER_FIELDS = [
    "channel",
    "account",
    "api_key",
    "maas_type",
    "name",
    "granularity_name",
    "period_label",
    "amount",
    "tax_amount",
]


def record_to_ledger_row(record: CostRecord) -> Dict[str, Any]:
    """CostRecord -> 账本行（业务字段，值已转成字符串/数字）。

    复合维度（API_KEY_DETAIL）从 attrs 取 Key / 业务类型；
    其它维度退回维度字典的中文名 + group_name，保证任何记录都能落成一行账。
    """
    attrs = record.attrs or {}
    if record.dimension == KEY_DETAIL_DIMENSION:
        api_key = attrs.get("api_key") or ""
        maas_type = attrs.get("maas_type_name") or attrs.get("maas_type") or ""
        name = attrs.get("base_model_name") or attrs.get("base_model") or ""
    else:
        api_key = record.group_key if record.dimension == "API_KEY_ID" else ""
        maas_type = (
            record.group_name
            if record.dimension == "MAAS_TYPE"
            else DIMENSION_NAMES.get(record.dimension, record.dimension)
        )
        name = record.group_name or record.group_key or ""
    return {
        "channel": channel_name(record.source),
        "account": record.account,
        "api_key": api_key,
        "maas_type": maas_type or "",
        "name": name,
        "granularity_name": GRANULARITY_NAMES.get(
            (record.granularity or "").upper(), record.granularity or ""
        ),
        "period_label": period_label(record.date, record.granularity),
        "amount": "" if record.amount is None else record.amount,
        "tax_amount": "" if record.tax_amount is None else record.tax_amount,
    }


def ledger_rows(records: Iterable["CostRecord"]) -> List[Dict[str, Any]]:
    """把一批记录转成账本行（业务视角，一行一笔可对账的费用）。

    - 同时存在 TOTAL 与明细行时剔除 TOTAL：它是口径汇总行，混进明细会重复计钱。
    - 整批都是 TOTAL 时保留：推送默认口径就是 TOTAL，剔掉等于一行都不推。
    - 同一业务键按「口径 + 日期」分组累加，**不跨日、不跨月合并**：
      账本行必须能回答「这是哪一天/哪个月的数据」，合并了就说不清。
    """
    recs = list(records)
    has_detail = any(r.dimension != "TOTAL" for r in recs)
    buckets: Dict[tuple, Dict[str, Any]] = {}
    for r in recs:
        if r.dimension == "TOTAL" and has_detail:
            continue
        row = record_to_ledger_row(r)
        key = (
            row["channel"], row["account"], row["api_key"], row["maas_type"],
            row["name"], row["granularity_name"], r.date,
        )
        b = buckets.get(key)
        if b is None:
            buckets[key] = dict(row)
            continue
        for col in ("amount", "tax_amount"):
            if row[col] == "":
                continue
            b[col] = (b[col] or 0) + row[col]
    return [buckets[k] for k in sorted(buckets)]
