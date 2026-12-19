# -*- coding: utf-8 -*-
"""HTTP API + 看板。

对外只暴露两类接口：
  1. 看板用的查询接口（/api/summary、/api/records、/api/export）
  2. 记账系统对接用的写接口（/api/push）+ 采集接口（/api/collect）

前端（bailian_cost/web/static）以静态文件方式挂载在 /，不依赖任何构建工具。
"""

from __future__ import annotations

import csv
import io
import json
import os
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..accounting import SinkError, create_sink, list_sink_types
from ..collectors import list_collectors
from ..config import Config
from ..db import connect, count_records, last_collect_at
from ..models import DIMENSIONS, GRANULARITIES, LEDGER_FIELDS, record_to_ledger_row
from ..services import collect as collect_service
from ..services import query as query_service

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web", "static")


# --------------------------------------------------------------------------- #
# 请求体
# --------------------------------------------------------------------------- #
class CollectRequest(BaseModel):
    accounts: Optional[List[str]] = Field(default=None, description="账号名列表，空=全部")
    start: Optional[str] = None
    end: Optional[str] = None
    granularity: str = "DAY"
    dimensions: Optional[List[str]] = None


class PushRequest(BaseModel):
    sink: str
    start: Optional[str] = None
    end: Optional[str] = None
    account: Optional[str] = None
    dimension: Optional[str] = None
    source: Optional[str] = None
    granularity: Optional[str] = None


