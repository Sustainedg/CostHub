# -*- coding: utf-8 -*-
"""跨层共享的数据契约。

四层之间只通过这两个类型通信：

    RawRecord      第一层「连接器」的产出。保留厂商原始字段，只做最小整形，
                   不做任何口径判断（不合并、不换算、不改写供应商名）。

    Expense        第二层「标准化」的产出，也是第三层「费用管理中心」的落库单位，
                   第四层「业务出口」的唯一输入。字段含义在全系统唯一。

分层规则（重要）：
  * 连接器 **不得** 直接产出 Expense，必须先产出 RawRecord；
  * 标准化层是唯一允许改写金额/时间/币种/供应商/费用类型/交易编号的地方；
  * 上层（Hub / Integrations）只认 Expense，不认厂商私有字段。
"""

from __future__ import annotations

import calendar
import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional

# --------------------------------------------------------------------------- #
# 枚举
# --------------------------------------------------------------------------- #
GRANULARITIES = ["DAY", "MONTH"]

RECORD_TYPE_DETAIL = "detail"
RECORD_TYPE_TOTAL = "total"
RECORD_TYPES = [RECORD_TYPE_DETAIL, RECORD_TYPE_TOTAL]

#: 事实类型：费用 / 用量 / 余额。L2 按此路由到不同的表，避免用量与余额
#: 污染费用主表（``expenses``）以及由它派生的对账与异常检测。
FACT_KIND_COST = "cost"
FACT_KIND_USAGE = "usage"
FACT_KIND_BALANCE = "balance"
FACT_KINDS = [FACT_KIND_COST, FACT_KIND_USAGE, FACT_KIND_BALANCE]

#: 交易编号作用域。``global``：交易号全局唯一（云账单的账单号等）；
#: ``account``：交易号只在账号内唯一（文件型 / SaaS / 局部 ID），入库前需带上账号前缀。
TXN_SCOPE_GLOBAL = "global"
TXN_SCOPE_ACCOUNT = "account"

#: 连接器可映射的规范属性键（``Expense.attributes`` 的取值域）。
CANONICAL_ATTRIBUTES = (
    "api_key",
    "project",
    "model",
    "service",
    "region",
    "workspace",
    "sku",
    "instance",
    "cost_center",
)

#: 账本状态：``active`` 参与一切统计；``superseded`` 是被全量快照替换掉的旧行，
#: 只在审计（``include_superseded=True``）时可见。
LEDGER_STATUS_ACTIVE = "active"
LEDGER_STATUS_SUPERSEDED = "superseded"

# --------------------------------------------------------------------------- #
# 统一供应商字典（第二层把厂商原始名映射到这里）
# --------------------------------------------------------------------------- #
VENDORS: List[Dict[str, str]] = [
    {"code": "aliyun_bailian", "name": "阿里云百炼"},
    {"code": "aliyun_cloud", "name": "阿里云"},
    {"code": "deepseek", "name": "DeepSeek"},
    {"code": "openai", "name": "OpenAI"},
    {"code": "aws", "name": "AWS"},
    {"code": "stripe", "name": "Stripe"},
    {"code": "saas", "name": "SaaS 应用"},
]
VENDOR_NAMES: Dict[str, str] = {v["code"]: v["name"] for v in VENDORS}

# --------------------------------------------------------------------------- #
# 统一费用类型（第二层产出，第三层分类时可在其上再细分）
# --------------------------------------------------------------------------- #
FEE_TYPES: List[Dict[str, str]] = [
    {"code": "usage", "name": "用量计费"},
    {"code": "subscription", "name": "订阅费用"},
    {"code": "prepaid", "name": "预付费"},
    {"code": "postpaid", "name": "后付费"},
    {"code": "seat", "name": "席位费"},
    {"code": "storage", "name": "存储费"},
    {"code": "traffic", "name": "流量费"},
    {"code": "license", "name": "许可费"},
    {"code": "support", "name": "技术支持"},
    {"code": "fee", "name": "服务费"},
    {"code": "tax", "name": "税费"},
    {"code": "refund", "name": "退款"},
    {"code": "credit", "name": "抵扣"},
    {"code": "unknown", "name": "未分类"},
]
FEE_TYPE_NAMES: Dict[str, str] = {f["code"]: f["name"] for f in FEE_TYPES}

