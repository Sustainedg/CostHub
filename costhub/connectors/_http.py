# -*- coding: utf-8 -*-
"""第一层 · 连接器共享 HTTP / 重试 / 限流 / 分页工具。

只依赖标准库与 ``core``（错误类型、脱敏函数），供所有连接器复用：

  * :func:`request_json` 统一处理超时、429 / 5xx 退避重试、``Retry-After``、
    网络异常转换与 URL/凭据脱敏；
  * :func:`paginate` 统一翻页并在达到上限时通过 ``on_truncate`` 留下 warning。

错误消息中不会出现请求头或查询串里的凭证。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from ..core.errors import ConnectorError
from ..core.redact import redact_text, redact_url
from ..core.timewindow import split_date_span

DEFAULT_TIMEOUT = 30
DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_BASE = 0.5
DEFAULT_RETRY_STATUSES = (429, 500, 502, 503, 504)
_ORIGINAL_SLEEP = time.sleep


def _retry_after_seconds(headers: Any) -> Optional[float]:
    """解析响应头 ``Retry-After``（秒数或 HTTP 日期）；无法解析时返回 None。"""
    if not headers:
        return None
    raw = None
    for key in ("Retry-After", "retry-after"):
        try:
            value = headers.get(key)
        except AttributeError:
            value = None
        if value is not None:
            raw = value
            break
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
            value = (when.timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            return None
    if value < 0:
        return 0.0
    return value


def _error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        body = exc.read()
        if isinstance(body, bytes):
            body = body.decode("utf-8", "replace")
        return redact_text(body)[:500]
    except Exception:  # noqa: BLE001 - 读响应体失败不影响抛错
        return ""
    # pragma: no cover


def request_json(
    method: str,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    body: Any = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_base: float = DEFAULT_BACKOFF_BASE,
    retry_statuses: Sequence[int] = DEFAULT_RETRY_STATUSES,
    sleep_fn: Callable[[float], Any] = time.sleep,
) -> Any:
    """发送 HTTP 请求并解析 JSON，失败统一抛 :class:`ConnectorError`。

    * ``429`` / ``5xx`` / 网络异常按指数退避重试 ``max_retries`` 次；
      响应头带 ``Retry-After`` 时优先按它等待；
    * 最终失败的异常保留原始 ``HTTPError`` / ``URLError`` 为 ``__cause__``；
    * 所有错误消息中的 URL 经 :func:`redact_url` 去掉查询串与用户信息，
      响应体与异常文本经 :func:`redact_text` 脱敏，不记录请求头。

    ``body`` 为 ``str`` / ``bytes`` 时原样发送；为字典/列表时按 JSON 编码并
    自动补 ``Content-Type: application/json``。
    """
    safe_url = redact_url(url)
    req_headers: Dict[str, str] = dict(headers or {})
    payload: Optional[bytes]
    if body is None:
        payload = None
    elif isinstance(body, bytes):
        payload = body
    elif isinstance(body, str):
        payload = body.encode("utf-8")
    else:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")

    retry_set = {int(s) for s in (retry_statuses or ())}
    attempts = max(0, int(max_retries)) + 1
    # 若调用方没有显式传自定义 sleep_fn，则动态读取 time.sleep，
    # 方便测试 patch 全局 time.sleep 而不真正等待。
    sleeper = time.sleep if sleep_fn is _ORIGINAL_SLEEP else sleep_fn

    def _delay(attempt: int, headers_obj: Any = None) -> float:
        retry_after = _retry_after_seconds(headers_obj)
        if retry_after is not None:
            return float(retry_after)
        return float(backoff_base) * (2 ** attempt)

    for attempt in range(attempts):
        request = urllib.request.Request(
            url,
            data=payload,
            headers=req_headers,
            method=(method or "GET").upper(),
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                raw = resp.read()
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            status = int(getattr(exc, "code", 0) or 0)
            if status in retry_set and attempt < attempts - 1:
                sleeper(_delay(attempt, getattr(exc, "headers", None)))
                continue
            detail = _error_detail(exc)
            reason = redact_text(getattr(exc, "reason", "") or "")
            raise ConnectorError(
                f"HTTP {status} {safe_url} -> {detail or reason}"
            ) from exc
        except urllib.error.URLError as exc:
            if attempt < attempts - 1:
                sleeper(float(backoff_base) * (2 ** attempt))
                continue
            raise ConnectorError(
                f"网络请求失败 {safe_url} -> {redact_text(getattr(exc, 'reason', exc))}"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 超时/连接中断等统一处理
            if attempt < attempts - 1:
                sleeper(float(backoff_base) * (2 ** attempt))
                continue
            raise ConnectorError(
                f"网络请求失败 {safe_url} -> {redact_text(exc)}"
            ) from exc
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError) as exc:
            raise ConnectorError(
                f"响应不是合法 JSON {safe_url} -> {redact_text(exc)}"
            ) from exc
    # 理论上循环至少执行一次；max_retries 合法时不会走到这里。
    raise ConnectorError(f"网络请求失败 {safe_url}")  # pragma: no cover


def paginate(
    fetch_page: Callable[[Any], Any],
    max_pages: int = 50,
    on_truncate: Optional[Callable[..., Any]] = None,
) -> List[Any]:
    """通用翻页器。

    ``fetch_page(cursor)`` 首次以 ``None`` 调用，返回 ``(items, next_cursor)``；
    ``next_cursor`` 为假值时结束。达到 ``max_pages`` 且仍有 ``next_cursor`` 时
    强制调用 ``on_truncate(next_cursor)``（无参回调也能工作），用于写 warning。
    返回累计的 items 列表。
    """
    items: List[Any] = []
    cursor: Any = None
    pages = 0
    limit = max(0, int(max_pages))
    while pages < limit:
        page = fetch_page(cursor)
        if isinstance(page, tuple) and len(page) == 2:
            page_items, next_cursor = page
        elif isinstance(page, dict) and (
            "items" in page or "data" in page or "next_cursor" in page or "next_page" in page
        ):
            page_items = page.get("items") if "items" in page else page.get("data")
            next_cursor = page.get("next_cursor", page.get("next_page"))
        else:
            page_items, next_cursor = page, None
        if page_items:
            items.extend(page_items)
        pages += 1
        cursor = next_cursor
        if not cursor:
            return items
    if cursor and on_truncate is not None:
        try:
            on_truncate(cursor)
        except TypeError:
            on_truncate()
    return items


__all__ = [
    "DEFAULT_TIMEOUT",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_BACKOFF_BASE",
    "DEFAULT_RETRY_STATUSES",
    "request_json",
    "paginate",
    "split_date_span",
]
