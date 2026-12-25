# -*- coding: utf-8 -*-
"""HTTP API + 看板。

对外接口按四层组织：

    /api/health                健康检查
    /api/auth/*                管理员初始化 / 登录 / 登出 / 修改密码
    /api/meta                  元数据（连接器、账号、业务出口、字典）
    /api/settings*             可视化系统设置（账号 / 配置 / 业务出口）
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
import logging
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

try:  # fastapi 在仅跑 CLI / 单元测试的环境里可以是可选依赖
    from fastapi import (
        FastAPI,
        File,
        HTTPException,
        Query,
        Request,
        Response,
        UploadFile,
    )
    from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
    from fastapi.staticfiles import StaticFiles
    from pydantic import BaseModel, ConfigDict, Field

    FASTAPI_AVAILABLE = True
except ImportError:  # pragma: no cover - 无 fastapi 时仍允许导入 _collect_one 等纯逻辑
    FASTAPI_AVAILABLE = False

    class BaseModel:  # type: ignore[no-redef]
        def __init__(self, **kwargs: Any) -> None:
            for key, value in kwargs.items():
                setattr(self, key, value)

    class ConfigDict(dict):  # type: ignore[no-redef]
        pass

    def Field(default: Any = None, *args: Any, **kwargs: Any) -> Any:  # type: ignore[no-redef]
        return default

    FastAPI = HTTPException = Query = Request = Response = None  # type: ignore[assignment]
    File = UploadFile = None  # type: ignore[assignment]
    FileResponse = JSONResponse = PlainTextResponse = StaticFiles = None  # type: ignore[assignment]

from ..config import Config
from ..core.errors import CostHubError
from ..core.models import (
    BUSINESS_LEDGER_FIELDS,
    CATEGORIES,
    DIMENSIONS,
    FEE_TYPES,
    GRANULARITIES,
    VENDORS,
    expense_business_fields,
    expense_to_ledger_row,
    ledger_rows,
)
from ..core.redact import redact_text

STATIC_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web", "static"
)

# 无需登录即可访问的 API（登录 / 初始化 / 健康检查 / 登出）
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
    stale = [
        k
        for k, ts in _LOGIN_FAILS.items()
        if not ts or now - ts[-1] >= LOGIN_WINDOW_SECONDS
    ]
    for key in stale:
        _LOGIN_FAILS.pop(key, None)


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


def _set_session_cookie(
    response: Response, token: str, request: Optional[Request] = None
) -> None:
    """下发会话 Cookie；``secure`` 按请求协议自适应（HTTPS 才加）。"""
    from ..hub import auth as auth_mod

    is_https = bool(request and request.url.scheme == "https")
    response.set_cookie(
        key=auth_mod.SESSION_COOKIE,
        value=token,
        max_age=auth_mod.SESSION_TTL_HOURS * 3600,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
    )


def _clear_session_cookie(response: Response) -> None:
    from ..hub import auth as auth_mod

    response.delete_cookie(key=auth_mod.SESSION_COOKIE, path="/")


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
    """新增 / 更新账号（字段可选，具体校验与中文报错交给 settings_service）。"""

    model_config = ConfigDict(extra="allow")

    name: Optional[str] = None
    connector: Optional[str] = None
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
    api_key: Optional[str] = None
    api_key_env: Optional[str] = None
    token: Optional[str] = None
    access_key_id_env: Optional[str] = None
    access_key_secret_env: Optional[str] = None
    session_token_env: Optional[str] = None
    options: Optional[Dict[str, Any]] = None


class IntegrationUpsertRequest(BaseModel):
    """新增 / 更新业务出口配置（不同插件用到的字段不同，缺省即不设置）。"""

    model_config = ConfigDict(extra="allow")

    name: Optional[str] = None
    enabled: Optional[bool] = None
    path: Optional[str] = None
    markdown_path: Optional[str] = None
    sheet: Optional[str] = None
    url: Optional[str] = None
    headers: Optional[Dict[str, str]] = None
    timeout: Optional[int] = None
    batch_size: Optional[int] = None
    token: Optional[str] = None
    token_env: Optional[str] = None
    api_key: Optional[str] = None
    api_key_env: Optional[str] = None
    cost_center: Optional[str] = None


class DefaultAccountRequest(BaseModel):
    name: Optional[str] = None


class CollectRequest(BaseModel):
    """采集请求。

    ``connector_name`` 是第一层的数据源连接器名（如 ``aliyun_bailian``），
    缺省时取 accounts.json 里该账号配置的 ``connector``。
    """

    accounts: Optional[List[str]] = Field(default=None, description="账号名列表，空=全部")
    connector_name: Optional[str] = Field(default=None, description="连接器名")
    start: Optional[str] = None
    end: Optional[str] = None
    granularity: Optional[str] = Field(
        default=None, description="DAY | MONTH；空=使用配置里的默认采集粒度"
    )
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


class TargetUpsertRequest(BaseModel):
    """新增 / 更新下游财务目标（字段不同出口各异，交给 targets.normalize_target）。"""

    model_config = ConfigDict(extra="allow")

    name: Optional[str] = None
    integration: Optional[str] = None
    enabled: Optional[bool] = None
    scope: Optional[Dict[str, Any]] = None
    options: Optional[Dict[str, Any]] = None


class TargetPushRequest(BaseModel):
    """触发某个财务目标的投递。"""

    start: Optional[str] = None
    end: Optional[str] = None
    dry_run: bool = False
    force: bool = False


class PluginInstallRequest(BaseModel):
    """从社区插件市场安装 / 升级指定插件。"""

    plugin_id: str


# --------------------------------------------------------------------------- #
# 应用
# --------------------------------------------------------------------------- #
def create_app(config: Optional[Config] = None) -> FastAPI:
    if not FASTAPI_AVAILABLE:
        raise RuntimeError(
            "需要安装 fastapi 才能启动 HTTP 服务：pip install fastapi"
        )
    cfg = config or Config.load()

    # 启动时幂等加载社区插件
    # （单个插件故障已在管理器内部隔离，不影响主进程）
    try:
        from ..plugins import load_plugins

        load_plugins(cfg)
    except Exception as exc:  # noqa: BLE001 - 插件加载失败不得阻断看板启动
        logging.getLogger(__name__).warning(
            "[plugins] 加载失败（已忽略，不影响主流程）: %s",
            redact_text(str(exc)),
        )

    app = FastAPI(
        title="CostHub 费用归集看板",
        version="1.0.0",
        description="多数据源费用归集 / 对账 / 归档 / 业务出口（四层架构）",
    )

    def get_hub():
        from ..hub import ExpenseHub

        return ExpenseHub(db_path=cfg.db_path, config=cfg.data)

    def list_target_views() -> List[Dict[str, Any]]:
        """读取 targets.json 并返回脱敏后的目标列表（供 API 复用）。"""
        from .. import targets as targets_mod

        loaded = (
            targets_mod.load_targets_file(cfg.targets_file)
            or targets_mod.targets_template()
        )
        items: List[Dict[str, Any]] = []
        for target_id, spec in (loaded.get("targets") or {}).items():
            if not isinstance(spec, dict):
                continue
            masked = targets_mod.mask_target(spec)
            view = {"id": str(target_id), "target_id": str(target_id)}
            view.update(masked)
            view["enabled"] = bool(spec.get("enabled", True))
            scope = spec.get("scope") if isinstance(spec.get("scope"), dict) else {}
            view["scope"] = {
                "accounts": list(scope.get("accounts") or []),
                "vendors": list(scope.get("vendors") or []),
                "categories": list(scope.get("categories") or []),
                "granularity": str(scope.get("granularity") or ""),
                "record_type": (
                    "detail"
                    if scope.get("record_type") is None
                    else str(scope.get("record_type")).strip().lower()
                ),
            }
            items.append(view)
        return items

    def targets_response(extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        from .. import targets as targets_mod
        from ..integrations import list_integrations

        items = list_target_views()
        body: Dict[str, Any] = {
            "targets": items,
            "targets_by_id": {item["id"]: item for item in items},
            "meta": {
                "targets_file": os.path.abspath(cfg.targets_file),
                "integrations": [
                    _integration_view(name) for name in list_integrations()
                ],
            },
        }
        if extra:
            body.update(extra)
        return body

    # ------------------------------------------------------------------ #
    # 登录态校验（除白名单外的 /api/* 都需要已登录）
    # ------------------------------------------------------------------ #
    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        from ..hub import auth as auth_mod

        path = request.url.path
        if not path.startswith("/api/") or path in OPEN_API_PATHS or request.method == "OPTIONS":
            return await call_next(request)
        token = request.cookies.get(auth_mod.SESSION_COOKIE)
        user = None
        if token:
            hub = get_hub()
            try:
                user = auth_mod.get_session_user(hub.conn, token)
            finally:
                hub.close()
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
        from ..hub import auth as auth_mod

        hub = get_hub()
        try:
            setup_required = auth_mod.count_users(hub.conn) == 0
            user = None
            if not setup_required:
                user = auth_mod.get_session_user(
                    hub.conn, request.cookies.get(auth_mod.SESSION_COOKIE)
                )
            return {
                "setup_required": setup_required,
                "authenticated": bool(user),
                "user": auth_mod.public_user(user),
            }
        finally:
            hub.close()

    @app.post("/api/auth/setup")
    def auth_setup(req: SetupRequest, request: Request, response: Response):
        from ..hub import auth as auth_mod

        if req.password_confirm is not None and req.password != req.password_confirm:
            raise HTTPException(status_code=400, detail="两次输入的密码不一致")
        hub = get_hub()
        try:
            if auth_mod.count_users(hub.conn) > 0:
                raise HTTPException(status_code=403, detail="系统已完成初始化，请直接登录")
            try:
                user = auth_mod.create_user(
                    hub.conn, req.username, req.password, role="admin"
                )
            except auth_mod.AuthError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
            token, _ = auth_mod.create_session(
                hub.conn, user["id"], request.headers.get("user-agent", "")
            )
            _set_session_cookie(response, token, request)
            user = auth_mod.get_user_by_id(hub.conn, user["id"])
            return {"ok": True, "user": auth_mod.public_user(user)}
        finally:
            hub.close()

    @app.post("/api/auth/login")
    def auth_login(req: LoginRequest, request: Request, response: Response):
        from ..hub import auth as auth_mod

        hub = get_hub()
        try:
            if auth_mod.count_users(hub.conn) == 0:
                raise HTTPException(status_code=409, detail="系统尚未初始化，请先创建管理员账户")
            auth_mod.purge_expired_sessions(hub.conn)
            username = (req.username or "").strip()
            key = f"{_client_ip(request)}|{username.lower()}"
            _check_login_allowed(key)
            row = auth_mod.get_user_by_username(hub.conn, username)
            ok = bool(row) and auth_mod.verify_password(
                req.password, row["password_salt"], row["password_hash"]
            )
            if not ok:
                _record_login_fail(key)
                raise HTTPException(status_code=401, detail="用户名或密码错误")
            _clear_login_fails(key)
            token, _ = auth_mod.create_session(
                hub.conn, row["id"], request.headers.get("user-agent", "")
            )
            _set_session_cookie(response, token, request)
            row = auth_mod.get_user_by_id(hub.conn, row["id"])
            return {"ok": True, "user": auth_mod.public_user(row)}
        finally:
            hub.close()

    @app.post("/api/auth/logout")
    def auth_logout(request: Request, response: Response):
        from ..hub import auth as auth_mod

        token = request.cookies.get(auth_mod.SESSION_COOKIE)
        if token:
            hub = get_hub()
            try:
                auth_mod.delete_session(hub.conn, token)
            finally:
                hub.close()
        _clear_session_cookie(response)
        return {"ok": True}

    @app.get("/api/auth/me")
    def auth_me(request: Request):
        from ..hub import auth as auth_mod

        return {"user": auth_mod.public_user(getattr(request.state, "user", None))}

    @app.post("/api/auth/password")
    def auth_change_password(req: PasswordChangeRequest, request: Request):
        from ..hub import auth as auth_mod

        user = getattr(request.state, "user", None)
        if not user:
            raise HTTPException(status_code=401, detail="未登录")
        if (
            req.new_password_confirm is not None
            and req.new_password != req.new_password_confirm
        ):
            raise HTTPException(status_code=400, detail="两次输入的新密码不一致")
        hub = get_hub()
        try:
            row = auth_mod.get_user_by_id(hub.conn, user["id"])
            if not row or not auth_mod.verify_password(
                req.old_password, row["password_salt"], row["password_hash"]
            ):
                raise HTTPException(status_code=400, detail="原密码不正确")
            try:
                auth_mod.change_password(
                    hub.conn, user["id"], req.new_password
                )
            except auth_mod.AuthError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
            auth_mod.delete_user_sessions(
                hub.conn,
                user["id"],
                keep_token=request.cookies.get(auth_mod.SESSION_COOKIE),
            )
            return {"ok": True, "message": "密码已更新，其他设备需要重新登录"}
        finally:
            hub.close()

    # ------------------------------------------------------------------ #
    # 可视化系统设置
    # ------------------------------------------------------------------ #
    @app.get("/api/settings")
    def settings_get():
        from . import settings_service

        try:
            return settings_service.get_settings(cfg)
        except settings_service.SettingsError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.put("/api/settings")
    def settings_update(req: SettingsUpdateRequest):
        from . import settings_service

        try:
            if req.config is not None:
                return settings_service.update_config(cfg, req.config)
            return settings_service.get_settings(cfg)
        except settings_service.SettingsError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/settings/accounts")
    def settings_upsert_account(req: AccountUpsertRequest):
        from . import settings_service

        try:
            payload = req.model_dump()
            settings_service.upsert_account(cfg, payload.pop("name"), payload)
            return settings_service.get_settings(cfg)
        except settings_service.SettingsError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.delete("/api/settings/accounts/{name}")
    def settings_delete_account(name: str):
        from . import settings_service

        try:
            settings_service.delete_account(cfg, name)
            return settings_service.get_settings(cfg)
        except settings_service.SettingsError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/settings/accounts/default")
    def settings_default_account(req: DefaultAccountRequest):
        from . import settings_service

        try:
            settings_service.set_default_account(cfg, str(req.name or ""))
            return settings_service.get_settings(cfg)
        except settings_service.SettingsError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.get("/api/settings/accounts/check")
    def settings_check_accounts():
        from .. import accounts as accounts_mod

        try:
            data = accounts_mod.load_accounts_file(cfg.accounts_file)
            return {"items": accounts_mod.check_credentials(data) if data else []}
        except accounts_mod.AccountError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.post("/api/settings/integrations")
    def settings_upsert_integration(req: IntegrationUpsertRequest):
        from . import settings_service

        try:
            payload = req.model_dump(exclude_unset=True)
            return settings_service.upsert_integration(
                cfg, payload.pop("name"), payload
            )
        except settings_service.SettingsError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.delete("/api/settings/integrations/{name}")
    def settings_delete_integration(name: str):
        from . import settings_service

        try:
            return settings_service.delete_integration(cfg, name)
        except settings_service.SettingsError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    # ------------------------------------------------------------------ #
    # 下游多实例财务目标与投递记录（Phase 4）
    # ------------------------------------------------------------------ #
    @app.get("/api/targets")
    def targets_list():
        from .. import targets as targets_mod

        try:
            return targets_response()
        except targets_mod.TargetError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.put("/api/targets/{target_id}")
    def targets_upsert(target_id: str, req: TargetUpsertRequest):
        from .. import targets as targets_mod
        from . import settings_service

        payload = req.model_dump()
        if isinstance(payload.get("target"), dict):
            payload = payload["target"]
        try:
            loaded = (
                targets_mod.load_targets_file(cfg.targets_file)
                or targets_mod.targets_template()
            )
            existing = (
                loaded.get("targets", {}).get(target_id)
                if isinstance(loaded.get("targets"), dict)
                else None
            )
            spec = targets_mod.normalize_target(
                target_id, payload, existing if isinstance(existing, dict) else None
            )
            targets = loaded.setdefault("targets", {})
            if not isinstance(targets, dict):
                targets = {}
                loaded["targets"] = targets
            targets[target_id] = spec
            targets_mod.save_targets_file(cfg.targets_file, loaded)
        except (targets_mod.TargetError, settings_service.SettingsError) as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        body = targets_response({"ok": True})
        masked = targets_mod.mask_target(spec)
        view = {"id": target_id, "target_id": target_id}
        view.update(masked)
        view["enabled"] = bool(spec.get("enabled", True))
        view["scope"] = dict(spec.get("scope") or {})
        body.update(view)
        body["target"] = view
        return body

    @app.delete("/api/targets/{target_id}")
    def targets_delete(target_id: str):
        from .. import targets as targets_mod

        try:
            loaded = (
                targets_mod.load_targets_file(cfg.targets_file)
                or targets_mod.targets_template()
            )
            targets = loaded.get("targets")
            if not isinstance(targets, dict):
                targets = {}
            if target_id not in targets:
                raise HTTPException(status_code=404, detail=f"财务目标不存在：{target_id}")
            targets.pop(target_id)
            loaded["targets"] = targets
            targets_mod.save_targets_file(cfg.targets_file, loaded)
        except targets_mod.TargetError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return targets_response({"ok": True, "deleted": target_id})

    @app.post("/api/targets/{target_id}/push")
    def targets_push(target_id: str, req: TargetPushRequest):
        from .. import jobs

        try:
            result = jobs.run_push_target(
                cfg,
                target_id,
                start=req.start or "",
                end=req.end or "",
                dry_run=bool(req.dry_run),
                force=bool(req.force),
            )
        except CostHubError as e:
            raise HTTPException(
                status_code=400, detail=redact_text(str(e))
            ) from e
        if not result.get("ok", True) and not req.dry_run:
            return JSONResponse(status_code=502, content=result)
        return result

    @app.get("/api/deliveries")
    def deliveries(
        target_id: Optional[str] = Query(None),
        status: Optional[str] = Query(None),
        limit: int = Query(100, ge=1, le=5000),
    ):
        hub = get_hub()
        try:
            items = hub.list_deliveries(
                target_id=target_id or None,
                status=status or None,
                limit=limit,
            )
        finally:
            hub.close()
        return {"items": items}

    # ---------------------------------------------------------------------------- #
    # 插件市场（Phase 5，全部需要登录）
    # ---------------------------------------------------------------------------- #
    @app.get("/api/plugins")
    def plugins_list():
        from ..plugins import load_plugins, plugin_references

        try:
            manager = load_plugins(cfg)
            items = manager.list_plugins()
            for item in items:
                names = [
                    str(name) for name in (item.get("registered") or []) if name
                ]
                if not names and not item.get("builtin"):
                    names = [str(item.get("id") or "")]
                refs = plugin_references(
                    cfg,
                    str(item.get("id") or ""),
                    names=names or None,
                    manager=manager,
                )
                item["references"] = refs
                item["used_by"] = len(refs)
                item["used_by_count"] = len(refs)
        except Exception as exc:  # noqa: BLE001 - 统一返回脱敏后的 400
            raise HTTPException(
                status_code=400, detail=redact_text(str(exc))
            ) from exc
        return {"plugins": items, "items": items, "total": len(items)}

    @app.get("/api/plugins/marketplace")
    def plugins_marketplace(
        kind: Optional[str] = Query(None),
        q: Optional[str] = Query(None),
        refresh: bool = Query(False),
    ):
        from ..plugins import fetch_marketplace_index, load_plugins

        try:
            index = fetch_marketplace_index(cfg, force_refresh=bool(refresh))
            manager = load_plugins(cfg)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=400, detail=redact_text(str(exc))
            ) from exc

        installed: Dict[str, Dict[str, Any]] = {}
        for item in manager.list_plugins():
            plugin_id = str(item.get("id") or "")
            if not plugin_id:
                continue
            installed[plugin_id] = {
                "version": str(item.get("version") or ""),
                "builtin": bool(item.get("builtin")),
                "enabled": bool(item.get("enabled", True)),
            }

        kind_filter = str(kind or "").strip().lower()
        query = str(q or "").strip().lower()
        filtered: List[Dict[str, Any]] = []
        for entry in index.get("plugins") or []:
            if not isinstance(entry, dict):
                continue
            entry_kind = str(entry.get("kind") or "").strip().lower()
            if kind_filter and entry_kind != kind_filter:
                continue
            if query:
                haystack = " ".join(
                    [
                        str(entry.get("id") or ""),
                        str(entry.get("name") or ""),
                        str(entry.get("description") or ""),
                        str(entry.get("author") or ""),
                        " ".join(str(t) for t in (entry.get("tags") or [])),
                    ]
                ).lower()
                if query not in haystack:
                    continue
            item = dict(entry)
            plugin_id = str(item.get("id") or "")
            info = installed.get(plugin_id)
            item["installed"] = bool(info)
            item["installed_version"] = str((info or {}).get("version") or "")
            item["builtin"] = bool((info or {}).get("builtin", False))
            item["enabled"] = (
                bool((info or {}).get("enabled", False)) if info else False
            )
            item["update_available"] = bool(
                info
                and not item["builtin"]
                and _version_is_newer(
                    item.get("version"), item["installed_version"]
                )
            )
            filtered.append(item)
        return {
            "schema_version": index.get("schema_version", 1),
            "updated_at": index.get("updated_at", ""),
            "plugins": filtered,
            "items": filtered,
            "errors": index.get("errors") or [],
            "sources": index.get("sources") or [],
            "cached": bool(index.get("cached", False)),
            "fetched_at": index.get("fetched_at", ""),
        }

    @app.post("/api/plugins/install")
    def plugins_install(req: PluginInstallRequest):
        from ..plugins import install_from_marketplace

        try:
            record = install_from_marketplace(cfg, req.plugin_id)
        except Exception as exc:  # noqa: BLE001 - 安装失败返回 400（已脱敏）
            raise HTTPException(
                status_code=400, detail=redact_text(str(exc))
            ) from exc
        return {
            "ok": True,
            "plugin_id": record.plugin_id,
            "status": record.status,
            "plugin": record.to_dict(),
        }

    @app.post("/api/plugins/upload")
    async def plugins_upload(file: UploadFile = File(...)):
        from ..plugins import MAX_PLUGIN_ZIP_BYTES, install_from_zip

        plugins_cfg = cfg.section("plugins")
        if not bool(plugins_cfg.get("allow_unverified_zip", True)):
            raise HTTPException(
                status_code=403,
                detail=(
                    "已关闭私有 ZIP 插件上传"
                    "（config.plugins.allow_unverified_zip=false）"
                ),
            )
        filename = str(getattr(file, "filename", "") or "")
        if filename and not filename.lower().endswith(".zip"):
            raise HTTPException(status_code=400, detail="只支持上传 .zip 插件包")
        try:
            content = await file.read(MAX_PLUGIN_ZIP_BYTES + 1)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=400, detail=redact_text(str(exc))
            ) from exc
        finally:
            try:
                await file.close()
            except Exception:  # noqa: BLE001
                pass
        if not content:
            raise HTTPException(status_code=400, detail="上传的插件 ZIP 为空")
        if len(content) > MAX_PLUGIN_ZIP_BYTES:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"插件 ZIP 超过大小上限（{len(content)} > "
                    f"{MAX_PLUGIN_ZIP_BYTES} 字节）"
                ),
            )
        fd, tmp_path = tempfile.mkstemp(prefix="costhub-upload-", suffix=".zip")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
            record = install_from_zip(
                cfg, tmp_path, trust_level="local", source="upload"
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=400, detail=redact_text(str(exc))
            ) from exc
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return {
            "ok": True,
            "plugin_id": record.plugin_id,
            "status": record.status,
            "plugin": record.to_dict(),
        }

    @app.post("/api/plugins/{plugin_id}/enable")
    def plugins_enable(plugin_id: str):
        from ..plugins import load_plugins

        try:
            manager = load_plugins(cfg)
            result = manager.enable(plugin_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=redact_text(str(exc))
            ) from exc
        result.setdefault("plugin_id", plugin_id)
        return result

    @app.post("/api/plugins/{plugin_id}/disable")
    def plugins_disable(plugin_id: str):
        from ..plugins import load_plugins

        try:
            manager = load_plugins(cfg)
            result = manager.disable(plugin_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=redact_text(str(exc))
            ) from exc
        result.setdefault("plugin_id", plugin_id)
        return result

    @app.post("/api/plugins/{plugin_id}/check")
    def plugins_check(plugin_id: str):
        from ..plugins import load_plugins

        try:
            manager = load_plugins(cfg)
            return manager.check_plugin(plugin_id)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=400, detail=redact_text(str(exc))
            ) from exc

    @app.delete("/api/plugins/{plugin_id}")
    def plugins_uninstall(plugin_id: str, force: bool = Query(False)):
        from ..plugins import uninstall_plugin

        try:
            result = uninstall_plugin(cfg, plugin_id, force=bool(force))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=redact_text(str(exc))
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=400, detail=redact_text(str(exc))
            ) from exc
        if not result.get("ok"):
            return JSONResponse(status_code=409, content=result)
        return result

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
                "default_granularity": (cfg.get("granularity") or "DAY").upper(),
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
        exclude_zero: bool = Query(True, description="隐藏金额为 0 的记录（默认）"),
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
                exclude_zero=exclude_zero,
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
            items = hub.records(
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
            body = "\n".join(
                json.dumps(
                    expense_to_ledger_row(expense),
                    ensure_ascii=False,
                    default=str,
                )
                for expense in items
            )
            return PlainTextResponse(
                body + ("\n" if body else ""),
                media_type="application/x-ndjson",
                headers={"Content-Disposition": f'attachment; filename="costhub-{stamp}.jsonl"'},
            )
        if fmt in ("csv", "text/csv"):
            buf = io.StringIO()
            writer = csv.DictWriter(
                buf, fieldnames=BUSINESS_LEDGER_FIELDS, extrasaction="ignore"
            )
            writer.writeheader()
            for row in ledger_rows(items):
                writer.writerow(row)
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
        from .. import jobs

        requested_gran = (req.granularity or "").strip().upper()
        granularity = requested_gran or (cfg.get("granularity") or "DAY").upper()
        if granularity not in GRANULARITIES:
            raise HTTPException(
                status_code=400,
                detail=f"granularity 只能是 {' / '.join(GRANULARITIES)}",
            )
        data = accounts_mod.load_accounts_file(cfg.accounts_file) or {}
        names = req.accounts or accounts_mod.account_names(data)
        if not names:
            raise HTTPException(
                status_code=400,
                detail="尚未配置账号，请先在「系统设置」中添加或编辑 accounts.json",
            )

        build_errors: List[Dict[str, Any]] = []
        targets = jobs.build_collect_targets(
            cfg,
            accounts=req.accounts or None,
            connector_override=req.connector_name,
            start=req.start or "",
            end=req.end or "",
            granularity=requested_gran or None,
            dimensions=req.dimensions,
            strict=False,
            errors=build_errors,
        )
        results = build_errors + jobs.run_collect_targets(
            cfg,
            targets,
            archive=bool(cfg.hub.get("archive", True)),
        )
        total_records = sum(int(r.get("records") or 0) for r in results)
        return {
            "results": results,
            "records": total_records,
            "granularity": granularity,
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
def _version_key(value: Any) -> Tuple[int, ...]:
    """把 ``1.2.10`` 之类的版本号提取成整数元组（失败返回空元组）。"""
    return tuple(int(part) for part in re.findall(r"\d+", str(value or "")))


def _version_is_newer(candidate: Any, installed: Any) -> bool:
    """判断市场版本号是否高于已安装版本（按数字段比较）。"""
    cand = _version_key(candidate)
    inst = _version_key(installed)
    if not cand:
        return False
    if not inst:
        return True
    size = max(len(cand), len(inst))
    return cand + (0,) * (size - len(cand)) > inst + (0,) * (size - len(inst))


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
    if hasattr(cls, "metadata"):
        return cls.metadata()
    return {
        "name": name,
        "label": getattr(cls, "label", name),
        "type": name,
        "required_options": list(getattr(cls, "required_options", []) or []),
    }


def _record_view(expense) -> Dict[str, Any]:
    """明细行视图（给前端用）。"""
    view = {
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
    view.update(expense_business_fields(expense))
    return view


def _collect_one(
    cfg: Config,
    account: str,
    connector_name: Optional[str],
    start: Optional[str],
    end: Optional[str],
    granularity: str,
    dimensions: Optional[List[str]],
) -> Dict[str, Any]:
    """采集一个账号（委托给入口层 jobs）。失败不抛异常，返回失败结果字典。"""
    from .. import jobs

    build_errors: List[Dict[str, Any]] = []
    targets = jobs.build_collect_targets(
        cfg,
        accounts=[account],
        connector_override=connector_name,
        start=start or "",
        end=end or "",
        granularity=(granularity or "DAY").upper(),
        dimensions=dimensions,
        strict=False,
        errors=build_errors,
    )
    if build_errors:
        return build_errors[0]
    results = jobs.run_collect_targets(
        cfg,
        targets,
        archive=bool(cfg.hub.get("archive", True)),
    )
    if not results:
        return {
            "account": account,
            "connector": connector_name or "",
            "records": 0,
            "status": "failed",
            "message": "没有可采集的目标",
        }
    return results[0]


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
app = create_app() if FASTAPI_AVAILABLE else None
