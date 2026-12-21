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
import sys
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import auth
from .. import settings_service
from ..accounting import SinkError, create_sink, list_sink_types
from ..collectors import list_collectors
from ..config import Config
from ..db import connect, count_records, last_collect_at
from ..models import (
    DIMENSION_NAMES,
    DIMENSIONS,
    GRANULARITIES,
    LEDGER_FIELDS,
    ledger_rows,
    record_to_ledger_row,
)
from ..services import collect as collect_service
from ..services import query as query_service

# 账号模块放在仓库根目录，这里做一次柔性导入（与 services/collect.py 同一套做法）
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
try:
    import bailian_accounts as accounts_mod
except ImportError:  # pragma: no cover
    accounts_mod = None

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web", "static")

# 无需登录即可访问的 API（登录 / 初始化 / 健康检查）
OPEN_API_PATHS = {
    "/api/health",
    "/api/auth/status",
    "/api/auth/setup",
    "/api/auth/login",
    "/api/auth/logout",
}

# 登录失败限流：同一 IP+用户名 5 分钟内失败 5 次则暂时锁定
LOGIN_WINDOW_SECONDS = 300
LOGIN_MAX_FAILS = 5
_LOGIN_FAILS: Dict[str, List[float]] = {}
_LOGIN_LOCK = threading.Lock()


def _prune_login_fails(now: float) -> None:
    """清理已过窗口的失败记录，避免不同 IP/用户名把字典撑爆。"""
    stale = [k for k, ts in _LOGIN_FAILS.items() if not ts or now - ts[-1] >= LOGIN_WINDOW_SECONDS]
    for k in stale:
        _LOGIN_FAILS.pop(k, None)


