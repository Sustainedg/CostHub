# -*- coding: utf-8 -*-
"""第一层连接器：DeepSeek 开放平台。

数据来源：
    - GET https://api.deepseek.com/user/balance   账户余额（CNY / USD）
    - 本地账单文件（控制台导出的 CSV）
    - 本地余额快照目录（相邻快照差值推算每日消耗）

**关于厂商能力的实话**：DeepSeek 开放平台目前 **没有** 公开的用量明细 / 账单 API，
对外只有 ``/user/balance`` 余额查询接口。因此本连接器提供三条取数路径，按优先级自动选择：

    1. ``options["statement_file"]``：控制台导出的 CSV 账单文件（最准确）。
    2. ``options["snapshots_dir"]``：本地同步的余额快照目录，用相邻两次余额差值推算每日消耗。
    3. 兜底调用 ``GET /user/balance``，产出一条 ``RECORD_TYPE_TOTAL`` 记录表示
       **当前预付余额**（``dimensions["BALANCE_TYPE"] = "total_balance"``，
       ``item = "DeepSeek 账户余额"``，``fee_type = "prepaid"``）。
       注意这条记录表示的是「余额」而不是「花费」，第二层标准化时需自行判断口径。

本模块只负责把厂商响应翻译成 ``RawRecord``：金额、币种、时间、供应商名保持厂商原样。
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import urllib.error
import urllib.request
from datetime import date
from typing import Any, Dict, List, Optional

from ..core.errors import ConnectorError
from ..core.models import RECORD_TYPE_DETAIL, RECORD_TYPE_TOTAL, RawRecord
from ..core.redact import redact_text, redact_url
from .base import BaseConnector, register

SOURCE = "deepseek"
VENDOR = "deepseek"

BASE_URL = "https://api.deepseek.com"
BALANCE_PATH = "/user/balance"
USER_AGENT = "costhub/1.0 (+https://github.com/costhub)"
DEFAULT_TIMEOUT = 30


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _norm_key(text: Any) -> str:
    """表头/字段名归一化：去空白、下划线、连字符、斜杠，转小写。

    这样 ``日期/Date``、``billing_date``、``Billing Date`` 都能落到同一个 key 上。
    """
    s = str(text or "").strip().lower()
    s = re.sub(r"[\s_\-/\\.,()\[\]]+", "", s)
    return s


def _to_float(value: Any) -> Optional[float]:
    """宽松地把金额字符串转成 float。

    兼容 ``"0.01"``、``"¥0.01"``、``"0.01 CNY"``、``"1,234.56"``、``"$3"``。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    text = text.replace(",", "")
    match = re.search(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _pick_key(
    keys: List[str], candidates: List[str], used: Optional[set] = None
) -> Optional[str]:
    """在一堆表头里挑出最匹配的一个。

    先做「归一化后完全相等」的精确匹配，再做包含匹配；``used`` 里的 key 视为已被占用。
    """
    used = used or set()
    norm_map = {}
    for k in keys:
        if k in used:
            continue
        norm_map.setdefault(_norm_key(k), k)
    for cand in candidates:
        nc = _norm_key(cand)
        if not nc:
            continue
        if nc in norm_map:
            return norm_map[nc]
    for cand in candidates:
        nc = _norm_key(cand)
        if not nc:
            continue
        for nk, original in norm_map.items():
            if nc and nc in nk:
                return original
    return None


def _cell(row: Dict[str, Any], key: Optional[str]) -> Any:
    if key is None:
        return None
    return row.get(key)


def _norm_date(text: Any) -> Optional[str]:
    """把各种日期写法归一成 ``YYYY-MM-DD`` 或 ``YYYY-MM``。"""
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    s = s.replace("/", "-").replace(".", "-")
    # 2026-01-02T03:04:05 -> 取日期部分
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


def _http_get_json(
    url: str, headers: Dict[str, str], timeout: int = DEFAULT_TIMEOUT
) -> Dict[str, Any]:
    """标准库 urllib 发 GET 并解析 JSON。失败一律抛 ConnectorError。

    错误信息里的 URL 经 ``redact_url`` 去掉查询串，响应体 / 异常文本经
    ``redact_text`` 脱敏，避免把查询串或凭证写进日志。
    """
    safe_url = redact_url(url)
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:  # noqa: PERF203
        detail = ""
        try:
            detail = redact_text(exc.read().decode("utf-8", "replace"))[:500]
        except Exception:  # noqa: BLE001
            detail = ""
        raise ConnectorError(
            f"HTTP {exc.code} {safe_url} -> {detail or redact_text(exc.reason)}"
        ) from exc
    except urllib.error.URLError as exc:
        raise ConnectorError(
            f"网络请求失败 {safe_url} -> {redact_text(exc.reason)}"
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise ConnectorError(f"网络请求失败 {safe_url} -> {redact_text(exc)}") from exc
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise ConnectorError(f"响应不是合法 JSON {safe_url} -> {exc}") from exc


# --------------------------------------------------------------------------- #
# 纯解析函数（无网络，单元测试直接调）
# --------------------------------------------------------------------------- #
def parse_balance_response(
    payload: Dict[str, Any],
    account: str,
    occurred_at: Optional[str] = None,
    warnings: Optional[List[str]] = None,
) -> List[RawRecord]:
    """把 ``/user/balance`` 响应翻译成 RawRecord。

    每次调用产出一条 ``RECORD_TYPE_TOTAL`` 记录，表示 **当前预付余额**
    （``dimensions["BALANCE_TYPE"] = "total_balance"``）。
    余额不是费用，这一点由第二层标准化时决定如何入账。
    无法解析 ``total_balance`` 的条目会跳过并记进 ``warnings``（含币种定位）。
    """
    records: List[RawRecord] = []
    if not isinstance(payload, dict):
        return records
    infos = payload.get("balance_infos") or []
    day = occurred_at or date.today().strftime("%Y-%m-%d")
    for index, info in enumerate(infos, start=1):
        if not isinstance(info, dict):
            if warnings is not None:
                warnings.append(f"DeepSeek 余额第 {index} 条不是对象，已跳过")
            continue
        raw_balance = info.get("total_balance")
        amount = _to_float(raw_balance)
        if amount is None:
            if warnings is not None:
                warnings.append(
                    f"DeepSeek 余额第 {index} 条（currency={info.get('currency')!r}）"
                    f"缺少或无法解析 total_balance（{raw_balance!r}），已跳过"
                )
            continue
        currency = info.get("currency")
        records.append(
            RawRecord(
                connector=SOURCE,
                vendor=VENDOR,
                account=account,
                occurred_at=day,
                amount=amount,
                currency=currency,
                fee_type="prepaid",
                item="DeepSeek 账户余额",
                granularity="DAY",
                record_type=RECORD_TYPE_TOTAL,
                dimensions={"BALANCE_TYPE": "total_balance"},
                raw=dict(info),
            )
        )
    return records


def parse_statement_rows(
    rows: List[Dict[str, Any]],
    account: str,
    default_currency: Optional[str] = None,
    warnings: Optional[List[str]] = None,
) -> List[RawRecord]:
    """把 CSV 账单行翻译成 RawRecord。

    宽容匹配表头：
        日期 / Date / 账期 / 时间
        模型 / Model / 模型名称
        用量 / Usage / Tokens / Token 数量
        费用 / Fee / 金额 / Amount / Cost
        币种 / Currency

    缺少日期或无法解析金额的行会跳过并记进 ``warnings``（含行号）。
    """
    records: List[RawRecord] = []
    if not rows:
        return records
    keys = list(rows[0].keys())
    used: set = set()

    date_key = _pick_key(keys, ["日期", "date", "时间", "time", "账期", "period"], used)
    if date_key:
        used.add(date_key)
    model_key = _pick_key(keys, ["模型", "model", "模型名称", "model_name"], used)
    if model_key:
        used.add(model_key)
    usage_key = _pick_key(keys, ["用量", "usage", "tokens", "token数量", "token数"], used)
    if usage_key:
        used.add(usage_key)
    fee_key = _pick_key(
        keys, ["费用", "fee", "金额", "amount", "cost", "消费金额", "扣费"], used
    )
    if fee_key:
        used.add(fee_key)
    currency_key = _pick_key(keys, ["币种", "currency", "货币"], used)

    for index, row in enumerate(rows, start=1):
        occurred = _norm_date(_cell(row, date_key))
        if not occurred:
            if warnings is not None:
                warnings.append(f"DeepSeek 账单第 {index} 行缺少或无法解析日期，已跳过")
            continue
        raw_fee = _cell(row, fee_key)
        amount = _to_float(raw_fee)
        if amount is None:
            if warnings is not None:
                warnings.append(
                    f"DeepSeek 账单第 {index} 行缺少或无法解析费用金额（{raw_fee!r}），已跳过"
                )
            continue
        currency = _cell(row, currency_key) or default_currency
        model = _cell(row, model_key)
        usage = _to_float(_cell(row, usage_key))
        granularity = "MONTH" if len(occurred) == 7 else "DAY"
        dims: Dict[str, Any] = {}
        if model:
            dims["MODEL"] = str(model)
        records.append(
            RawRecord(
                connector=SOURCE,
                vendor=VENDOR,
                account=account,
                occurred_at=occurred,
                amount=amount,
                currency=currency,
                quantity=usage,
                unit="tokens" if usage is not None else None,
                fee_type="usage",
                item=str(model) if model else "DeepSeek 用量",
                granularity=granularity,
                record_type=RECORD_TYPE_DETAIL,
                dimensions=dims,
                raw=dict(row),
            )
        )
    return records


def parse_statement_text(
    text: str,
    account: str,
    warnings: Optional[List[str]] = None,
) -> List[RawRecord]:
    """解析 CSV 文本（DeepSeek 控制台导出的账单）；坏行说明写进 ``warnings``。"""
    if not text or not text.strip():
        return []
    reader = csv.DictReader(io.StringIO(text))
    rows = [dict(r) for r in reader]
    return parse_statement_rows(rows, account, warnings=warnings)


def parse_statement_file(
    path: str,
    account: str,
    warnings: Optional[List[str]] = None,
) -> List[RawRecord]:
    """从 CSV / JSON 账单文件解析 RawRecord；坏行说明写进 ``warnings``。"""
    if not path or not os.path.isfile(path):
        raise ConnectorError(f"DeepSeek 账单文件不存在: {path}")
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            text = fh.read()
    except OSError as exc:
        raise ConnectorError(f"读取 DeepSeek 账单文件失败 {path} -> {exc}") from exc

    if path.lower().endswith(".json"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConnectorError(f"DeepSeek 账单文件不是合法 JSON {path} -> {exc}") from exc
        if isinstance(data, dict):
            data = data.get("items") or data.get("data") or data.get("rows") or []
        if not isinstance(data, list):
            raise ConnectorError(f"DeepSeek 账单 JSON 结构无法识别: {path}")
        return parse_statement_rows([dict(r) for r in data], account, warnings=warnings)
    return parse_statement_text(text, account, warnings=warnings)


def parse_balance_snapshot(payload: Any) -> List[Dict[str, Any]]:
    """把一个快照文件的内容解析成统一的快照列表。

    支持三种结构：
        * ``[{"date": ..., "total_balance": ..., "currency": ...}, ...]``
        * ``{"snapshots": [...]}`` / ``{"items": [...]}``
        * ``{"2026-01-01": {"total_balance": ...}, ...}``（日期 -> 余额）
    """
    out: List[Dict[str, Any]] = []

    def _one(item: Any, default_day: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if not isinstance(item, dict):
            return None
        day = _norm_date(
            item.get("date")
            or item.get("day")
            or item.get("timestamp")
            or item.get("time")
            or item.get("快照时间")
            or default_day
        )
        if not day:
            return None
        total = _to_float(
            item.get("total_balance")
            if item.get("total_balance") is not None
            else item.get("balance")
            if item.get("balance") is not None
            else item.get("余额")
        )
        if total is None:
            return None
        currency = item.get("currency") or item.get("币种")
        return {"date": day, "total_balance": total, "currency": currency}

    if isinstance(payload, list):
        for item in payload:
            snap = _one(item)
            if snap:
                out.append(snap)
        return out

    if not isinstance(payload, dict):
        return out

    for key in ("snapshots", "items", "data", "records"):
        if isinstance(payload.get(key), list):
            return parse_balance_snapshot(payload[key])

    # 日期 -> 余额 映射
    for key, value in payload.items():
        day = _norm_date(key)
        if not day:
            continue
        if isinstance(value, (int, float)):
            out.append({"date": day, "total_balance": float(value), "currency": None})
        else:
            snap = _one(value, default_day=day)
            if snap:
                out.append(snap)
    if out:
        return out

    snap = _one(payload)
    return [snap] if snap else []


def parse_balance_snapshots(
    snapshots: List[Dict[str, Any]],
    account: str,
    warnings: Optional[List[str]] = None,
) -> List[RawRecord]:
    """用相邻两次余额快照的差值推算每日消耗。

    余额下降视为消耗（正数），余额上升视为充值（不产出费用记录）。
    余额无法解析的相邻快照对会跳过并记进 ``warnings``（含两侧日期）。
    """
    records: List[RawRecord] = []
    if not snapshots:
        return records
    ordered = sorted(
        [s for s in snapshots if isinstance(s, dict) and s.get("date")],
        key=lambda s: str(s.get("date")),
    )
    for prev, curr in zip(ordered, ordered[1:]):
        try:
            delta = float(prev["total_balance"]) - float(curr["total_balance"])
        except (KeyError, TypeError, ValueError):
            if warnings is not None:
                warnings.append(
                    f"DeepSeek 余额快照 {prev.get('date')!r} / {curr.get('date')!r} "
                    f"余额无法解析，已跳过"
                )
            continue
        if delta <= 0:
            continue
        currency = curr.get("currency") or prev.get("currency")
        records.append(
            RawRecord(
                connector=SOURCE,
                vendor=VENDOR,
                account=account,
                occurred_at=str(curr["date"]),
                amount=delta,
                currency=currency,
                fee_type="prepaid",
                item="DeepSeek 余额消耗",
                granularity="DAY",
                record_type=RECORD_TYPE_DETAIL,
                dimensions={"BALANCE_TYPE": "consumption"},
                raw={"prev": dict(prev), "curr": dict(curr)},
            )
        )
    return records


def load_balance_snapshots(directory: str) -> List[Dict[str, Any]]:
    """读取快照目录下的全部 ``*.json`` / ``*.csv`` 快照文件。"""
    snapshots: List[Dict[str, Any]] = []
    if not directory or not os.path.isdir(directory):
        raise ConnectorError(f"DeepSeek 余额快照目录不存在: {directory}")
    for name in sorted(os.listdir(directory)):
        path = os.path.join(directory, name)
        if not os.path.isfile(path):
            continue
        lower = name.lower()
        try:
            if lower.endswith(".json"):
                with open(path, "r", encoding="utf-8-sig") as fh:
                    snapshots.extend(parse_balance_snapshot(json.load(fh)))
            elif lower.endswith(".csv"):
                with open(path, "r", encoding="utf-8-sig") as fh:
                    reader = csv.DictReader(fh)
                    snapshots.extend(parse_balance_snapshot([dict(r) for r in reader]))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConnectorError(
                f"读取 DeepSeek 余额快照失败 {path} -> {exc}"
            ) from exc
    return snapshots


# --------------------------------------------------------------------------- #
# 连接器实现
# --------------------------------------------------------------------------- #
@register(SOURCE)
class DeepSeekConnector(BaseConnector):
    """DeepSeek 开放平台连接器（余额 / 账单文件 / 余额快照差值）。"""

    name = SOURCE
    vendor = VENDOR
    label = "DeepSeek"
    supports_dimensions = False
    default_options = {"base_url": BASE_URL, "timeout": DEFAULT_TIMEOUT}
    credential_fields = ["api_key"]
    default_api_key_env = "DEEPSEEK_API_KEY"
    capabilities = {
        "granularities": ["DAY", "MONTH"],
        "emits_total": False,
        "record_kinds": ["cost", "balance"],
        "data_start_date": None,
    }
    vendor_aliases = {
        "deepseek": "deepseek",
        "DeepSeek": "deepseek",
        "深度求索": "deepseek",
        "api.deepseek.com": "deepseek",
    }
    dimension_catalog = [
        {"code": "BALANCE_TYPE", "name": "余额类型"},
        {"code": "MODEL", "name": "模型"},
    ]
    default_category = "ai_inference"

    def __init__(self, account: str, options: Optional[Dict[str, Any]] = None):
        super().__init__(account, options)
        self.base_url = (self.opt("base_url") or BASE_URL).rstrip("/")
        self.timeout = int(self.opt("timeout") or DEFAULT_TIMEOUT)
        self._api_key: Optional[str] = None

    # ------------------------------------------------------------------ #
    @property
    def api_key(self) -> str:
        """惰性解析 DeepSeek API Key（只在真正发请求时才要求配置）。"""
        if self._api_key is None:
            self._api_key = self.resolve_secret(
                "api_key", "token", "deepseek_api_key"
            ) or ""
        return self._api_key

    # ------------------------------------------------------------------ #
    def fetch_balance(self, start: str = "", end: str = "") -> Dict[str, Any]:
        """GET /user/balance。失败抛 ConnectorError（含时间范围，URL 已脱敏）。"""
        url = f"{self.base_url}{BALANCE_PATH}"
        safe_url = redact_url(url)
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        try:
            return _http_get_json(url, headers, timeout=self.timeout)
        except ConnectorError as exc:
            raise ConnectorError(
                f"DeepSeek 余额查询失败 [{start}~{end}] {safe_url} -> {exc}"
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise ConnectorError(
                f"DeepSeek 余额查询失败 [{start}~{end}] {safe_url} -> {exc}"
            ) from exc

    # ------------------------------------------------------------------ #
    def collect(
        self,
        start: str,
        end: str,
        granularity: str = "DAY",
        dimensions: Optional[List[str]] = None,
    ) -> List[RawRecord]:
        """采集原始记录。优先级：账单文件 > 余额快照差值 > 余额接口。

        被跳过的坏行 / 坏快照会记进 ``warnings``（含行号或快照日期）。
        """
        self.clear_warnings()
        statement_file = self.opt("statement_file")
        if statement_file:
            try:
                return parse_statement_file(
                    str(statement_file), self.account, warnings=self._warnings
                )
            except ConnectorError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise ConnectorError(
                    f"DeepSeek 账单解析失败 [{start}~{end}] {statement_file} -> {exc}"
                ) from exc

        snapshots_dir = self.opt("snapshots_dir")
        if snapshots_dir:
            try:
                snapshots = load_balance_snapshots(str(snapshots_dir))
            except ConnectorError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise ConnectorError(
                    f"DeepSeek 余额快照读取失败 [{start}~{end}] {snapshots_dir} -> {exc}"
                ) from exc
            return parse_balance_snapshots(
                snapshots, self.account, warnings=self._warnings
            )

        payload = self.fetch_balance(start, end)
        return parse_balance_response(
            payload, self.account, occurred_at=end or None, warnings=self._warnings
        )


__all__ = [
    "DeepSeekConnector",
    "SOURCE",
    "VENDOR",
    "parse_balance_response",
    "parse_statement_rows",
    "parse_statement_text",
    "parse_statement_file",
    "parse_balance_snapshot",
    "parse_balance_snapshots",
    "load_balance_snapshots",
]
