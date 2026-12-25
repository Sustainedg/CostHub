# -*- coding: utf-8 -*-
"""跨层共享的日期窗口切分纯函数。

连接器接口普遍对单次查询跨度有限制（例如最多 31 天 / 12 个月），
这里提供统一的切分实现，避免每个连接器各写一套。
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
from typing import List, Optional, Tuple

DEFAULT_MAX_DAYS = 31
DEFAULT_MAX_MONTHS = 12


def _parse_date(value: str) -> date:
    text = str(value or "").strip()
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except (TypeError, ValueError) as exc:
        raise ValueError(f"日期格式应为 YYYY-MM-DD，收到: {value!r}") from exc


def _fmt(d: date) -> str:
    return d.strftime("%Y-%m-%d")


def split_date_span(
    start: str,
    end: str,
    granularity: str = "DAY",
    max_days: Optional[int] = None,
    max_months: Optional[int] = None,
) -> List[Tuple[str, str]]:
    """把 ``[start, end]`` 按粒度与接口跨度上限切分成若干闭区间。

    * ``granularity="DAY"`` 时每段最多 ``max_days`` 天（默认 31 天）；
    * ``granularity="MONTH"`` 时每段最多 ``max_months`` 个月（默认 12 个月），
      每段起点为当月 1 号、终点为覆盖到的当月最后一天。
    * ``end`` 早于 ``start`` 抛 :class:`ValueError`。

    返回 ``[(start, end), ...]``，均为 ``YYYY-MM-DD``。
    """
    s, e = _parse_date(start), _parse_date(end)
    if e < s:
        raise ValueError(f"end({end}) 早于 start({start})")
    days = int(max_days) if max_days else DEFAULT_MAX_DAYS
    months = int(max_months) if max_months else DEFAULT_MAX_MONTHS
    if days <= 0:
        raise ValueError("max_days 必须大于 0")
    if months <= 0:
        raise ValueError("max_months 必须大于 0")

    chunks: List[Tuple[str, str]] = []
    if (granularity or "DAY").upper() == "MONTH":
        cur = s.replace(day=1)
        while cur <= e:
            idx = cur.year * 12 + (cur.month - 1) + (months - 1)
            y, m = idx // 12, idx % 12 + 1
            chunk_end = date(y, m, calendar.monthrange(y, m)[1])
            if chunk_end > e:
                chunk_end = e
            chunks.append((_fmt(cur), _fmt(chunk_end)))
            nxt = y * 12 + (m - 1) + 1
            cur = date(nxt // 12, nxt % 12 + 1, 1)
        return chunks

    cur = s
    while cur <= e:
        chunk_end = min(cur + timedelta(days=days - 1), e)
        chunks.append((_fmt(cur), _fmt(chunk_end)))
        cur = chunk_end + timedelta(days=1)
    return chunks


def split_month_windows(start: str, end: str) -> List[Tuple[str, str, str]]:
    """把 ``[start, end]`` 按自然月切成 ``(YYYY-MM, 段起点, 段终点)`` 列表。

    每段都是单月区间，段起点 / 段终点是实际请求闭区间：首尾月份会按
    ``[start, end]`` 裁剪到日期边界（如 ``2026-10-15 ~ 2026-12-05`` 拆出
    10 月 15~31 日、11 月 1~30 日、12 月 1~5 日三段）。用于只支持单月查询
    的云账单接口（火山引擎 ``BillPeriod`` / 腾讯云 ``Month``）。

    ``end`` 早于 ``start`` 或日期格式非法抛 :class:`ValueError`。
    """
    s, e = _parse_date(start), _parse_date(end)
    if e < s:
        raise ValueError(f"end({end}) 早于 start({start})")
    windows: List[Tuple[str, str, str]] = []
    cur = date(s.year, s.month, 1)
    while cur <= e:
        last = date(cur.year, cur.month, calendar.monthrange(cur.year, cur.month)[1])
        window_start = max(s, cur)
        window_end = min(e, last)
        windows.append((cur.strftime("%Y-%m"), _fmt(window_start), _fmt(window_end)))
        if cur.month == 12:
            cur = date(cur.year + 1, 1, 1)
        else:
            cur = date(cur.year, cur.month + 1, 1)
    return windows


__all__ = [
    "split_date_span",
    "split_month_windows",
    "DEFAULT_MAX_DAYS",
    "DEFAULT_MAX_MONTHS",
]
