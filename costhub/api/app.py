# -*- coding: utf-8 -*-
"""HTTP API + 看板。

对外接口按四层组织：

    /api/health                健康检查
    /api/meta                  元数据（连接器、账号、业务出口、字典）
    /api/summary               汇总（第三层口径）
    /api/records               明细
    /api/export                导出 CSV / JSONL
    /api/reconcile             对账结果（第三层）
    /api/anomalies             异常检测结果（第三层）
    /api/archives              账单归档清单（第三层）
    POST /api/collect           触发采集（第一层 -> 第三层）
    POST /api/push              推送到业务出口（第四层）

前端（costhub/web/static）以静态文件方式挂载在 /，不依赖任何构建工具。
"""

from __future__ import annotations

import csv
import io
import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..config import Config
from ..core.errors import CostHubError
from ..core.models import (
    CATEGORIES,
    DIMENSIONS,
    FEE_TYPES,
    GRANULARITIES,
    LEDGER_FIELDS,
    VENDORS,
    expense_to_ledger_row,
)
from ..core.redact import redact_text

STATIC_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web", "static"
)


# --------------------------------------------------------------------------- #
# 请求体
# --------------------------------------------------------------------------- #
class CollectRequest(BaseModel):
    """采集请求。

    ``connector_name`` 是第一层的数据源连接器名（如 ``aliyun_bailian``），
    缺省时取 accounts.json 里该账号配置的 ``connector``。
    """

    accounts: Optional[List[str]] = Field(default=None, description="账号名列表，空=全部")
    connector_name: Optional[str] = Field(default=None, description="连接器名")
    start: Optional[str] = None
    end: Optional[str] = None
    granularity: str = "DAY"
    dimensions: Optional[List[str]] = None


class PushRequest(BaseModel):
    """推送到第四层业务出口。"""

    integration: Optional[str] = Field(default=None, description="业务出口名")
    sink: Optional[str] = Field(default=None, description="业务出口名（兼容旧参数名）")
    start: Optional[str] = None
    end: Optional[str] = None
    account: Optional[str] = None
    source: Optional[str] = None
    vendor: Optional[str] = None
    record_type: Optional[str] = Field(
        default="detail",
        description="记录类型：detail / total；显式传空串或 null 表示全部",
    )
    granularity: Optional[str] = Field(
        default=None,
        description="要推送的粒度：DAY / MONTH；留空=两套都推（业务出口要能自己分辨）",
    )
    options: Optional[Dict[str, Any]] = None