# --------------------------------------------------------------------------- #
# 统一费用分类（第三层「费用管理中心」的分类结果）
# --------------------------------------------------------------------------- #
CATEGORIES: List[Dict[str, str]] = [
    {"code": "ai_inference", "name": "AI 推理"},
    {"code": "ai_training", "name": "AI 训练"},
    {"code": "ai_platform", "name": "AI 平台订阅"},
    {"code": "cloud_infra", "name": "云基础设施"},
    {"code": "saas_subscription", "name": "SaaS 订阅"},
    {"code": "payment", "name": "支付与手续费"},
    {"code": "tax", "name": "税费"},
    {"code": "other", "name": "其它"},
]
CATEGORY_NAMES: Dict[str, str] = {c["code"]: c["name"] for c in CATEGORIES}

# --------------------------------------------------------------------------- #
# 维度字典（百炼等厂商提供的业务分组维度）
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
    {"code": "LINE_ITEM", "name": "账单条目"},
    {"code": "PROJECT", "name": "项目"},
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
# 否则月记录挂在当月 1 号，会被误读成某月 1 日一天的花费。
GRANULARITY_NAMES: Dict[str, str] = {
    "DAY": "日数据",
    "MONTH": "月数据",
}

# 渠道（source）-> 业务展示名；未知来源原样返回，不丢信息。
CHANNEL_NAMES: Dict[str, str] = {
    "aliyun_bailian": "阿里云",
    "modelstudio": "阿里云",
    "aliyun_cloud": "阿里云",
    "deepseek": "DeepSeek",
    "openai": "OpenAI",
    "aws": "AWS",
    "stripe": "Stripe",
    "saas": "SaaS 应用",
}


