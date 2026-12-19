# -*- coding: utf-8 -*-
"""内置记账输出端。

  csv     —— 落成 CSV 账本（人看 / 财务工具直接吃）
  jsonl   —— 落成 JSON Lines（机器读 / 导入数仓）
  stdout  —— 打到标准输出（调试 / 管道接下一个程序）
  webhook —— POST 到外部系统（真正的「记账系统对接」）

新增一个记账系统示例：

    class MyErpSink(BaseSink):
        type = "erp"
        def push(self, records, context=None):
            ...调用你们内部接口...

    register("erp", MyErpSink)
"""

from __future__ import annotations

import csv
import json
import os
import sys
from typing import Any, Dict, Iterable, List, Optional

from ..models import LEDGER_FIELDS, CostRecord, record_to_ledger_row
from .base import BaseSink, SinkError, register


def _ensure_parent(path: str) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)


class CsvSink(BaseSink):
    """CSV 账本。列与老脚本 bailian_billing.py --ledger 完全一致。"""

    type = "csv"

    def push(
        self,
        records: Iterable[CostRecord],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        path = self.options.get("path") or "out/cost.csv"
        _ensure_parent(path)
        exists = os.path.exists(path)
        with open(path, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=LEDGER_FIELDS)
            if not exists:
                w.writeheader()
            count = 0
            for r in records:
                w.writerow(record_to_ledger_row(r))
                count += 1
        return {
            "sink": self.name or "csv",
            "pushed": count,
            "ok": True,
            "message": f"已写入 {path}",
            "path": path,
        }


class JsonlSink(BaseSink):
    """JSON Lines 输出，一行一条记录。"""

    type = "jsonl"

    def push(
        self,
        records: Iterable[CostRecord],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        path = self.options.get("path") or "out/cost.jsonl"
        _ensure_parent(path)
        count = 0
        with open(path, "a", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r.to_dict(), ensure_ascii=False) + "\n")
                count += 1
        return {
            "sink": self.name or "jsonl",
            "pushed": count,
            "ok": True,
            "message": f"已写入 {path}",
            "path": path,
        }


class StdoutSink(BaseSink):
    """打印到标准输出（给管道用）。"""

    type = "stdout"

    def push(
        self,
        records: Iterable[CostRecord],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        count = 0
        for r in records:
            sys.stdout.write(json.dumps(r.to_dict(), ensure_ascii=False) + "\n")
            count += 1
        sys.stdout.flush()
        return {
            "sink": self.name or "stdout",
            "pushed": count,
            "ok": True,
            "message": f"已输出 {count} 条",
        }


class WebhookSink(BaseSink):
    """把记录 POST 给外部记账系统。

    报文:
        {"generated_at": "...", "count": N, "idempotency_key": "...",
         "context": {...}, "records": [...]}

    请求头带 Idempotency-Key，接收方据此去重。
    """

    type = "webhook"

    def push(
        self,
        records: Iterable[CostRecord],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        url = self.options.get("url")
        if not url:
            raise SinkError("webhook sink 需要配置 url")
        recs: List[CostRecord] = list(records)
        headers = {
            "Content-Type": "application/json",
            "Idempotency-Key": self.idempotency_key(recs, context),
        }
        for k, v in (self.options.get("headers") or {}).items():
            headers[k] = v
        body = self.payload(recs, context)

        try:
            import httpx
        except ImportError:  # pragma: no cover
            raise SinkError("webhook sink 需要 httpx，请执行 pip install httpx")

        timeout = float(self.options.get("timeout") or 30.0)
        verify = bool(self.options.get("verify", True))
        try:
            resp = httpx.post(url, json=body, headers=headers, timeout=timeout, verify=verify)
        except Exception as e:  # noqa: BLE001
            raise SinkError(f"webhook 推送失败: {e}") from e
        ok = 200 <= resp.status_code < 300
        return {
            "sink": self.name or "webhook",
            "pushed": len(recs),
            "ok": ok,
            "message": f"HTTP {resp.status_code}",
            "status_code": resp.status_code,
            "idempotency_key": headers["Idempotency-Key"],
        }


register("csv", CsvSink)
register("jsonl", JsonlSink)
register("stdout", StdoutSink)
register("webhook", WebhookSink)