# --------------------------------------------------------------------------- #
# 应用
# --------------------------------------------------------------------------- #
def create_app(config: Optional[Config] = None) -> FastAPI:
    cfg = config or Config.load()

    app = FastAPI(
        title="CostHub 费用归集看板",
        version="1.0.0",
        description="多数据源费用归集 / 对账 / 归档 / 业务出口（四层架构）",
    )

    def get_hub():
        from ..hub import ExpenseHub

        return ExpenseHub(db_path=cfg.db_path, config=cfg.data)

    # ------------------------------------------------------------------ #
    # 健康检查
    # ------------------------------------------------------------------ #
    @app.get("/api/health")
    def health():
        from ..hub import last_collect_at

        hub = get_hub()
        try:
            return {
                "status": "ok",
                "records": hub.stats()["expense_rows"],
                "db_path": os.path.abspath(cfg.db_path),
                "base_currency": cfg.normalization.get("base_currency", "CNY"),
                "last_collect_at": last_collect_at(hub.conn),
            }
        finally:
            hub.close()

    # ------------------------------------------------------------------ #
    # 元数据
    # ------------------------------------------------------------------ #
    @app.get("/api/meta")
    def meta():
        from ..connectors import CONNECTORS, list_connectors
        from ..integrations import INTEGRATIONS, list_integrations

        hub = get_hub()
        try:
            sm = hub.summary()
            return {
                "accounts": _describe_accounts(cfg),
                "connectors": [_connector_view(name) for name in list_connectors()],
                "integrations": [_integration_view(name) for name in list_integrations()],
                # 旧字段名，兼容旧看板
                "collectors": list_connectors(),
                "sinks": list_integrations(),
                "sink_types": list_integrations(),
                "vendors": VENDORS,
                "fee_types": FEE_TYPES,
                "categories": CATEGORIES,
                "dimensions": DIMENSIONS,
                "granularities": GRANULARITIES,
                "base_currency": cfg.normalization.get("base_currency", "CNY"),
                "data_start_date": cfg.data_start_date,
                "date_range": {"min": sm.get("period_min"), "max": sm.get("period_max")},
            }
        finally:
            hub.close()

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
        vendor: Optional[str] = Query(None),
        fee_type: Optional[str] = Query(None),
        category: Optional[str] = Query(None),
        record_type: str = Query("detail"),
    ):
        hub = get_hub()
        try:
            data = hub.summary(
                start=start or "",
                end=end or "",
                granularity=granularity,
                source=source or "",
                vendor=vendor or "",
                account=account or "",
                fee_type=fee_type or "",
                category=category or "",
                record_type=record_type or "",
            )
            series = hub.by_period(
                start=start or "",
                end=end or "",
                granularity=granularity,
                record_type=record_type or "",
                source=source or "",
                vendor=vendor or "",
                account=account or "",
                fee_type=fee_type or "",
                category=category or "",
            )
        finally:
            hub.close()

        data["series"] = [
            {"date": s["period"], "amount": s["amount_base"], "count": s["count"]}
            for s in series
        ]
        data["start"] = start or ""
        data["end"] = end or ""
        # 兼容旧看板的字段名
        data["total"] = {
            "amount": data["total_amount_base"],
            "pretax_amount": data.get("total_pretax_base", 0.0),
            "tax_amount": data["total_tax_base"],
        }
        data["currency"] = data["base_currency"]
        data["by_dimension"] = []
        return data

    # ------------------------------------------------------------------ #
    # 明细
    # ------------------------------------------------------------------ #
    @app.get("/api/records")
    def records(
        start: Optional[str] = Query(None),
        end: Optional[str] = Query(None),
        account: Optional[str] = Query(None),
        source: Optional[str] = Query(None),
        vendor: Optional[str] = Query(None),
        fee_type: Optional[str] = Query(None),
        category: Optional[str] = Query(None),
        record_type: str = Query(
            "detail", description="记录类型：detail / total；传空串表示全部"
        ),
        granularity: str = Query(""),
        limit: int = Query(100, ge=1, le=5000),
        offset: int = Query(0, ge=0),
    ):
        hub = get_hub()
        try:
            filters = dict(
                start=start or "",
                end=end or "",
                source=source or "",
                vendor=vendor or "",
                account=account or "",
                fee_type=fee_type or "",
                category=category or "",
                record_type=record_type or "",
                granularity=granularity or "",
            )
            items = hub.records(**filters, limit=limit, offset=offset)
            # total 必须和 items 用同一组过滤条件，不能拿 summary()["count"] 顶替
            # （summary 有自己的口径：默认只算 detail、只算一个粒度）。
            total = hub.count_records(**filters)
        finally:
            hub.close()

        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [_record_view(e) for e in items],
        }

    # ------------------------------------------------------------------ #
    # 导出
    # ------------------------------------------------------------------ #
    @app.get("/api/export")
    def export(
        format: str = Query("csv"),
        start: Optional[str] = Query(None),
        end: Optional[str] = Query(None),
        account: Optional[str] = Query(None),
        source: Optional[str] = Query(None),
        vendor: Optional[str] = Query(None),
        record_type: str = Query(
            "detail", description="记录类型：detail / total；传空串表示全部"
        ),
        granularity: str = Query(""),
    ):
        hub = get_hub()
        try:
            rows = hub.export_rows(
                start=start or "",
                end=end or "",
                source=source or "",
                vendor=vendor or "",
                account=account or "",
                record_type=record_type or "",
                granularity=granularity or "",
            )
        finally:
            hub.close()

        fmt = (format or "csv").lower()
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        if fmt == "jsonl":
            body = "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in rows)
            return PlainTextResponse(
                body + ("\n" if body else ""),
                media_type="application/x-ndjson",
                headers={"Content-Disposition": f'attachment; filename="costhub-{stamp}.jsonl"'},
            )
        if fmt in ("csv", "text/csv"):
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=LEDGER_FIELDS, extrasaction="ignore")
            writer.writeheader()
            for r in rows:
                writer.writerow(r)
            return PlainTextResponse(
                buf.getvalue(),
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="costhub-{stamp}.csv"'},
            )
        raise HTTPException(status_code=400, detail="format 只支持 csv / jsonl")

    # ------------------------------------------------------------------ #
    # 第三层：对账 / 异常 / 归档
    # ------------------------------------------------------------------ #
    @app.get("/api/reconcile")
    def reconcile(limit: int = Query(100, ge=1, le=2000)):
        hub = get_hub()
        try:
            return {"items": hub.reconciliations(limit=limit)}
        finally:
            hub.close()

    @app.get("/api/anomalies")
    def anomalies(limit: int = Query(100, ge=1, le=2000), kind: Optional[str] = Query(None)):
        hub = get_hub()
        try:
            return {"items": hub.anomalies(limit=limit, kind=kind or "")}
        finally:
            hub.close()

    @app.get("/api/archives")
    def archives(limit: int = Query(100, ge=1, le=2000)):
        hub = get_hub()
        try:
            return {"items": hub.archives(limit=limit)}
        finally:
            hub.close()

    # ------------------------------------------------------------------ #
    # 采集
    # ------------------------------------------------------------------ #
    @app.post("/api/collect")
    def collect(req: CollectRequest):
        from .. import accounts as accounts_mod
        from ..hub import ExpenseHub

        data = accounts_mod.load_accounts_file(cfg.accounts_file) or {}
        names = req.accounts or accounts_mod.account_names(data)
        if not names:
            raise HTTPException(status_code=400, detail="账号配置为空")

        results: List[Dict[str, Any]] = []
        total_records = 0
        for name in names:
            results.append(
                _collect_one(cfg, name, req.connector_name, req.start, req.end,
                             req.granularity, req.dimensions)
            )
            total_records += int(results[-1].get("records") or 0)

        return {
            "results": results,
            "records": total_records,
            "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }

    # ------------------------------------------------------------------ #
    # 推送到第四层
    # ------------------------------------------------------------------ #
    @app.post("/api/push")
    def push(req: PushRequest):
        from ..hub import ExpenseHub
        from ..integrations import create_integration

        name = req.integration or req.sink
        if not name:
            raise HTTPException(status_code=400, detail="缺少 integration（业务出口名）")

        spec = dict((cfg.integrations or {}).get(name) or {})
        spec.update(req.options or {})

        hub = ExpenseHub(db_path=cfg.db_path, config=cfg.data)
        try:
            items = hub.records(
                start=req.start or "",
                end=req.end or "",
                source=req.source or "",
                vendor=req.vendor or "",
                account=req.account or "",
                record_type=req.record_type or "",
                granularity=req.granularity or "",
            )
        finally:
            hub.close()

        try:
            integration = create_integration(name, spec)
            result = integration.deliver(
                items,
                context={
                    "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "start": req.start or "",
                    "end": req.end or "",
                    "account": req.account or "",
                    "base_currency": cfg.normalization.get("base_currency", "CNY"),
                },
            )
        except CostHubError as e:
            return JSONResponse(
                status_code=502,
                content={"integration": name, "ok": False, "message": redact_text(str(e))},
            )
        except Exception as e:  # noqa: BLE001
            return JSONResponse(
                status_code=500,
                content={"integration": name, "ok": False, "message": redact_text(str(e))},
            )
        result.setdefault("integration", name)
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
            return PlainTextResponse("看板前端尚未安装到 costhub/web/static/", status_code=404)

    return app


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #
def _connector_view(name: str) -> Dict[str, Any]:
    """连接器元信息（不碰凭证）。"""
    from ..connectors import CONNECTORS

    try:
        cls = CONNECTORS.get(name)
    except KeyError:
        return {"name": name, "label": name, "vendor": "", "supports_dimensions": False}
    if hasattr(cls, "metadata"):
        return cls.metadata()
    return {
        "name": name,
        "label": getattr(cls, "label", name),
        "vendor": getattr(cls, "vendor", ""),
        "supports_dimensions": bool(getattr(cls, "supports_dimensions", False)),
    }


def _integration_view(name: str) -> Dict[str, Any]:
    """业务出口元信息。"""
    from ..integrations import INTEGRATIONS

    try:
        cls = INTEGRATIONS.get(name)
    except KeyError:
        return {"name": name, "label": name, "type": name, "required_options": []}
    return {
        "name": name,
        "label": getattr(cls, "label", name),
        "type": name,
        "required_options": list(getattr(cls, "required_options", []) or []),
    }


def _record_view(expense) -> Dict[str, Any]:
    """明细行视图（给前端用）。"""
    return {
        "date": expense.period,
        "occurred_at": expense.occurred_at,
        "account": expense.account,
        "source": expense.source,
        "vendor": expense.vendor,
        "item": expense.item,
        "fee_type": expense.fee_type,
        "category": expense.category,
        "transaction_id": expense.transaction_id,
        "amount": expense.amount,
        "currency": expense.currency,
        "amount_base": expense.amount_base,
        "base_currency": expense.base_currency,
        "pretax_amount": expense.pretax_amount,
        "tax_amount": expense.tax_amount,
        "quantity": expense.quantity,
        "unit": expense.unit or "",
        "granularity": expense.granularity,
        "record_type": expense.record_type,
        "dimensions": expense.dimensions or {},
    }


def _collect_one(
    cfg: Config,
    account: str,
    connector_name: Optional[str],
    start: Optional[str],
    end: Optional[str],
    granularity: str,
    dimensions: Optional[List[str]],
) -> Dict[str, Any]:
    """采集一个账号。失败不抛异常，返回带 status 的结果。"""
    from .. import accounts as accounts_mod
    from ..hub import ExpenseHub

    try:
        data = accounts_mod.load_accounts_file(cfg.accounts_file) or {}
        spec = accounts_mod.get_account_spec(data, account)
    except Exception as e:  # noqa: BLE001
        return {
            "account": account,
            "connector": connector_name or "",
            "records": 0,
            "status": "failed",
            "message": redact_text(str(e)),
        }

    connector = connector_name or spec.get("connector")
    if not connector:
        return {
            "account": account,
            "connector": "",
            "records": 0,
            "status": "failed",
            "message": "账号没有配置 connector",
        }

    try:
        options = accounts_mod.connector_options(spec, account, config=cfg.data)
    except Exception as e:  # noqa: BLE001
        return {
            "account": account,
            "connector": connector,
            "records": 0,
            "status": "failed",
            "message": f"凭证解析失败: {redact_text(str(e))}",
        }

    if dimensions:
        options["dimensions"] = list(dimensions)

    hub = ExpenseHub(db_path=cfg.db_path, config=cfg.data)
    try:
        result = hub.collect(
            connector=connector,
            account=account,
            start=start or "",
            end=end or "",
            granularity=(granularity or "DAY").upper(),
            dimensions=list(dimensions) if dimensions else None,
            connector_options=options,
            archive=bool(cfg.hub.get("archive", True)),
        )
    except Exception as e:  # noqa: BLE001
        return {
            "account": account,
            "connector": connector,
            "records": 0,
            "status": "failed",
            "message": redact_text(str(e)),
        }
    finally:
        hub.close()

    d = result.to_dict()
    return {
        "account": account,
        "connector": connector,
        "records": d["expense_count"],
        "inserted": d["inserted"],
        "updated": d["updated"],
        "duplicates": d["duplicates"],
        "amount_base": d["amount_base"],
        "base_currency": d["base_currency"],
        "anomalies": d["anomalies"],
        "reconcile_mismatch": d["reconcile_mismatch"],
        "warnings": list(d.get("warnings") or []),
        "status": "ok",
        "message": f"新增 {d['inserted']} / 更新 {d['updated']}",
    }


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
                    "connector": spec.get("connector", ""),
                    "region": spec.get("region") or "",
                    "default": data.get("default") == name,
                }
            )
    return out


# 便于 `uvicorn costhub.api.app:app`
app = create_app()
