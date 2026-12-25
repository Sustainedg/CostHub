# -*- coding: utf-8 -*-
"""第四层：业务出口基类与注册表。

业务出口是整条链路的「最后一公里」：第三层「费用管理中心」把标准化后的费用
落库并去重之后，由这里把同一份 ``Expense`` 投递到真正的业务系统：

    个人记账系统 · 企业财务系统 · Excel · API · 数据分析

硬性约束（架构红线）：
  * 业务出口 **只认** ``Expense``（外加一个普通 dict 形式的 context）；
    它既看不到 ``RawRecord``，也不允许直接调用连接器；
  * 业务出口 **不得** 写数据库。落库是 Hub 的唯一职责；
  * 项目内只依赖本包与 ``costhub.core``。默认使用标准库，Excel 可选用 openpyxl。
    不得 import ``costhub.hub`` / ``costhub.normalization`` / ``costhub.connectors``
    （既避免循环依赖，也让这一层可以整体替换）。

新增一个业务出口：
    1. 继承 BaseIntegration，实现 ``deliver()`` 返回一份结果报告；
    2. 在 ``costhub/integrations/__init__.py`` 里 import 一下即可生效；
    标准化层、费用管理中心、连接器全部零改动。
"""

from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..core.errors import IntegrationError
from ..core.models import Expense, compute_dedup_key
from ..core.plugins import schema_to_dicts
from ..core.redact import redact_text, redact_url
from ..core.registry import Registry

# 业务出口注册表（第四层）
INTEGRATIONS = Registry("业务出口")

#: sidecar 状态文件后缀（记录已投递的去重键，避免重复记账）
STATE_SUFFIX = ".state.json"

#: HTTP 响应体在错误信息里最多保留的字符数
BODY_TRUNCATE = 500


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def ensure_parent(path: str) -> None:
    """确保文件所在目录存在（不存在就建）。"""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)


def format_number(value: Any, digits: int = 6) -> str:
    """把数字格式化成便于人读 / Excel 读的字符串。

    ``None`` -> 空串；其它数字四舍五入到 ``digits`` 位并去掉多余的 0。
    """
    if value is None or value == "":
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    text = f"{round(number, digits):f}".rstrip("0").rstrip(".")
    return text if text not in ("", "-") else "0"


def state_file_path(target_path: str) -> str:
    """sidecar 状态文件路径：``<目标文件>.state.json``。"""
    return f"{target_path}{STATE_SUFFIX}"