def _check_login_allowed(key: str) -> None:
    now = time.time()
    with _LOGIN_LOCK:
        _prune_login_fails(now)
        fails = [t for t in _LOGIN_FAILS.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
        _LOGIN_FAILS[key] = fails
        if len(fails) >= LOGIN_MAX_FAILS:
            wait = int(LOGIN_WINDOW_SECONDS - (now - fails[-1])) + 1
            raise HTTPException(
                status_code=429,
                detail=f"登录失败次数过多，请 {wait} 秒后再试",
            )


def _record_login_fail(key: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILS.setdefault(key, []).append(time.time())


def _clear_login_fails(key: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILS.pop(key, None)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "-"


def _set_session_cookie(response: Response, token: str, request: Optional[Request] = None) -> None:
    """下发会话 Cookie。

    ``secure`` 按请求协议自适应：走 HTTPS 才加，避免内网 HTTP 部署时浏览器拒收。
    """
    is_https = bool(request and request.url.scheme == "https")
    response.set_cookie(
        key=auth.SESSION_COOKIE,
        value=token,
        max_age=auth.SESSION_TTL_HOURS * 3600,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=auth.SESSION_COOKIE, path="/")


# --------------------------------------------------------------------------- #
# 请求体
# --------------------------------------------------------------------------- #
class SetupRequest(BaseModel):
    username: str
    password: str
    password_confirm: Optional[str] = None


class LoginRequest(BaseModel):
    username: str
    password: str


class PasswordChangeRequest(BaseModel):
    old_password: str
    new_password: str
    new_password_confirm: Optional[str] = None


class SettingsUpdateRequest(BaseModel):
    config: Optional[Dict[str, Any]] = None


class AccountUpsertRequest(BaseModel):
    """新增 / 更新阿里云账号（字段与 accounts.json 里的账号 spec 对应）。

    字段一律可选：具体校验与中文报错统一交给 settings_service，
    免得 pydantic 的 422 把用户看不懂的校验信息直接甩到看板上。
    """

    name: Optional[str] = None
    description: Optional[str] = None
    region: Optional[str] = None
    endpoint: Optional[str] = None
    credential_mode: Optional[str] = None
    ak_env: Optional[str] = None
    sk_env: Optional[str] = None
    token_env: Optional[str] = None
    access_key_id: Optional[str] = None
    access_key_secret: Optional[str] = None
    security_token: Optional[str] = None
    profile: Optional[str] = None
    aliyun_config_file: Optional[str] = None
    credentials_file: Optional[str] = None
    profile_name: Optional[str] = None


class SinkUpsertRequest(BaseModel):
    """新增 / 更新记账输出端（不同 type 用到的字段不同，缺省即不设置）。"""

    name: Optional[str] = None
    type: Optional[str] = None
    path: Optional[str] = None
    url: Optional[str] = None
    headers: Optional[Dict[str, str]] = None
    timeout: Optional[int] = None


class DefaultAccountRequest(BaseModel):
    """把某个账号设为默认账号。"""

    name: Optional[str] = None


class CollectRequest(BaseModel):
    accounts: Optional[List[str]] = Field(default=None, description="账号名列表，空=全部")
    start: Optional[str] = None
    end: Optional[str] = None
    # 不传则用 config.json 的 granularity（「默认采集粒度」设置）；
    # 这里不能写死 "DAY"，否则设置里的默认粒度永远不生效。
    granularity: Optional[str] = Field(
        default=None, description="DAY | MONTH，空=使用配置里的默认采集粒度"
    )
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
    # 登录态校验（除白名单外的 /api/* 都需要已登录）
    # ------------------------------------------------------------------ #
    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        path = request.url.path
        if not path.startswith("/api/") or path in OPEN_API_PATHS or request.method == "OPTIONS":
            return await call_next(request)

        token = request.cookies.get(auth.SESSION_COOKIE)
        user = None
        if token:
            conn = connect(cfg.db_path)
            try:
                user = auth.get_session_user(conn, token)
            finally:
                conn.close()
        if not user:
            return JSONResponse(
                status_code=401,
                content={"detail": "未登录或登录已过期，请重新登录"},
            )
        request.state.user = user
        return await call_next(request)

    # ------------------------------------------------------------------ #
    # 首次初始化 / 登录 / 登出 / 修改口令
    # ------------------------------------------------------------------ #
    @app.get("/api/auth/status")
    def auth_status(request: Request):
        conn = get_conn()
        try:
            setup_required = auth.count_users(conn) == 0
            user = None
            if not setup_required:
                user = auth.get_session_user(conn, request.cookies.get(auth.SESSION_COOKIE))
            return {
                "setup_required": setup_required,
                "authenticated": bool(user),
                "user": auth.public_user(user),
            }
        finally:
            conn.close()

    @app.post("/api/auth/setup")
    def auth_setup(req: SetupRequest, request: Request, response: Response):
        if req.password_confirm is not None and req.password != req.password_confirm:
            raise HTTPException(status_code=400, detail="两次输入的密码不一致")
        conn = get_conn()
        try:
            if auth.count_users(conn) > 0:
                raise HTTPException(status_code=403, detail="系统已完成初始化，请直接登录")
            try:
                user = auth.create_user(conn, req.username, req.password, role="admin")
            except auth.AuthError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
            token, _ = auth.create_session(conn, user["id"], request.headers.get("user-agent", ""))
            _set_session_cookie(response, token, request)
            user = auth.get_user_by_id(conn, user["id"])
            return {"ok": True, "user": auth.public_user(user)}
        finally:
            conn.close()

    @app.post("/api/auth/login")
    def auth_login(req: LoginRequest, request: Request, response: Response):
        conn = get_conn()
        try:
            if auth.count_users(conn) == 0:
                raise HTTPException(status_code=409, detail="系统尚未初始化，请先创建管理员账户")
            # 顺手清掉过期会话，避免 auth_sessions 表无限增长
            auth.purge_expired_sessions(conn)
            username = (req.username or "").strip()
            key = f"{_client_ip(request)}|{username.lower()}"
            _check_login_allowed(key)
            row = auth.get_user_by_username(conn, username)
            ok = bool(row) and auth.verify_password(
                req.password, row["password_salt"], row["password_hash"]
            )
            if not ok:
                _record_login_fail(key)
                raise HTTPException(status_code=401, detail="用户名或密码错误")
            _clear_login_fails(key)
            token, _ = auth.create_session(conn, row["id"], request.headers.get("user-agent", ""))
            _set_session_cookie(response, token, request)
            row = auth.get_user_by_id(conn, row["id"])
            return {"ok": True, "user": auth.public_user(row)}
        finally:
            conn.close()

    @app.post("/api/auth/logout")
    def auth_logout(request: Request, response: Response):
        token = request.cookies.get(auth.SESSION_COOKIE)
        if token:
            conn = get_conn()
            try:
                auth.delete_session(conn, token)
            finally:
                conn.close()
        _clear_session_cookie(response)
        return {"ok": True}

    @app.get("/api/auth/me")
    def auth_me(request: Request):
        return {"user": auth.public_user(getattr(request.state, "user", None))}

    @app.post("/api/auth/password")
    def auth_change_password(req: PasswordChangeRequest, request: Request):
        user = getattr(request.state, "user", None)
        if not user:
            raise HTTPException(status_code=401, detail="未登录")
        if req.new_password_confirm is not None and req.new_password != req.new_password_confirm:
            raise HTTPException(status_code=400, detail="两次输入的新密码不一致")
        conn = get_conn()
        try:
            row = auth.get_user_by_id(conn, user["id"])
            if not row or not auth.verify_password(
                req.old_password, row["password_salt"], row["password_hash"]
            ):
                raise HTTPException(status_code=400, detail="原密码不正确")
            try:
                auth.change_password(conn, user["id"], req.new_password)
            except auth.AuthError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
            auth.delete_user_sessions(
                conn, user["id"], keep_token=request.cookies.get(auth.SESSION_COOKIE)
            )
            return {"ok": True, "message": "密码已更新，其他设备需要重新登录"}
        finally:
            conn.close()

    # ------------------------------------------------------------------ #
    # 可视化系统设置
    # ------------------------------------------------------------------ #
    @app.get("/api/settings")
    def settings_get():
        try:
            return settings_service.get_settings(cfg)
        except settings_service.SettingsError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.put("/api/settings")
    def settings_update(req: SettingsUpdateRequest):
        try:
            if req.config is not None:
                return settings_service.update_config(cfg, req.config)
            return settings_service.get_settings(cfg)
        except settings_service.SettingsError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/settings/accounts")
    def settings_upsert_account(req: AccountUpsertRequest):
        try:
            payload = req.model_dump()
            settings_service.upsert_account(cfg, payload.pop("name"), payload)
            return settings_service.get_settings(cfg)
        except settings_service.SettingsError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.delete("/api/settings/accounts/{name}")
    def settings_delete_account(name: str):
        try:
            settings_service.delete_account(cfg, name)
            return settings_service.get_settings(cfg)
        except settings_service.SettingsError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/settings/accounts/default")
    def settings_default_account(req: DefaultAccountRequest):
        try:
            settings_service.set_default_account(cfg, req.name)
            return settings_service.get_settings(cfg)
        except settings_service.SettingsError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.get("/api/settings/accounts/check")
    def settings_check_accounts():
        if accounts_mod is None:  # pragma: no cover
            raise HTTPException(status_code=500, detail="缺少 bailian_accounts.py，无法检查凭证")
        try:
            data = accounts_mod.load_accounts_file(cfg.accounts_file)
            return {"items": accounts_mod.check_credentials(data) if data else []}
        except accounts_mod.AccountError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/settings/sinks")
    def settings_upsert_sink(req: SinkUpsertRequest):
        try:
            payload = req.model_dump()
            return settings_service.upsert_sink(cfg, payload.pop("name"), payload)
        except settings_service.SettingsError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.delete("/api/settings/sinks/{name}")
    def settings_delete_sink(name: str):
        try:
            return settings_service.delete_sink(cfg, name)
        except settings_service.SettingsError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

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
                # 前端筛选区的默认粒度：采集不传 granularity 时用的就是它
                "default_granularity": (
                    cfg.get("granularity") or "DAY"
                ).upper(),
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
        exclude_total: bool = Query(True, description="隐藏 TOTAL 合计行（默认）"),
        exclude_zero: bool = Query(True, description="隐藏金额为 0 的记录（默认）"),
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
                exclude_total=exclude_total,
                exclude_zero=exclude_zero,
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
            # JSONL 是机器格式：保留完整记录，并附带账本业务字段（channel/api_key/...）
            body = "\n".join(
                json.dumps(
                    {
                        **r.to_dict(),
                        **record_to_ledger_row(r),
                        "dimension_name": DIMENSION_NAMES.get(
                            r.dimension, r.dimension
                        ),
                    },
                    ensure_ascii=False,
                )
                for r in recs
            )
            return PlainTextResponse(
                body + ("\n" if body else ""),
                media_type="application/x-ndjson",
                headers={"Content-Disposition": f'attachment; filename="cost-{stamp}.jsonl"'},
            )
        if fmt in ("csv", "text/csv"):
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=LEDGER_FIELDS)
            w.writeheader()
            for row in ledger_rows(recs):
                w.writerow(row)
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
            # 粒度未指定时用「系统设置 → 默认采集粒度」，不再写死 DAY/MONTH
            granularity = (req.granularity or cfg.get("granularity") or "DAY").upper()
            if granularity not in GRANULARITIES:
                raise HTTPException(
                    status_code=400,
                    detail=f"granularity 只能是 {' / '.join(GRANULARITIES)}",
                )
            accounts = req.accounts or []
            results: List[Dict[str, Any]] = []
            if accounts:
                for name in accounts:
                    results.append(
                        _collect_one(conn, cfg, name, req.start, req.end,
                                     granularity, req.dimensions)
                    )
            else:
                # 未配置任何账号时给出明确提示，而不是抛 500
                if not _describe_accounts(cfg):
                    raise HTTPException(
                        status_code=400,
                        detail="尚未配置阿里云账号，请先在「系统设置 → 阿里云账号」中添加",
                    )
                results = collect_service.collect(
                    conn,
                    accounts_file=cfg.accounts_file,
                    account=None,
                    all_accounts=True,
                    start=req.start,
                    end=req.end,
                    granularity=granularity,
                    dimensions=req.dimensions,
                    config=cfg,
                )
            total = sum(r.get("records", 0) for r in results)
            return {
                "results": results,
                "records": total,
                "granularity": granularity,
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
    """列出配置里的账号（不含任何密钥）。

    未配置任何账号时返回空列表，不再虚构一个 "default" 账号；
    账号请通过「系统设置 → 阿里云账号」或 accounts.json 添加。
    """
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
    return out


# 便于 `uvicorn bailian_cost.api.app:app`
app = create_app()
