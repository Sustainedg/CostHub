# -*- coding: utf-8 -*-
"""第一层连接器：SaaS 订阅（手工账单 / CSV）。

数据来源：**本地账单文件**。SaaS 厂商（Notion、Figma、JetBrains、Slack、GitHub、
阿里云盘……）普遍 **没有** 公开的用量 API，能拿到的就是控制台里下载的账单文件，
所以本连接器实现的是一个 CSV / JSON 账单导入器：

    - ``options["statement_file"]``：单个账单文件（``.csv`` 或 ``.json``）；
    - ``options["statements_dir"]``：目录，把里面所有 ``*.csv`` / ``*.json`` 都导进来；
    - ``options["fixed_cost"]`` + ``options["billing_cycle"]``：固定订阅模式，
      按区间内的每个计费周期产出一条 MONTH 粒度的记录。

CSV 表头是宽容匹配的（大小写、空格、下划线不敏感）：

    日期 / date / billing_date / period / transaction_date
    金额 / amount / total / cost / charge / 费用
    币种 / currency / currency_code
    供应商 / vendor / service / provider / app
    项目 / item / description / plan / product / 备注
    费用类型 / fee_type / type / category
    交易编号 / transaction_id / invoice_id / bill_id / order_id
    税额 / tax / tax_amount / vat

金额缺失或无法解析的行会被 **跳过** 并记进 ``warnings``，不会让整份导入失败。

注意：具体的 SaaS 产品名 **不写进 ``vendor``**（``vendor`` 恒为 ``"saas"``），
而是放到 ``dimensions["SAAS_APP"]``；具体产品名到统一供应商的映射由第二层做。
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from ..core.errors import ConnectorError
from ..core.models import RECORD_TYPE_DETAIL, RECORD_TYPE_TOTAL, RawRecord
from ..core.redact import redact_text
from .base import BaseConnector, register

SOURCE = "saas"
VENDOR = "saas"


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _norm_key(text: Any) -> str:
    """表头归一化：去空白、下划线、连字符、斜杠、括号，转小写。"""
    s = str(text or "").strip().lower()
    return re.sub(r"[\s_\-/\\.,()\[\]]+", "", s)


def _pick_key(
    keys: List[str], candidates: List[str], exclude: Optional[List[str]] = None
) -> Optional[str]:
    """在表头里挑出最匹配的一个。

    先做「归一化后完全相等」的精确匹配，再做包含匹配；
    包含匹配时优先选择更具体的候选词（候选词按给定顺序）。
    """
    exclude_norm = {_norm_key(e) for e in (exclude or [])}
    norm_map: Dict[str, str] = {}
    for k in keys:
        nk = _norm_key(k)
        if nk in exclude_norm:
            continue
        norm_map.setdefault(nk, k)
    for cand in candidates:
        nc = _norm_key(cand)
        if nc and nc in norm_map:
            return norm_map[nc]
    for cand in candidates:
        nc = _norm_key(cand)
        if not nc:
            continue
        best: Optional[str] = None
        best_len = 10 ** 6
        for nk, original in norm_map.items():
            if nc in nk and len(nk) < best_len:
                best = original
                best_len = len(nk)
        if best:
            return best
    return None


def _to_float(value: Any) -> Optional[float]:
    """宽松地把金额字符串转 float，兼容 ``¥1,234.50``、``$12``、``12.3 CNY``。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    match = re.search(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _norm_date(text: Any) -> Optional[str]:
    """把日期归一成 ``YYYY-MM-DD`` 或 ``YYYY-MM``（保留厂商粒度）。"""
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    s = s.replace("/", "-").replace(".", "-")
    if "T" in s:
        s = s.split("T", 1)[0]
    if " " in s and len(s) > 10:
        s = s.split(" ", 1)[0]
    parts = s.split("-")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        return f"{int(parts[0]):04d}-{int(parts[1]):02d}"
    if len(parts) == 3 and all(p.isdigit() for p in parts):
        return f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
    if s.isdigit() and len(s) == 8:
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return None


def _is_month_bucket(text: Any) -> bool:
    """日期字符串是否是 ``YYYY-MM`` 形态。"""
    s = str(text or "").strip()
    return bool(re.match(r"^\d{4}-\d{1,2}$", s))


def _slug(text: Any) -> str:
    """生成 slug（用于固定订阅的 transaction_id）。"""
    s = re.sub(r"[^0-9a-zA-Z]+", "-", str(text or "")).strip("-").lower()
    return s or "saas"


def _parse_month(value: str) -> Tuple[int, int]:
    """``YYYY-MM`` -> (year, month)。"""
    parts = str(value).split("-")
    return int(parts[0]), int(parts[1])


# --------------------------------------------------------------------------- #
# 列名候选
# --------------------------------------------------------------------------- #
COLUMN_ALIASES: Dict[str, List[str]] = {
    "record_type": ["record_type", "记录类型", "recordtype"],
    "date": ["日期", "billing_date", "transaction_date", "date", "period", "月份", "账期"],
    "amount": ["金额", "total", "amount", "cost", "charge", "费用"],
    "currency": ["币种", "currency", "currency_code"],
    "vendor": ["供应商", "vendor", "service", "provider", "app"],
    "item": ["项目", "item", "description", "plan", "product", "备注"],
    "fee_type": ["费用类型", "fee_type", "type", "category"],
    "transaction_id": [
        "交易编号",
        "transaction_id",
        "invoice_id",
        "bill_id",
        "order_id",
    ],
    "tax": ["税额", "tax_amount", "tax", "vat"],
}

# 出现这些列名时，行的时间粒度按月理解
PERIOD_HINTS = ("period", "月份", "账期")


# --------------------------------------------------------------------------- #
# 纯解析函数（无网络，单元测试直接调）
# --------------------------------------------------------------------------- #
def parse_statement_rows(
    rows: List[Dict[str, Any]],
    account: str = "",
    default_currency: Optional[str] = None,
    source_name: str = "",
) -> Tuple[List[RawRecord], List[str]]:
    """把账单行（list of dict）翻译成 RawRecord。

    返回 ``(records, warnings)``：金额缺失 / 无法解析的行会被跳过并写进 ``warnings``。
    """
    records: List[RawRecord] = []
    warnings: List[str] = []
    if not rows:
        return records, warnings

    keys: List[str] = []
    for row in rows:
        for k in row.keys():
            if k not in keys:
                keys.append(k)

    record_type_key = _pick_key(keys, COLUMN_ALIASES["record_type"])
    date_key = _pick_key(keys, COLUMN_ALIASES["date"], exclude=[record_type_key])
    fee_type_key = _pick_key(keys, COLUMN_ALIASES["fee_type"], exclude=[record_type_key])
    amount_key = _pick_key(
        keys,
        COLUMN_ALIASES["amount"],
        exclude=[record_type_key, date_key, fee_type_key, "Subtotal"],
    )
    currency_key = _pick_key(keys, COLUMN_ALIASES["currency"])
    vendor_key = _pick_key(keys, COLUMN_ALIASES["vendor"])
    item_key = _pick_key(keys, COLUMN_ALIASES["item"])
    txn_key = _pick_key(keys, COLUMN_ALIASES["transaction_id"])
    tax_key = _pick_key(keys, COLUMN_ALIASES["tax"])

    # 出现「账期 / period / 月份」列时，行的时间粒度按月理解
    date_is_period = any(hint in _norm_key(k) for k in keys for hint in PERIOD_HINTS)

    for idx, row in enumerate(rows):
        where = f"{source_name or '账单'} 第 {idx + 1} 行"

        raw_date = row.get(date_key) if date_key else None
        occurred = _norm_date(raw_date)
        if not occurred:
            warnings.append(f"{where}: 缺少或无法解析日期，已跳过")
            continue

        raw_amount = row.get(amount_key) if amount_key else None
        amount = _to_float(raw_amount)
        if amount is None:
            warnings.append(f"{where}: 缺少或无法解析金额（{raw_amount!r}），已跳过")
            continue

        currency = (row.get(currency_key) if currency_key else None) or default_currency

        saas_app = str(row.get(vendor_key) or "").strip() if vendor_key else ""
        item = str(row.get(item_key) or "").strip() if item_key else ""
        if not item:
            item = saas_app or "SaaS 订阅"

        fee_type = str(row.get(fee_type_key) or "").strip() if fee_type_key else ""
        txn_id = str(row.get(txn_key) or "").strip() if txn_key else ""
        tax_amount = _to_float(row.get(tax_key)) if tax_key else None

        record_type = RECORD_TYPE_DETAIL
        if record_type_key:
            explicit = str(row.get(record_type_key) or "").strip().lower()
            if explicit in ("total", "合计", "总计", "汇总"):
                record_type = RECORD_TYPE_TOTAL
            elif explicit in ("detail", "明细"):
                record_type = RECORD_TYPE_DETAIL

        granularity = "MONTH" if (date_is_period or _is_month_bucket(raw_date)) else "DAY"

        dims: Dict[str, Any] = {}
        if saas_app:
            dims["SAAS_APP"] = saas_app

        records.append(
            RawRecord(
                connector=SOURCE,
                vendor=VENDOR,
                account=account,
                occurred_at=occurred,
                amount=amount,
                currency=currency,
                tax_amount=tax_amount,
                pretax_amount=None,
                transaction_id=txn_id or None,
                fee_type=fee_type or None,
                category=None,
                item=item,
                quantity=None,
                unit=None,
                granularity=granularity,
                record_type=record_type,
                dimensions=dims,
                raw=dict(row),
            )
        )
    return records, warnings


def parse_statement_text(
    text: str,
    account: str = "",
    default_currency: Optional[str] = None,
    source_name: str = "",
) -> Tuple[List[RawRecord], List[str]]:
    """解析 CSV 文本，返回 ``(records, warnings)``；``source_name`` 用于定位警告。"""
    if not text or not text.strip():
        return [], []
    reader = csv.DictReader(io.StringIO(text))
    rows = [dict(r) for r in reader]
    return parse_statement_rows(
        rows,
        account=account,
        default_currency=default_currency,
        source_name=source_name,
    )


def parse_statement_file(
    path: str, account: str = "", default_currency: Optional[str] = None
) -> Tuple[List[RawRecord], List[str]]:
    """解析账单文件（``.csv`` 或 ``.json``），返回 ``(records, warnings)``。

    JSON 支持三种结构：顶层 list、``{"items": [...]}``、``{"data": [...]}``。
    """
    if not path or not os.path.isfile(path):
        raise ConnectorError(f"SaaS 账单文件不存在: {path}")
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            text = fh.read()
    except OSError as exc:
        raise ConnectorError(
            f"读取 SaaS 账单文件失败 {path} -> {redact_text(exc)}"
        ) from exc

    name = os.path.basename(path)
    if path.lower().endswith(".json"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConnectorError(
                f"SaaS 账单文件不是合法 JSON {path} -> {redact_text(exc)}"
            ) from exc
        if isinstance(data, dict):
            for key in ("items", "data", "rows", "records"):
                if isinstance(data.get(key), list):
                    data = data[key]
                    break
            else:
                data = []
        if not isinstance(data, list):
            raise ConnectorError(f"SaaS 账单 JSON 结构无法识别: {path}")
        rows = [dict(r) for r in data if isinstance(r, dict)]
        return parse_statement_rows(
            rows, account=account, default_currency=default_currency, source_name=name
        )

    return parse_statement_text(
        text, account=account, default_currency=default_currency, source_name=name
    )


def parse_fixed_cost(
    start: str,
    end: str,
    amount: float,
    app: str,
    billing_cycle: str = "monthly",
    account: str = "",
    currency: Optional[str] = None,
    item: Optional[str] = None,
    warnings: Optional[List[str]] = None,
) -> List[RawRecord]:
    """固定订阅模式：按区间内的每个计费周期产出一条 MONTH 粒度记录。

    ``billing_cycle`` 支持 ``monthly``（默认，每月一条）与 ``yearly`` / ``annual``
    （每年一条，落在该年首月）。

    交易编号为 ``saas-{app}-{account}-fixed-{YYYY-MM}``：含账号段，
    同一订阅挂到不同账号时不会互相覆盖（账号为空时用 ``default``）。
    区间无法解析时返回空列表并写进 ``warnings``。
    """
    records: List[RawRecord] = []
    try:
        s_y, s_m = _parse_month(start[:7])
        e_y, e_m = _parse_month(end[:7])
    except (ValueError, IndexError):
        if warnings is not None:
            warnings.append(
                f"SaaS 固定订阅区间无法解析（start={start!r}, end={end!r}），未生成记录"
            )
        return records

    cycle = str(billing_cycle or "monthly").strip().lower()
    step = 12 if cycle in ("yearly", "annual", "year", "年") else 1
    account_slug = _slug(account or "default")

    year, month = s_y, s_m
    while (year, month) <= (e_y, e_m):
        label = f"{year:04d}-{month:02d}"
        records.append(
            RawRecord(
                connector=SOURCE,
                vendor=VENDOR,
                account=account,
                occurred_at=label,
                amount=float(amount),
                currency=currency,
                transaction_id=f"saas-{_slug(app)}-{account_slug}-fixed-{label}",
                fee_type="subscription",
                category=None,
                item=item or app or "SaaS 订阅",
                granularity="MONTH",
                record_type=RECORD_TYPE_DETAIL,
                dimensions={"SAAS_APP": app, "BILLING_CYCLE": cycle},
                raw={"mode": "fixed_cost", "cycle": cycle},
            )
        )
        idx = year * 12 + (month - 1) + step
        year, month = idx // 12, idx % 12 + 1

    return records


# --------------------------------------------------------------------------- #
# 连接器实现
# --------------------------------------------------------------------------- #
@register(SOURCE)
class SaaSConnector(BaseConnector):
    """SaaS 订阅账单导入连接器（CSV / JSON / 固定订阅）。"""

    name = SOURCE
    vendor = VENDOR
    label = "SaaS 应用"
    supports_dimensions = False
    requires_credentials = False
    credential_fields = []
    txn_scope = "account"
    full_snapshot = False
    dimension_mapping = {"SAAS_APP": "service"}
    credential_modes = [{"mode": "none", "label": "无需凭证（本地账单文件）"}]
    description = "SaaS 订阅账单导入（CSV / JSON / 固定订阅），无需凭证。"
    config_schema = [
        {"key": "currency", "label": "默认币种", "type": "string", "default": "CNY",
         "group": "general"},
        {"key": "statement_file", "label": "单个账单文件", "type": "string",
         "default": None, "group": "general"},
        {"key": "statements_dir", "label": "账单目录", "type": "string",
         "default": None,
         "description": "导入目录里全部 *.csv / *.json", "group": "general"},
        {"key": "fixed_cost", "label": "固定订阅金额", "type": "number",
         "default": None,
         "description": "设置后走固定订阅模式，无需账单文件", "group": "general"},
        {"key": "billing_cycle", "label": "计费周期", "type": "select",
         "default": "monthly", "options": ["monthly", "yearly"], "group": "general"},
        {"key": "app", "label": "SaaS 应用名", "type": "string", "default": None,
         "description": "固定订阅模式的归属应用，留空用账号名",
         "group": "general"},
        {"key": "item", "label": "费用项", "type": "string", "default": None,
         "group": "advanced"},
    ]
    capabilities = {
        "granularities": ["DAY", "MONTH"],
        "emits_total": False,
        "record_kinds": ["cost"],
        "data_start_date": None,
    }
    vendor_aliases = {
        "saas": "saas",
        "SaaS": "saas",
        "saas_app": "saas",
    }
    dimension_catalog = [
        {"code": "SAAS_APP", "name": "SaaS 应用"},
        {"code": "BILLING_CYCLE", "name": "计费周期"},
    ]
    default_category = "saas_subscription"

    def __init__(self, account: str, options: Optional[Dict[str, Any]] = None):
        super().__init__(account, options)
        self.default_currency = self.opt("currency")
        self._warnings: List[str] = []

    # ------------------------------------------------------------------ #
    @property
    def warnings(self) -> List[str]:
        """最近一次导入过程中跳过的行说明。"""
        return list(self._warnings)

    # ------------------------------------------------------------------ #
    def collect(
        self,
        start: str,
        end: str,
        granularity: str = "DAY",
        dimensions: Optional[List[str]] = None,
    ) -> List[RawRecord]:
        """导入账单文件或生成固定订阅记录。"""
        statement_file = self.opt("statement_file")
        statements_dir = self.opt("statements_dir")
        fixed_cost = self.opt("fixed_cost")

        if fixed_cost is not None:
            app = str(self.opt("app") or self.opt("saas_app") or self.account or "")
            cycle = str(self.opt("billing_cycle") or "monthly")
            try:
                amount = float(fixed_cost)
            except (TypeError, ValueError) as exc:
                raise ConnectorError(
                    f"SaaS 固定订阅金额无法解析: {fixed_cost!r}"
                ) from exc
            self._warnings = []
            records = parse_fixed_cost(
                start,
                end,
                amount,
                app=app,
                billing_cycle=cycle,
                account=self.account,
                currency=self.default_currency,
                item=self.opt("item"),
                warnings=self._warnings,
            )
            return records

        if not statement_file and not statements_dir:
            raise ConnectorError(
                "[saas] 未配置账单来源：请设置 options['statement_file']（单个 CSV/JSON 文件）"
                " 或 options['statements_dir']（目录，导入其中全部 *.csv/*.json），"
                " 或用 options['fixed_cost'] + options['billing_cycle'] 走固定订阅模式"
            )

        records: List[RawRecord] = []
        warnings: List[str] = []
        self._warnings = []

        files: List[str] = []
        if statement_file:
            files.append(str(statement_file))
        if statements_dir:
            directory = str(statements_dir)
            if not os.path.isdir(directory):
                raise ConnectorError(f"SaaS 账单目录不存在: {directory}")
            for name in sorted(os.listdir(directory)):
                if name.lower().endswith((".csv", ".json")):
                    files.append(os.path.join(directory, name))

        for path in files:
            try:
                recs, warns = parse_statement_file(
                    path, account=self.account, default_currency=self.default_currency
                )
            except ConnectorError as exc:
                raise ConnectorError(
                    f"SaaS 账单导入失败 [{start}~{end}] {path} -> {redact_text(exc)}"
                ) from (exc.__cause__ or exc)
            except Exception as exc:  # noqa: BLE001
                raise ConnectorError(
                    f"SaaS 账单导入失败 [{start}~{end}] {path} -> {redact_text(exc)}"
                ) from exc
            records.extend(recs)
            warnings.extend(warns)

        self._warnings = warnings
        return records


__all__ = [
    "SaaSConnector",
    "SOURCE",
    "VENDOR",
    "parse_statement_file",
    "parse_statement_text",
    "parse_statement_rows",
    "parse_fixed_cost",
    "COLUMN_ALIASES",
]
