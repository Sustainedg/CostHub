# -*- coding: utf-8 -*-
"""第二层 · 时间统一。

系统内部对时间只有两种理解：

    occurred_at  发生时间（ISO8601，UTC）
    period      归属期（DAY -> YYYY-MM-DD；MONTH -> 当月 1 号）

厂商给的时间五花八门，这里全部收敛：
    ``2026-12-01`` / ``20261201`` / ``2026/12/01`` / ``2026-12`` /
    ``2026-12-01 08:30:00`` / ``2026-12-01T08:30:00Z`` / unix 秒 / unix 毫秒
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Optional, Tuple

from ..core.errors import NormalizationError

_DATE_FORMATS = [
    "%Y-%m-%d",
    "%Y%m%d",
    "%Y/%m/%d",
    "%Y.%m.%d",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y/%m/%d %H:%M:%S",
    "%d/%m/%Y",
    "%m/%d/%Y",
    "%Y年%m月%d日",
]


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_datetime(raw: object) -> Optional[datetime]:
    """把各种时间写法解析成 UTC datetime；解析不出来返回 None。"""
    if raw is None or raw == "":
        return None

    # unix 时间戳（秒 / 毫秒）
    if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.isdigit() and len(raw) >= 9):
        ts = float(raw)
        if ts > 1e11:  # 毫秒
            ts = ts / 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    if isinstance(raw, datetime):
        return _to_utc(raw)
    if isinstance(raw, date):
        return datetime(raw.year, raw.month, raw.day, tzinfo=timezone.utc)

    s = str(raw).strip()
    if not s:
        return None

    # 带 Z / 时区的 ISO8601
    try:
        iso = s.replace("Z", "+00:00") if s.endswith("Z") else s
        return _to_utc(datetime.fromisoformat(iso))
    except ValueError:
        pass

    for fmt in _DATE_FORMATS:
        try:
            return _to_utc(datetime.strptime(s, fmt))
        except ValueError:
            continue

    # 兜底：截取前面的日期部分
    for sep in (" ", "T"):
        if sep in s:
            head = s.split(sep, 1)[0]
            for fmt in _DATE_FORMATS[:4]:
                try:
                    return _to_utc(datetime.strptime(head, fmt))
                except ValueError:
                    continue
    return None


def parse_period(
    raw: object, granularity: str = "DAY"
) -> Optional[Tuple[str, str]]:
    """返回 ``(occurred_at, period)``，两者都是字符串。

    ``occurred_at`` 形如 ``2026-12-01T00:00:00Z``；
    ``period`` 按粒度：DAY -> ``2026-12-01``，MONTH -> ``2026-12-01``。
    """
    dt = parse_datetime(raw)
    if dt is None:
        return None
    gran = (granularity or "DAY").upper()
    if gran == "MONTH":
        period = date(dt.year, dt.month, 1).strftime("%Y-%m-%d")
    else:
        period = dt.strftime("%Y-%m-%d")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ"), period


def month_of(period: str) -> str:
    """归属期 -> YYYY-MM。"""
    if not period:
        return ""
    return str(period)[:7]


def day_of(period: str) -> str:
    """归属期 -> YYYY-MM-DD。"""
    if not period:
        return ""
    p = str(period)
    if len(p) >= 10:
        return p[:10]
    if len(p) == 7:
        return f"{p}-01"
    return p


def require_period(raw: object, granularity: str = "DAY") -> Tuple[str, str]:
    """解析失败时抛 NormalizationError。"""
    got = parse_period(raw, granularity)
    if got is None:
        raise NormalizationError(f"无法解析时间: {raw!r}")
    return got


__all__ = [
    "parse_datetime",
    "parse_period",
    "month_of",
    "day_of",
    "require_period",
]