def load_delivered(state_path: str) -> Dict[str, Any]:
    """读取 sidecar 状态文件，返回 ``{dedup_key: 载荷}``。

    文件不存在 / 损坏时返回空字典（视为「什么都没投过」），
    宁可多投一次，也不要因为状态文件坏了就静默丢数据。
    """
    if not state_path or not os.path.exists(state_path):
        return {}
    try:
        with open(state_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    delivered = data.get("delivered") if isinstance(data, dict) else None
    return delivered if isinstance(delivered, dict) else {}


def save_delivered(state_path: str, delivered: Dict[str, Any]) -> None:
    """原子地写回 sidecar 状态文件。"""
    ensure_parent(state_path)
    payload = {"version": 1, "delivered": delivered}
    tmp = f"{state_path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, state_path)


def split_new(
    expenses: Iterable[Expense], delivered: Dict[str, Any]
) -> Tuple[List[Tuple[str, Expense]], int]:
    """把费用分成「本次新增」与「此前已投递」两部分。

    返回 ``([(dedup_key, expense), ...], skipped)``。
    """
    new_items: List[Tuple[str, Expense]] = []
    skipped = 0
    for expense in expenses:
        key = expense.dedup_key or compute_dedup_key(expense)
        if key in delivered:
            skipped += 1
            continue
        new_items.append((key, expense))
    return new_items, skipped


# --------------------------------------------------------------------------- #
# 粒度隔离
# --------------------------------------------------------------------------- #
#: 粒度常量（DAY / MONTH 是两套独立数据）
GRANULARITY_DAY = "DAY"
GRANULARITY_MONTH = "MONTH"


def split_by_granularity(
    expenses: Iterable[Expense],
) -> Dict[str, List[Expense]]:
    """按粒度把一批费用拆开：``{"DAY": [...], "MONTH": [...]}``。"""
    buckets: Dict[str, List[Expense]] = {}
    for expense in expenses or []:
        key = (expense.granularity or GRANULARITY_DAY).upper()
        buckets.setdefault(key, []).append(expense)
    return buckets


def pick_granularity(
    expenses: Iterable[Expense], want: str = ""
) -> Tuple[str, List[Expense], List[Expense]]:
    """在一批费用里挑出**一套**粒度的数据。

    架构 §3.2：DAY 和 MONTH 是两套独立数据，第四层做任何聚合之前
    必须先决定用哪一套，绝不能把两者加在一起（那正是第三层修掉的翻倍 bug）。
    一行行透传不聚合的出口（个人记账、企业总账、API）不受影响，
    但只要要出「合计」，就必须经过这里。

    选择规则与第三层 ``query._pick_granularity`` 一致：

    * ``want`` 指定了粒度就用它那一套（哪怕这一套是空的）；
    * 没指定时：**有 DAY 用 DAY，只有 MONTH 才用 MONTH**。

    返回 ``(选中的粒度, 选中的费用, 落选的其它粒度费用)``。
    """
    buckets = split_by_granularity(expenses)
    want = (want or "").strip().upper()

    if want:
        chosen = buckets.get(want, [])
        others = [e for key, items in buckets.items() if key != want for e in items]
        return want, chosen, others

    chosen_key = ""
    for key in (GRANULARITY_DAY, GRANULARITY_MONTH):
        if buckets.get(key):
            chosen_key = key
            break
    if not chosen_key:
        return "", [], []

    chosen = buckets[chosen_key]
    others = [e for key, items in buckets.items() if key != chosen_key for e in items]
    return chosen_key, chosen, others


def granularity_breakdown(
    expenses: Iterable[Expense],
) -> List[Dict[str, Any]]:
    """每个粒度各有多少条、多少钱（明细行口径）。

    用来在报告里把「这次算了哪一套、另一套是多少」写清楚，
    避免读者以为报告覆盖了全部数据。
    """
    rows: List[Dict[str, Any]] = []
    for key, items in sorted(split_by_granularity(expenses).items()):
        details = [e for e in items if e.record_type == "detail"]
        rows.append(
            {
                "granularity": key,
                "count": len(items),
                "detail_count": len(details),
                "amount_base": round(
                    sum(float(e.amount_base or 0.0) for e in details), 6
                ),
            }
        )
    return rows


def http_post_json(
    url: str,
    payload: Any,
    headers: Optional[Dict[str, str]] = None,
    method: str = "POST",
    timeout: float = 30.0,
    context: str = "",
) -> Tuple[int, str]:
    """用标准库 urllib 把一个 JSON 报文发出去，返回 ``(状态码, 响应文本)``。

    非 2xx 一律抛 :class:`IntegrationError`，并带上状态码、方法、
    脱敏后的 URL（去掉查询串）与截断（并脱敏）后的响应体，方便排查。
    """
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request_headers = {"Content-Type": "application/json; charset=utf-8"}
    request_headers.update(headers or {})
    request = urllib.request.Request(
        url, data=body, method=method.upper(), headers=request_headers
    )
    prefix = f"{context} " if context else ""
    safe_url = redact_url(url)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            status = int(resp.getcode())
            text = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = redact_text(exc.read().decode("utf-8", errors="replace"))
        raise IntegrationError(
            f"{prefix}请求失败: HTTP {exc.code} {method.upper()} {safe_url}，"
            f"响应: {detail[:BODY_TRUNCATE]}"
        ) from exc
    except urllib.error.URLError as exc:
        raise IntegrationError(
            f"{prefix}请求失败: 无法连接 {safe_url}（{redact_text(exc.reason)}）"
        ) from exc
    except OSError as exc:
        raise IntegrationError(
            f"{prefix}请求失败: {method.upper()} {safe_url} 发生网络错误"
            f"（{redact_text(exc)}）"
        ) from exc
    if status < 200 or status >= 300:
        safe_text = redact_text(text)
        raise IntegrationError(
            f"{prefix}请求失败: HTTP {status} {method.upper()} {safe_url}，"
            f"响应: {safe_text[:BODY_TRUNCATE]}"
        )
    return status, text


# --------------------------------------------------------------------------- #
# 基类
# --------------------------------------------------------------------------- #
class BaseIntegration:
    """所有业务出口的统一接口。"""

    # 业务出口唯一标识
    name: str = "base"
    # 中文显示名
    label: str = "Base"
    #: 需要的 options 键，用于 CLI 做前置校验
    required_options: List[str] = []
    # ---- Phase 3：插件契约元数据 ----
    #: 业务出口遵循的插件 API 版本
    plugin_api_version: int = 1
    #: 通用配置 Schema（``core.plugins.FieldSchema`` 的字典形式）
    config_schema: List[Dict[str, Any]] = []
    #: 一句话说明（供插件市场 / 元信息展示）
    description: str = ""
    #: 投递模式：``append`` 增量追加（默认，按目标账本去重）；
    #: ``snapshot`` 快照报表（重复生成覆盖同一产物，不受已投递键过滤）
    delivery_mode: str = "append"

    def __init__(self, options: Optional[Dict[str, Any]] = None):
        self.options = options or {}

    # ------------------------------------------------------------------ #
    # 投递
    # ------------------------------------------------------------------ #
    def deliver(
        self,
        expenses: List[Expense],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """把费用投递到业务系统。返回一份结果报告（至少含 ok/target/count）。"""
        raise NotImplementedError

    # ------------------------------------------------------------------ #
    # 工具
    # ------------------------------------------------------------------ #
    def opt(self, key: str, default: Any = None) -> Any:
        """读取一项配置；没配（或值为 None）时返回 ``default``。"""
        value = self.options.get(key)
        return default if value is None else value

    def require(self, key: str) -> Any:
        """读取一项必需配置，缺失时抛 :class:`IntegrationError`。"""
        value = self.options.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            raise IntegrationError(
                f"[{self.name}] 缺少必需配置: {key}"
                f"（请检查业务出口的 options）"
            )
        return value

    def idempotency_key(self, expenses: List[Expense]) -> str:
        """基于每条 expense 的 dedup_key 排序后做 sha256。

        同一批数据重复投递时 key 保持不变，接收方据此去重。
        """
        digest = hashlib.sha256()
        keys = sorted(
            (e.dedup_key or compute_dedup_key(e)) for e in (expenses or [])
        )
        digest.update("|".join(keys).encode("utf-8"))
        return digest.hexdigest()

    def validate(self, expenses: List[Expense]) -> None:
        """检查必填 options，缺失时抛 :class:`IntegrationError`。"""
        for key in self.required_options:
            value = self.options.get(key)
            if value is None or (isinstance(value, str) and not value.strip()):
                raise IntegrationError(
                    f"[{self.name}] 缺少必需配置: {key}"
                    f"（请检查业务出口的 options）"
                )

    # ------------------------------------------------------------------ #
    # 元信息（对标 BaseConnector.metadata）
    # ------------------------------------------------------------------ #
    @classmethod
    def metadata(cls) -> Dict[str, Any]:
        """业务出口元信息（供 CLI / ``/api/meta`` 展示，不含任何密钥值）。"""
        return {
            "name": cls.name,
            "label": cls.label,
            "type": cls.name,
            "description": str(getattr(cls, "description", "") or ""),
            "required_options": list(cls.required_options or []),
            "config_schema": schema_to_dicts(
                getattr(cls, "config_schema", None) or []
            ),
            "plugin_api_version": int(
                getattr(cls, "plugin_api_version", 1) or 1
            ),
            "delivery_mode": str(
                getattr(cls, "delivery_mode", "append") or "append"
            ),
        }


# --------------------------------------------------------------------------- #
# 注册表
# --------------------------------------------------------------------------- #
def register(name: str, cls: Optional[type] = None):
    """注册业务出口（转发到 core.Registry）。"""
    return INTEGRATIONS.register(name, cls)


def register_integration(
    name: str,
    cls: type,
    *,
    builtin: bool = True,
    plugin_id: str = "",
    allow_override: bool = False,
) -> type:
    """注册业务出口（含来源追踪），供插件管理器加载外部出口时使用。"""
    return INTEGRATIONS.register(
        name,
        cls,
        builtin=builtin,
        plugin_id=plugin_id,
        allow_override=allow_override,
    )


def get_integration_class(name: str) -> type:
    """按名字取业务出口类；未注册时抛 :class:`IntegrationError`。"""
    try:
        return INTEGRATIONS.get(name)
    except KeyError as e:
        raise IntegrationError(str(e)) from e


def create_integration(
    name: str, options: Optional[Dict[str, Any]] = None
) -> BaseIntegration:
    """按名字创建一个业务出口实例。"""
    return get_integration_class(name)(options=options)


def list_integrations() -> List[str]:
    """列出所有已注册的业务出口名字。"""
    return INTEGRATIONS.names()


__all__ = [
    "BaseIntegration",
    "IntegrationError",
    "INTEGRATIONS",
    "register",
    "register_integration",
    "get_integration_class",
    "create_integration",
    "list_integrations",
    "ensure_parent",
    "format_number",
    "state_file_path",
    "load_delivered",
    "save_delivered",
    "split_new",
    "split_by_granularity",
    "pick_granularity",
    "granularity_breakdown",
    "http_post_json",
    "STATE_SUFFIX",
    "GRANULARITY_DAY",
    "GRANULARITY_MONTH",
]