# --------------------------------------------------------------------------- #
# 应用
# --------------------------------------------------------------------------- #
def create_app(config: Optional[Config] = None) -> FastAPI:
    cfg = config or Config.load()

    app = FastAPI(
        title="百炼成本归集看板",
        version="0.2.0",
        description="多账号百炼成本集中收集 / 展示 / 对接记账系统",
    )

    def get_conn():
        return connect(cfg.db_path)

    # ------------------------------------------------------------------ #
    # 健康检查
    # ------------------------------------------------------------------ #
    @app.get("/api/health")
    def health():
        conn = get_conn()
        try:
            return {
                "status": "ok",
                "records": count_records(conn),
                "db_path": os.path.abspath(cfg.db_path),
                "last_collect_at": last_collect_at(conn),
            }
        finally:
            conn.close()

    # ------------------------------------------------------------------ #
    # 元数据：账号、维度、粒度、输出端
    # ------------------------------------------------------------------ #
    @app.get("/api/meta")
    def meta():
        conn = get_conn()
        try:
            accounts = _describe_accounts(cfg)
            used = query_service.accounts_used(conn)
            for a in accounts:
                a["used"] = a["name"] in used
            return {
                "accounts": accounts,
                "dimensions": DIMENSIONS,
                "granularities": GRANULARITIES,
                "sinks": [
                    {"name": name, "type": spec.get("type", name)}
                    for name, spec in cfg.sinks.items()
                ],
                "sink_types": list_sink_types(),
                "collectors": list_collectors(),
                "date_range": {
                    "min": query_service.date_range(conn)[0],
                    "max": query_service.date_range(conn)[1],
                },
                "data_start_date": cfg.data_start_date,
            }
        finally:
            conn.close()

    # ------------------------------------------------------------------ #
    # 汇总
    # ------------------------------------------------------------------ #
    @app.get("/api/summary")
    def summary(
        granularity: str = Query("DAY"),
        start: Optional[str] = Query(None),
        end: Optional[str] = Query(None),
        account: Optional[str] = Query(None),
        source: Optional[str] = Query(None),
        dimension: Optional[str] = Query(None),
    ):
        conn = get_conn()
        try:
            return query_service.summary(
                conn,
                granularity=granularity,
                start=start,
                end=end,
                account=account,
                source=source,
                dimension=dimension,
            )
        finally:
            conn.close()

    # ------------------------------------------------------------------ #
    # 明细
    # ------------------------------------------------------------------ #
    @app.get("/api/records")
    def records(
        start: Optional[str] = Query(None),
        end: Optional[str] = Query(None),
        account: Optional[str] = Query(None),
        dimension: Optional[str] = Query(None),
        group_key: Optional[str] = Query(None),
        source: Optional[str] = Query(None),
        granularity: Optional[str] = Query(None),
        limit: int = Query(100, ge=1, le=5000),
        offset: int = Query(0, ge=0),
        sort: str = Query("date"),
    ):
        conn = get_conn()
        try:
            return query_service.records(
                conn,
                start=start,
                end=end,
                account=account,
                dimension=dimension,
                group_key=group_key,
                source=source,
                granularity=granularity,
                limit=limit,
                offset=offset,
                sort=sort,
            )
        finally:
            conn.close()

    # ------------------------------------------------------------------ #
    # 导出
    # ------------------------------------------------------------------ #
    @app.get("/api/export")
    def export(
        format: str = Query("csv"),
        start: Optional[str] = Query(None),
        end: Optional[str] = Query(None),
        account: Optional[str] = Query(None),
        dimension: Optional[str] = Query(None),
        source: Optional[str] = Query(None),
        granularity: Optional[str] = Query(None),
    ):
        conn = get_conn()
        try:
            recs = query_service.export_records(
                conn,
                start=start,
                end=end,
                account=account,
                dimension=dimension,
                source=source,
                granularity=granularity,
            )
        finally:
            conn.close()

        fmt = (format or "csv").lower()
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        if fmt == "jsonl":
            body = "\n".join(json.dumps(r.to_dict(), ensure_ascii=False) for r in recs)
            return PlainTextResponse(
                body + ("\n" if body else ""),
                media_type="application/x-ndjson",
                headers={"Content-Disposition": f'attachment; filename="cost-{stamp}.jsonl"'},
            )
        if fmt in ("csv", "text/csv"):
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=LEDGER_FIELDS)
            w.writeheader()
            for r in recs:
                w.writerow(record_to_ledger_row(r))
            return PlainTextResponse(
                buf.getvalue(),
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="cost-{stamp}.csv"'},
            )
        raise HTTPException(status_code=400, detail="format 只支持 csv / jsonl")

    # ------------------------------------------------------------------ #
    # 采集
    # ------------------------------------------------------------------ #
    @app.post("/api/collect")
    def collect(req: CollectRequest):
        conn = get_conn()
        try:
            accounts = req.accounts or []
            all_accounts = not accounts
            results: List[Dict[str, Any]] = []
            if accounts:
                for name in accounts:
                    results.append(
                        _collect_one(conn, cfg, name, req.start, req.end,
                                     req.granularity, req.dimensions)
                    )
            else:
                results = collect_service.collect(
                    conn,
                    accounts_file=cfg.accounts_file,
                    account=None,
                    all_accounts=True,
                    start=req.start,
                    end=req.end,
                    granularity=req.granularity,
                    dimensions=req.dimensions,
                    config=cfg,
                )
            total = sum(r.get("records", 0) for r in results)
            return {
                "results": results,
                "records": total,
                "collected_at": datetime.now().isoformat(timespec="seconds"),
            }
        finally:
            conn.close()

    # ------------------------------------------------------------------ #
    # 推送到记账系统
    # ------------------------------------------------------------------ #
    @app.post("/api/push")
    def push(req: PushRequest):
        sinks = cfg.sinks
        if req.sink not in sinks:
            raise HTTPException(
                status_code=400,
                detail=f"未配置的输出端: {req.sink}，可用: {', '.join(sinks) or '(空)'}",
            )
        conn = get_conn()
        try:
            recs, basis = query_service.push_records(
                conn,
                start=req.start,
                end=req.end,
                account=req.account,
                dimension=req.dimension,
                source=req.source,
                granularity=req.granularity,
            )
        finally:
            conn.close()

        try:
            sink = create_sink(req.sink, sinks[req.sink])
            result = sink.push(
                recs,
                context={
                    "generated_at": datetime.now().isoformat(timespec="seconds"),
                    "start": req.start,
                    "end": req.end,
                    "account": req.account,
                    "dimension": basis["dimension"],
                    "granularity": basis["granularity"],
                },
            )
        except SinkError as e:
            return JSONResponse(status_code=502, content={"sink": req.sink, "ok": False, "message": str(e)})
        except Exception as e:  # noqa: BLE001
            return JSONResponse(status_code=500, content={"sink": req.sink, "ok": False, "message": str(e)})
        result.setdefault("basis", basis)
        return result

    # ------------------------------------------------------------------ #
    # 静态看板
    # ------------------------------------------------------------------ #
    if os.path.isdir(STATIC_DIR):
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

        @app.get("/", include_in_schema=False)
        def index():
            path = os.path.join(STATIC_DIR, "index.html")
            if os.path.exists(path):
                return FileResponse(path)
            return PlainTextResponse("看板前端尚未安装到 bailian_cost/web/static/", status_code=404)

    return app


def _collect_one(conn, cfg: Config, account: str, start, end, granularity, dimensions):
    try:
        targets = collect_service.resolve_targets(cfg.accounts_file, account=account)
        if not targets:
            return {"account": account, "records": 0, "status": "failed", "message": "账号不存在"}
        t = targets[0]
        return collect_service.collect_for_account(
            t["name"], t["spec"], conn, start, end, granularity, dimensions, cfg
        )
    except Exception as e:  # noqa: BLE001
        return {"account": account, "records": 0, "status": "failed", "message": str(e)}


def _describe_accounts(cfg: Config) -> List[Dict[str, Any]]:
    """列出配置里的账号（不含任何密钥）。"""
    out: List[Dict[str, Any]] = []
    path = cfg.accounts_file
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            data = {}
        accounts = data.get("accounts") or {}
        for name, spec in accounts.items():
            out.append(
                {
                    "name": name,
                    "description": spec.get("description", ""),
                    "region": spec.get("region") or cfg.region,
                    "default": data.get("default") == name,
                }
            )
    if not out:
        out.append(
            {
                "name": "default",
                "description": "官方默认凭证链（环境变量 / CLI profile / ECS RAM Role）",
                "region": cfg.region,
                "default": True,
            }
        )
    return out


# 便于 `uvicorn bailian_cost.api.app:app`
app = create_app()
