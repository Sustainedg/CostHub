# -*- coding: utf-8 -*-
"""日志 / 异常 / 接口返回里的敏感信息脱敏工具。

规范要求：日志、异常、归档、测试夹具和 ``/api/meta`` 不得包含凭证、
授权头或带密钥的 URL。网络层在拼错误消息时会带上目标 URL 和响应片段，
这里统一提供脱敏函数，避免各个模块各写一套。

只依赖标准库，属于 ``core`` 层，可被所有层复用。
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

#: 匹配文本里出现的 URL（到空白 / 中文标点 / 引号为止）
_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>，。；）)\]]+")

#: 匹配响应体里常见的「键=值 / 键: 值」形式的凭据字段
_SECRET_PAIR_RE = re.compile(
    r"(?i)([\"']?(?:authorization|api[_-]?key|access[_-]?key(?:[_-]?id)?|"
    r"secret(?:[_-]?key)?|token|password|credential)[\"']?\s*[:=]\s*[\"']?)"
    r"([^\"'\s,;}]+)"
)

#: 匹配常见的裸 token 形态（如 sk-xxx、Bearer xxx）
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
_TOKEN_PREFIX_RE = re.compile(r"\b(?:sk|ak|pk|ghp|gho|xox[baprs])-[A-Za-z0-9._-]{6,}")


def redact_url(url: Any) -> str:
    """去掉 URL 中的用户信息、查询串与片段，只保留 scheme/host/port/path。

    ``https://user:pass@api.example.com/v1/cost?api_key=secret#frag``
    会变成 ``https://api.example.com/v1/cost``。
    无法解析的输入退化为去掉 ``?`` / ``#`` 之后的部分。
    """
    text = str(url or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return text.split("?", 1)[0].split("#", 1)[0]
    if not parts.scheme:
        return text.split("?", 1)[0].split("#", 1)[0]
    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    try:
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except ValueError:
        return f"{parts.scheme}://{netloc}{parts.path}"


def redact_text(text: Any) -> str:
    """对自由文本做脱敏：URL 去查询串 / 用户信息，凭据字段打码。"""
    value = str(text or "")
    if not value:
        return ""
    value = _URL_RE.sub(lambda m: redact_url(m.group(0)), value)
    value = _SECRET_PAIR_RE.sub(lambda m: f"{m.group(1)}***", value)
    value = _BEARER_RE.sub(lambda m: f"{m.group(1)} ***", value)
    value = _TOKEN_PREFIX_RE.sub("***", value)
    return value


__all__ = ["redact_url", "redact_text"]