def period_label(date: str, granularity: str) -> str:
    """把 (period, granularity) 说成人能看懂的口径描述。

    DAY   -> ``2026-12-04（当天数据）``
    MONTH -> ``2026-12（整月汇总，截止 2026-12-31）``

    月记录挂在当月 1 号（存储约定），这里只做展示翻译，不改存储值。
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


def normalize_dimensions(dims: Optional[Iterable[str]]) -> List[str]:
    """把旧版「API Key + 业务类型 + 基础模型」三维度合并为复合维度。

    三者分别 groupBy 时，同一笔钱会被拆成三套互不对应的记录；合并成
    ``API_KEY_DETAIL`` 后，每条明细同时带三层归属。只配了其中一部分
    维度的用户保持原样，不改变既有口径。
    """
    out: List[str] = []
    for d in dims or []:
        if d and str(d) not in out:
            out.append(str(d))
    if all(d in out for d in LEGACY_DETAIL_DIMENSIONS):
        out = [d for d in out if d not in LEGACY_DETAIL_DIMENSIONS]
        if KEY_DETAIL_DIMENSION not in out:
            out.append(KEY_DETAIL_DIMENSION)
    return out


def channel_name(source: Optional[str]) -> str:
    """内部 source 转业务渠道名；未知来源优先回落到统一供应商名。"""
    if not source:
        return ""
    return CHANNEL_NAMES.get(source) or VENDOR_NAMES.get(source) or source

# --------------------------------------------------------------------------- #
# 连接器运行期注册的元数据（连接器包导入后自动填充）
# --------------------------------------------------------------------------- #
#: 连接器名 -> 声明的元数据（供应商、维度、别名、默认分类）
CONNECTOR_METADATA: Dict[str, Dict[str, Any]] = {}
#: 连接器名 -> {厂商标识: 统一 vendor code}
CONNECTOR_VENDOR_ALIASES: Dict[str, Dict[str, str]] = {}
#: 连接器名 -> 默认统一 vendor code
CONNECTOR_DEFAULT_VENDORS: Dict[str, str] = {}
#: 统一 vendor code -> 默认费用分类（由连接器声明）
CONNECTOR_VENDOR_CATEGORIES: Dict[str, str] = {}


def _normalize_credential_mode(mode: Any) -> Dict[str, Any]:
    """把连接器声明的凭证模式规整成 ``{"mode": ..., "label": ...}``。

    允许连接器用字符串（``"ak_env"``）或字典（``{"mode": "ak", "label": "..."}``）
    两种写法声明；设置页只依赖 ``mode`` 字段，``label`` 缺省时为空。
    """
    if isinstance(mode, dict):
        code = str(mode.get("mode") or "").strip()
        label = str(mode.get("label") or "").strip()
    else:
        code = str(mode or "").strip()
        label = ""
    return {"mode": code, "label": label} if code else {"mode": "", "label": label}


def register_connector_metadata(
    connector: str,
    vendor: str = "",
    label: str = "",
    vendor_aliases: Optional[Dict[str, str]] = None,
    dimensions: Optional[List[Dict[str, str]]] = None,
    default_category: str = "",
    txn_scope: str = TXN_SCOPE_GLOBAL,
    full_snapshot: bool = False,
    dimension_mapping: Optional[Dict[str, str]] = None,
    credential_modes: Optional[List[Any]] = None,
) -> None:
    """登记连接器声明的供应商词典、维度词典与默认分类。

    词典在运行期原地扩展，因此 ``/api/meta``、标准化层和分类层无需修改共享表
    就能识别新平台。重复注册同一连接器时以最后一次声明为准。

    多厂商语义（Phase 2）也在这里登记：``txn_scope``（身份作用域）、
    ``full_snapshot``（是否按窗口返回全量快照）、``dimension_mapping``
    （厂商维度 -> 规范属性）与 ``credential_modes``（设置页可用的凭证模式）。

    ``connector`` 为空字符串时抛 :class:`ValueError`。
    """
    connector = str(connector or "").strip()
    vendor = str(vendor or "").strip()
    if not connector:
        raise ValueError("connector 不能为空")

    if vendor:
        if vendor not in VENDOR_NAMES:
            name = str(label or vendor)
            VENDORS.append({"code": vendor, "name": name})
            VENDOR_NAMES[vendor] = name
        CONNECTOR_DEFAULT_VENDORS[connector] = vendor

    aliases: Dict[str, str] = {}
    for raw, code in (vendor_aliases or {}).items():
        if raw and code:
            aliases[str(raw)] = str(code)
    if vendor:
        aliases.setdefault(vendor, vendor)
    if aliases:
        table = CONNECTOR_VENDOR_ALIASES.setdefault(connector, {})
        table.update(aliases)

    dims: List[Dict[str, str]] = []
    for dim in dimensions or []:
        if isinstance(dim, dict):
            code = str(dim.get("code") or "").strip()
            name = str(dim.get("name") or code)
        else:
            code = str(dim or "").strip()
            name = code
        if not code:
            continue
        dims.append({"code": code, "name": name})
        if code not in DIMENSION_NAMES:
            DIMENSIONS.append({"code": code, "name": name})
            DIMENSION_NAMES[code] = name

    if default_category and vendor:
        CONNECTOR_VENDOR_CATEGORIES[vendor] = str(default_category)

    # 渠道展示名默认取连接器 label；已显式声明的渠道名（如阿里云）保持不动，
    # 这样新增厂商只需在连接器类上声明 label，无需再改这张共享表。
    if connector not in CHANNEL_NAMES:
        CHANNEL_NAMES[connector] = str(label or connector)

    CONNECTOR_METADATA[connector] = {
        "vendor": vendor,
        "label": str(label or ""),
        "vendor_aliases": dict(aliases),
        "dimensions": dims,
        "default_category": str(default_category or ""),
        "txn_scope": str(txn_scope or TXN_SCOPE_GLOBAL),
        "full_snapshot": bool(full_snapshot),
        "dimension_mapping": {
            str(k): str(v) for k, v in (dimension_mapping or {}).items() if k and v
        },
        "credential_modes": [_normalize_credential_mode(m) for m in (credential_modes or [])],
    }


# --------------------------------------------------------------------------- #
# RawRecord —— 第一层产出
# --------------------------------------------------------------------------- #
@dataclass
class ConnectorCapabilities:
    """连接器能力声明的强类型视图（与 ``BaseConnector.capabilities`` 字典同构）。

    保留字典形态是为了兼容既有 ``/api/meta`` 输出；本 dataclass 供需要类型信息的
    调用方按需构造，不改变连接器目前的声明方式。
    """

    granularities: List[str] = field(default_factory=lambda: ["DAY", "MONTH"])
    emits_total: bool = False
    fact_kinds: List[str] = field(default_factory=lambda: [FACT_KIND_COST])
    data_start_date: Optional[str] = None
    max_span_days: Optional[int] = None
    max_span_months: Optional[int] = None
    settle_lag_days: int = 0
    txn_scope: str = TXN_SCOPE_GLOBAL
    full_snapshot: bool = False
    feeds: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """转成普通字典（可直接塞进 ``capabilities``）。"""
        return {
            "granularities": list(self.granularities),
            "emits_total": bool(self.emits_total),
            "fact_kinds": list(self.fact_kinds),
            "data_start_date": self.data_start_date,
            "max_span_days": self.max_span_days,
            "max_span_months": self.max_span_months,
            "settle_lag_days": int(self.settle_lag_days),
            "txn_scope": self.txn_scope,
            "full_snapshot": bool(self.full_snapshot),
            "feeds": list(self.feeds),
        }


@dataclass
class RawRecord:
    """连接器产出的原始记录。

    字段语义刻意保持「厂商原样」：
      - ``occurred_at`` 允许是 ``YYYY-MM-DD``、``YYYY-MM``、``YYYYMMDD`` 或完整 ISO 时间戳，
        由标准化层统一解析；
      - ``vendor`` 是厂商自己的标识（如 ``aliyun_bailian``、``AWS``），标准化层再映射；
      - ``record_type`` 用 ``total`` 标记「周期合计行」，避免下游重复累加。
    """

    connector: str                          # 连接器名（= 数据来源）
    vendor: str                             # 厂商原始标识
    account: str                            # 账号标识
    occurred_at: str                        # 原始时间
    amount: Optional[float] = None          # 含税金额
    currency: Optional[str] = None          # 币种
    tax_amount: Optional[float] = None      # 税额
    pretax_amount: Optional[float] = None   # 不含税金额
    transaction_id: Optional[str] = None    # 厂商侧交易编号（账单号 / invoice id / 用量记录 id）
    fee_type: Optional[str] = None          # 厂商侧费用类型
    category: Optional[str] = None          # 厂商侧分类（若有）
    item: Optional[str] = None              # 商品 / 服务项
    quantity: Optional[float] = None        # 数量（如 token 数、请求数）
    unit: Optional[str] = None              # 数量单位
    granularity: str = "DAY"                # DAY | MONTH
    record_type: str = RECORD_TYPE_DETAIL   # detail | total
    kind: str = FACT_KIND_COST              # cost | usage | balance
    feed: str = ""                          # 同一连接器下的取数/数据流标识（可空）
    dimensions: Dict[str, Any] = field(default_factory=dict)   # 厂商分组维度
    raw: Dict[str, Any] = field(default_factory=dict)          # 原始响应片段（归档用）

    def to_dict(self) -> Dict[str, Any]:
        """转成普通字典（JSON 可序列化，dimensions / raw 至少是空字典）。"""
        d = asdict(self)
        d["dimensions"] = self.dimensions or {}
        d["raw"] = self.raw or {}
        return d


# --------------------------------------------------------------------------- #
# Expense —— 第二层产出，第三/四层的唯一输入
# --------------------------------------------------------------------------- #
@dataclass
class Expense:
    """一条标准化后的费用。

    金额三件套：
      - ``amount``      原币金额（含税）
      - ``currency``    原币
      - ``amount_base`` 折算到基准币后的金额（默认 CNY）
    """
    transaction_id: str                     # 统一交易编号（全局幂等键的来源）
    source: str                             # 连接器名
    vendor: str                             # 统一供应商（见 VENDORS）
    account: str
    occurred_at: str                        # ISO8601（UTC）
    period: str                             # 归属期：DAY=YYYY-MM-DD，MONTH=当月 1 号
    granularity: str                        # DAY | MONTH
    record_type: str                        # detail | total
    amount: float                           # 原币金额（含税）
    currency: str                           # 原币
    amount_base: float                      # 基准币金额
    base_currency: str                      # 基准币
    exchange_rate: float                    # 使用的汇率（原币 -> 基准币）
    tax_amount: Optional[float] = None
    pretax_amount: Optional[float] = None
    fee_type: str = "unknown"               # 统一费用类型
    category: str = "other"                 # 统一费用分类（第三层可覆盖）
    item: str = ""                          # 商品 / 服务项
    quantity: Optional[float] = None
    unit: Optional[str] = None
    dimensions: Dict[str, Any] = field(default_factory=dict)
    dedup_key: str = ""                     # 去重键（由 core 计算，下游只读）
    flags: List[str] = field(default_factory=list)   # 异常标记（第三层写入）
    raw: Dict[str, Any] = field(default_factory=dict)
    ingested_at: Optional[str] = None
    # ---- Phase 2：接入点身份、规范属性与快照账本 ----
    source_id: str = ""                     # 接入点：connector:account[:feed]
    attributes: Dict[str, Any] = field(default_factory=dict)  # 规范属性（model/service/...）
    ledger_status: str = LEDGER_STATUS_ACTIVE                 # active | superseded
    first_run_id: Optional[int] = None      # 首次入库的采集批次
    last_run_id: Optional[int] = None       # 最近一次触及的采集批次

    # ------------------------------------------------------------------ #
    def to_dict(self) -> Dict[str, Any]:
        """转成普通字典（JSON 可序列化，dimensions / flags / raw 至少是空容器）。"""
        d = asdict(self)
        d["dimensions"] = self.dimensions or {}
        d["flags"] = self.flags or []
        d["raw"] = self.raw or {}
        return d

    def to_row(self) -> tuple:
        """转成落库用的 30 列元组（顺序与 ``db.EXPENSE_COLUMNS`` 去掉 id/updated_at 后一致）。"""
        return (
            self.transaction_id,
            self.source,
            self.vendor,
            self.account,
            self.occurred_at,
            self.period,
            self.granularity,
            self.record_type,
            self.amount,
            self.currency,
            self.amount_base,
            self.base_currency,
            self.exchange_rate,
            self.tax_amount,
            self.pretax_amount,
            self.fee_type,
            self.category,
            self.item,
            self.quantity,
            self.unit or "",
            json.dumps(self.dimensions or {}, ensure_ascii=False, sort_keys=True),
            self.dedup_key,
            json.dumps(self.flags or [], ensure_ascii=False),
            json.dumps(self.raw or {}, ensure_ascii=False),
            self.ingested_at or "",
            self.source_id or "",
            json.dumps(self.attributes or {}, ensure_ascii=False, sort_keys=True),
            self.ledger_status or LEDGER_STATUS_ACTIVE,
            self.first_run_id,
            self.last_run_id,
        )

    @staticmethod
    def from_row(row) -> "Expense":
        """从 ``sqlite3.Row`` / 映射构造 Expense（JSON 列解析失败时回落为空值）。"""
        def _json(col, default):
            try:
                v = row[col]
                return json.loads(v) if v else default
            except (json.JSONDecodeError, TypeError, KeyError, IndexError):
                return default

        def _get(col, default=None):
            try:
                return row[col]
            except (KeyError, IndexError):
                return default

        return Expense(
            transaction_id=row["transaction_id"],
            source=row["source"],
            vendor=row["vendor"],
            account=row["account"],
            occurred_at=row["occurred_at"],
            period=row["period"],
            granularity=row["granularity"],
            record_type=row["record_type"],
            amount=row["amount"],
            currency=row["currency"],
            amount_base=row["amount_base"],
            base_currency=row["base_currency"],
            exchange_rate=row["exchange_rate"],
            tax_amount=row["tax_amount"],
            pretax_amount=row["pretax_amount"],
            fee_type=row["fee_type"],
            category=row["category"],
            item=row["item"] or "",
            quantity=row["quantity"],
            unit=row["unit"] or None,
            dimensions=_json("dimensions", {}),
            dedup_key=row["dedup_key"] or "",
            flags=_json("flags", []),
            raw=_json("raw", {}),
            ingested_at=row["ingested_at"] or None,
            source_id=str(_get("source_id", "") or ""),
            attributes=_json("attributes", {}),
            ledger_status=str(_get("ledger_status", LEDGER_STATUS_ACTIVE) or LEDGER_STATUS_ACTIVE),
            first_run_id=_get("first_run_id", None),
            last_run_id=_get("last_run_id", None),
        )


# --------------------------------------------------------------------------- #
# 接入点标识
# --------------------------------------------------------------------------- #
def make_source_id(connector: str, account: str = "", feed: str = "") -> str:
    """接入点标识：``connector:account``，有 ``feed`` 时追加 ``:feed``。

    同一厂商用不同取数方式（feed）或不同账号采集时 ``source_id`` 不同，
    跨账号 / 跨取数方式零撞键；全量快照替换也以它为作用域。
    """
    base = f"{connector or ''}:{account or ''}"
    return f"{base}:{feed}" if feed else base


# --------------------------------------------------------------------------- #
# 用量事实 / 余额快照（Phase 2 分表）
# --------------------------------------------------------------------------- #
def _json_load(value: Any, default: Any) -> Any:
    try:
        return json.loads(value) if value else default
    except (json.JSONDecodeError, TypeError):
        return default


@dataclass
class UsageFact:
    """用量事实（token 数 / 请求数等）。**不进 expenses**，单独落 ``usage_facts``。"""

    source: str
    vendor: str
    account: str = ""
    occurred_at: str = ""
    period: str = ""
    granularity: str = "DAY"
    metric: str = "usage"
    item: str = ""
    quantity: Optional[float] = None
    unit: str = ""
    dimensions: Dict[str, Any] = field(default_factory=dict)
    attributes: Dict[str, Any] = field(default_factory=dict)
    source_id: str = ""
    dedup_key: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)
    ingested_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["dimensions"] = self.dimensions or {}
        d["attributes"] = self.attributes or {}
        d["raw"] = self.raw or {}
        return d

    def to_row(self) -> tuple:
        """落库用的 17 列元组（顺序同 ``db.USAGE_FACT_COLUMNS`` 去掉 id/updated_at）。"""
        return (
            self.source_id or "",
            self.source,
            self.vendor,
            self.account or "",
            self.occurred_at,
            self.period,
            self.granularity or "DAY",
            self.metric or "usage",
            self.item or "",
            self.quantity,
            self.unit or "",
            json.dumps(self.dimensions or {}, ensure_ascii=False, sort_keys=True),
            json.dumps(self.attributes or {}, ensure_ascii=False, sort_keys=True),
            self.dedup_key,
            json.dumps(self.raw or {}, ensure_ascii=False),
            self.ingested_at or "",
        )

    @staticmethod
    def from_row(row) -> "UsageFact":
        def _get(col, default=None):
            try:
                return row[col]
            except (KeyError, IndexError):
                return default

        return UsageFact(
            source=_get("source", "") or "",
            vendor=_get("vendor", "") or "",
            account=_get("account", "") or "",
            occurred_at=_get("occurred_at", "") or "",
            period=_get("period", "") or "",
            granularity=_get("granularity", "DAY") or "DAY",
            metric=_get("metric", "usage") or "usage",
            item=_get("item", "") or "",
            quantity=_get("quantity"),
            unit=_get("unit", "") or "",
            dimensions=_json_load(_get("dimensions"), {}),
            attributes=_json_load(_get("attributes"), {}),
            source_id=_get("source_id", "") or "",
            dedup_key=_get("dedup_key", "") or "",
            raw=_json_load(_get("raw"), {}),
            ingested_at=_get("ingested_at"),
        )


@dataclass
class BalanceSnapshot:
    """余额快照。**不进 expenses**，单独落 ``balance_snapshots``。"""

    source: str
    vendor: str
    account: str = ""
    as_of: str = ""
    currency: str = "CNY"
    balance: float = 0.0
    source_id: str = ""
    dedup_key: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)
    ingested_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["raw"] = self.raw or {}
        return d

    def to_row(self) -> tuple:
        """落库用的 10 列元组（顺序同 ``db.BALANCE_SNAPSHOT_COLUMNS`` 去掉 id）。"""
        return (
            self.source_id or "",
            self.source,
            self.vendor,
            self.account or "",
            self.as_of,
            self.currency or "CNY",
            float(self.balance or 0),
            self.dedup_key,
            json.dumps(self.raw or {}, ensure_ascii=False),
            self.ingested_at or "",
        )

    @staticmethod
    def from_row(row) -> "BalanceSnapshot":
        def _get(col, default=None):
            try:
                return row[col]
            except (KeyError, IndexError):
                return default

        return BalanceSnapshot(
            source=_get("source", "") or "",
            vendor=_get("vendor", "") or "",
            account=_get("account", "") or "",
            as_of=_get("as_of", "") or "",
            currency=_get("currency", "CNY") or "CNY",
            balance=float(_get("balance", 0) or 0),
            source_id=_get("source_id", "") or "",
            dedup_key=_get("dedup_key", "") or "",
            raw=_json_load(_get("raw"), {}),
            ingested_at=_get("ingested_at"),
        )


def compute_usage_dedup_key(fact: UsageFact) -> str:
    """用量事实去重键：按接入点 + 周期 + 指标 + 条目 + 单位 + 维度生成稳定哈希。"""
    dims = json.dumps(fact.dimensions or {}, ensure_ascii=False, sort_keys=True)
    payload = "|".join([
        "usage",
        fact.source,
        fact.source_id or "",
        fact.account or "",
        fact.period or "",
        (fact.granularity or "DAY").upper(),
        fact.metric or "",
        fact.item or "",
        fact.unit or "",
        dims,
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def compute_balance_dedup_key(snapshot: BalanceSnapshot) -> str:
    """余额快照去重键：同一接入点 / 日期 / 币种只保留最新一条。"""
    payload = "|".join([
        "balance",
        snapshot.source,
        snapshot.source_id or "",
        snapshot.account or "",
        snapshot.as_of or "",
        (snapshot.currency or "").upper(),
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


# --------------------------------------------------------------------------- #
# 去重键
# --------------------------------------------------------------------------- #
def compute_dedup_key(expense: Expense) -> str:
    """计算去重键。

    规则：
      1. 有交易编号 -> 用 ``txn:<source>:<transaction_id>``，最精确；
      2. 没有交易编号 -> 用业务字段哈希
         ``biz:<source>:<account>:<period>:<granularity>:<record_type>:<item>:<currency>:<dimensions>``。

    交易编号为空时退化成业务哈希，是为了在「同一个账单条目被多个来源重复上报」时
    仍能识别出重复。

    record_type 参与哈希：``detail`` 与 ``total`` 是两种行，不能互相覆盖。

    币种参与哈希：同一个周期、同一个条目如果分别以 CNY 和 USD 上报，
    它们是两笔不同的消费，不能因为业务字段相同就互相覆盖。
    """
    if expense.transaction_id:
        payload = f"txn|{expense.source}|{expense.transaction_id}"
    else:
        dims = json.dumps(expense.dimensions or {}, ensure_ascii=False, sort_keys=True)
        payload = "|".join([
            "biz",
            expense.source,
            expense.account,
            expense.period,
            expense.granularity,
            expense.record_type,
            expense.item or "",
            (expense.currency or "").upper(),
            dims,
        ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


# --------------------------------------------------------------------------- #
# 账本字段（第四层导出 Excel / CSV / 记账系统时统一使用）
# --------------------------------------------------------------------------- #
LEDGER_FIELDS: List[str] = [
    "period",
    "occurred_at",
    "account",
    "source",
    "vendor",
    "transaction_id",
    "item",
    "fee_type",
    "category",
    "amount",
    "currency",
    "amount_base",
    "base_currency",
    "tax_amount",
    "pretax_amount",
    "quantity",
    "unit",
    "granularity",
    "record_type",
    "channel",
    "api_key",
    "maas_type",
    "name",
    "granularity_name",
    "period_label",
]

#: 业务视角账本列（渠道 / 账号 / Key / 业务类型 / 名称 / 数据口径 / 日期 / 金额 / 税）
BUSINESS_LEDGER_FIELDS: List[str] = [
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


def expense_business_fields(expense: Expense) -> Dict[str, Any]:
    """Expense -> 业务视角的派生字段（渠道 / Key / 业务类型 / 名称 / 口径标签）。"""
    attrs = expense.attributes or {}
    dims = expense.dimensions or {}
    raw = expense.raw or {}
    api_key = str(
        attrs.get("api_key")
        or dims.get("API_KEY_ID")
        or dims.get("api_key")
        or raw.get("api_key")
        or ""
    )
    maas_type = str(
        raw.get("maas_type_name")
        or dims.get("MAAS_TYPE_NAME")
        or attrs.get("service")
        or raw.get("maas_type")
        or dims.get("MAAS_TYPE")
        or dims.get("maas_type")
        or ""
    )
    if not maas_type and "MAAS_TYPE" in dims:
        maas_type = expense.item or str(dims.get("MAAS_TYPE") or "")
    base_model = str(dims.get("BASE_MODEL", "") or "")
    name = str(
        raw.get("base_model_name")
        or dims.get("BASE_MODEL_NAME")
        or attrs.get("model")
        or expense.item
        or attrs.get("sku")
        or base_model
        or ""
    )
    return {
        "channel": channel_name(expense.source),
        "api_key": api_key,
        "maas_type": maas_type,
        "name": name,
        "granularity_name": GRANULARITY_NAMES.get(
            (expense.granularity or "").upper(), expense.granularity or ""
        ),
        "period_label": period_label(expense.period, expense.granularity),
    }


def expense_to_ledger_row(expense: Expense) -> Dict[str, Any]:
    """Expense -> 账本行（字典，值已转成字符串/数字）。"""
    row = {
        "period": expense.period,
        "occurred_at": expense.occurred_at,
        "account": expense.account,
        "source": expense.source,
        "vendor": expense.vendor,
        "transaction_id": expense.transaction_id,
        "item": expense.item or "",
        "fee_type": expense.fee_type,
        "category": expense.category,
        "amount": "" if expense.amount is None else expense.amount,
        "currency": expense.currency or "",
        "amount_base": "" if expense.amount_base is None else expense.amount_base,
        "base_currency": expense.base_currency or "",
        "tax_amount": "" if expense.tax_amount is None else expense.tax_amount,
        "pretax_amount": "" if expense.pretax_amount is None else expense.pretax_amount,
        "quantity": "" if expense.quantity is None else expense.quantity,
        "unit": expense.unit or "",
        "granularity": expense.granularity,
        "record_type": expense.record_type,
    }
    row.update(expense_business_fields(expense))
    return row


def ledger_rows(expenses: Iterable[Expense]) -> List[Dict[str, Any]]:
    """把一批 Expense 转成业务视角 9 列账本行。

    - 同时存在明细与合计行时剔除合计行（避免重复计钱）；整批只有合计行时保留；
    - 同一业务键按「口径 + 日期」分组累加，不跨日、不跨月合并；
    - 返回字段固定为 :data:`BUSINESS_LEDGER_FIELDS`。
    """
    recs = list(expenses or [])
    has_detail = any(r.record_type != RECORD_TYPE_TOTAL for r in recs)
    buckets: Dict[tuple, Dict[str, Any]] = {}
    for expense in recs:
        if expense.record_type == RECORD_TYPE_TOTAL and has_detail:
            continue
        biz = expense_business_fields(expense)
        row = {
            "channel": biz["channel"],
            "account": expense.account or "",
            "api_key": biz["api_key"],
            "maas_type": biz["maas_type"],
            "name": biz["name"],
            "granularity_name": biz["granularity_name"],
            "period_label": biz["period_label"],
            "amount": "" if expense.amount is None else expense.amount,
            "tax_amount": "" if expense.tax_amount is None else expense.tax_amount,
        }
        key = (
            row["channel"],
            row["account"],
            row["api_key"],
            row["maas_type"],
            row["name"],
            row["granularity_name"],
            row["period_label"],
        )
        existing = buckets.get(key)
        if existing is None:
            buckets[key] = row
            continue
        for col in ("amount", "tax_amount"):
            if row[col] == "":
                continue
            existing[col] = round(float(existing[col] or 0) + float(row[col]), 6)
    return [buckets[k] for k in sorted(buckets)]


__all__ = [
    "GRANULARITIES",
    "RECORD_TYPES",
    "RECORD_TYPE_DETAIL",
    "RECORD_TYPE_TOTAL",
    "FACT_KIND_COST",
    "FACT_KIND_USAGE",
    "FACT_KIND_BALANCE",
    "FACT_KINDS",
    "TXN_SCOPE_GLOBAL",
    "TXN_SCOPE_ACCOUNT",
    "CANONICAL_ATTRIBUTES",
    "LEDGER_STATUS_ACTIVE",
    "LEDGER_STATUS_SUPERSEDED",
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
    "CHANNEL_NAMES",
    "period_label",
    "normalize_dimensions",
    "channel_name",
    "expense_business_fields",
    "CONNECTOR_METADATA",
    "CONNECTOR_VENDOR_ALIASES",
    "CONNECTOR_DEFAULT_VENDORS",
    "CONNECTOR_VENDOR_CATEGORIES",
    "register_connector_metadata",
    "make_source_id",
    "ConnectorCapabilities",
    "RawRecord",
    "Expense",
    "UsageFact",
    "BalanceSnapshot",
    "compute_usage_dedup_key",
    "compute_balance_dedup_key",
    "compute_dedup_key",
    "LEDGER_FIELDS",
    "BUSINESS_LEDGER_FIELDS",
    "expense_to_ledger_row",
    "ledger_rows",
]
