# -*- coding: utf-8 -*-
"""插件管理器：发现、静态审计、加载、启停、自检与市场基础能力。

设计目标（对应任务计划 Phase 3）：

* **双通道发现**：``<plugins_dir>/<plugin_id>/plugin.json``（Obsidian 风格目录）
  与已安装 Python 包的 ``importlib.metadata.entry_points``（``costhub.connectors`` /
  ``costhub.integrations``）两条通道并行；
* **稳定契约**：所有插件都遵循 ``core.plugins.PluginManifest`` + ``config_schema``；
* **安全**：加载前做 AST 导入边界扫描
  （禁止访问 ``sqlite3`` / ``hub`` / ``api`` 等），并 SHA256 记录来源；
  第三方插件不得覆盖内置插件；
* **故障隔离**：单个插件语法错、缺依赖、版本不兼容、重名冲突或越权
  导入，都只把该插件记为 ``status="error"``，绝不拖垮主进程。

架构边界：只允许导入 ``core`` / ``config`` / ``connectors`` / ``integrations``；
本模块**不**访问 ``hub`` 与 ``sqlite3``（投递幂等账本归 Phase 4 的 Hub 负责）。
"""

from __future__ import annotations

import ast
import functools
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from .config import Config
from .connectors.base import BaseConnector, register_connector
from .core.plugins import (
    DEFAULT_MASK,
    PLUGIN_API_VERSION,
    PLUGIN_KIND_CONNECTOR,
    PLUGIN_KIND_INTEGRATION,
    TRUST_LEVELS,
    PluginManifest,
)
from .core.redact import redact_text, redact_url
from .integrations.base import BaseIntegration, register_integration

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #
MANIFEST_FILE = "plugin.json"
INSTALLED_STATE_FILE = "installed.json"
ENTRY_POINT_GROUPS = {
    "costhub.connectors": PLUGIN_KIND_CONNECTOR,
    "costhub.integrations": PLUGIN_KIND_INTEGRATION,
}

#: 第三方插件禁止导入的模块（前缀匹配，含子模块）。
FORBIDDEN_IMPORTS = frozenset(
    {
        "sqlite3",
        "_sqlite3",
        "costhub.hub",
        "costhub.api",
        "costhub.normalization",
        "costhub.accounts",
        "costhub.targets",
        "costhub.plugins",
    }
)

STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_DISABLED = "disabled"

SOURCE_BUILTIN = "builtin"
SOURCE_LOCAL = "local"
SOURCE_ENTRY_POINT = "entry_points"
SOURCE_ZIP = "zip"
SOURCE_UPLOAD = "upload"
SOURCE_MARKETPLACE = "marketplace"

#: 生成合法 plugin id 时的最大长度（与 ``core.plugins`` 的 id 正则对齐）。
PLUGIN_ID_MAX_LENGTH = 49
#: 模块唯一名里拼入的文件路径摘要前缀长度。
MODULE_HASH_PREFIX_LEN = 10
#: 上传 / 下载的插件 ZIP 体积上限（10MB）。
MAX_PLUGIN_ZIP_BYTES = 10 * 1024 * 1024
#: 解压后总大小上限（防 ZIP 炸弹）。
MAX_PLUGIN_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
#: 市场索引文件缓存与 TTL。
MARKETPLACE_CACHE_FILE = "marketplace_cache.json"
MARKETPLACE_CACHE_TTL_SECONDS = 300
MARKETPLACE_HTTP_TIMEOUT = 15.0
MAX_MARKETPLACE_INDEX_BYTES = 5 * 1024 * 1024
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

#: 进程级可重入锁：串行化插件加载 / 重载 / 安装 / 卸载与市场缓存写入。
_PLUGIN_LOCK = threading.RLock()


def _with_plugin_lock(func):
    """给插件写操作加模块级可重入锁，避免并发 reload 踩踏全局注册表。"""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with _PLUGIN_LOCK:
            return func(*args, **kwargs)

    return wrapper


def _is_http_url(url: Any) -> bool:
    """仅允许 http / https 且带主机名的 URL（阻断 file:// / ftp:// 等）。"""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)


def _require_http_url(url: Any) -> str:
    text = str(url or "").strip()
    if not _is_http_url(text):
        raise ValueError(f"只支持 http/https URL，拒绝: {redact_url(text)}")
    return text


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """重定向目标同样只允许 http/https，防止跳转到 file:// 等协议。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _require_http_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_http_url(request: urllib.request.Request, timeout: float):
    """只用 HTTP/HTTPS Handler 发起请求，不挂载 FileHandler / FTPHandler。"""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        _SafeRedirectHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener.open(request, timeout=timeout)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _forbidden_hit(module: str) -> Optional[str]:
    """判断某导入模块是否命中禁用清单，返回命中的禁用项。"""
    module = str(module or "")
    for bad in FORBIDDEN_IMPORTS:
        if module == bad or module.startswith(bad + "."):
            return bad
    return None


# --------------------------------------------------------------------------- #
# 静态安全审计
# --------------------------------------------------------------------------- #
def audit_plugin_source(plugin_dir: str) -> List[str]:
    """用 ``ast`` 扫描插件目录下所有 ``.py``，返回违规说明列表（空=通过）。

    拦截第三方插件导入 ``sqlite3`` / ``_sqlite3`` / ``costhub.hub`` /
    ``costhub.api`` / ``costhub.normalization`` / ``costhub.accounts`` /
    ``costhub.targets`` / ``costhub.plugins``，避免其绕过四层边界直接读库或
    触碰内部实现。语法错误也会作为一条违规返回（文件级定位）。
    """
    errors: List[str] = []
    root = Path(plugin_dir)
    if not root.exists():
        return [f"插件目录不存在: {plugin_dir}"]
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        try:
            source = path.read_text(encoding="utf-8-sig")
        except OSError as exc:  # pragma: no cover - 读不了就报出来
            errors.append(f"{rel}: 无法读取源码（{exc}）")
            continue
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as exc:
            errors.append(f"{rel}:{exc.lineno} 语法错误: {exc.msg}")
            continue
        for node in ast.walk(tree):
            for module, line in _imported_modules(node):
                bad = _forbidden_hit(module)
                if bad:
                    errors.append(
                        f"{rel}:{line} 禁止导入 {module}（第三方插件不得访问 {bad}）"
                    )
    return errors


def _imported_modules(node: ast.AST) -> List[Tuple[str, int]]:
    """枚举一个 AST 节点里的导入模块全名（含 ``from x import y`` 的 y）。"""
    out: List[Tuple[str, int]] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            out.append((alias.name, node.lineno))
    elif isinstance(node, ast.ImportFrom):
        if node.level:
            # 相对导入只在插件自身包内，视为安全，不做越权判断。
            return out
        module = node.module or ""
        if module:
            out.append((module, node.lineno))
        for alias in node.names:
            full = f"{module}.{alias.name}" if module else alias.name
            out.append((full, node.lineno))
    return out


# --------------------------------------------------------------------------- #
# 插件记录
# --------------------------------------------------------------------------- #
@dataclass
class PluginRecord:
    """一个插件（内置或外部）的运行期状态记录。"""

    plugin_id: str
    name: str = ""
    version: str = ""
    kind: str = ""
    entrypoint: str = ""
    enabled: bool = True
    status: str = STATUS_OK
    error: str = ""
    source: str = SOURCE_LOCAL
    sha256: str = ""
    trust_level: str = "local"
    builtin: bool = False
    path: str = ""
    plugin_api_version: int = PLUGIN_API_VERSION
    description: str = ""
    author: str = ""
    homepage: str = ""
    registered: List[str] = field(default_factory=list)
    installed_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        """序列化为前端 / CLI 展示用的纯字典（不含任何密钥）。"""
        return {
            "id": self.plugin_id,
            "plugin_id": self.plugin_id,
            "name": self.name or self.plugin_id,
            "version": self.version,
            "kind": self.kind,
            "entrypoint": self.entrypoint,
            "enabled": bool(self.enabled),
            "status": self.status,
            "error": self.error,
            "source": self.source,
            "sha256": self.sha256,
            "trust_level": self.trust_level,
            "builtin": bool(self.builtin),
            "path": self.path,
            "plugin_api_version": int(self.plugin_api_version),
            "description": self.description,
            "author": self.author,
            "homepage": self.homepage,
            "registered": list(self.registered),
            "installed_at": self.installed_at,
        }


def _sync_manifest_to_class(manifest: PluginManifest, cls: type) -> None:
    """把清单里声明的 ``config_schema`` / ``description`` 同步到插件类。

    ``plugin.json`` 是社区插件声明配置表单的主要位置，而 ``/api/meta``
    读的是 ``cls.metadata()``；类上没有显式声明（仍为空默认值）时，
    以清单为准补齐，保证装完即可自动生成配置表单。类上已声明的
    以类为准，不做覆盖。
    """
    if manifest.config_schema and not getattr(cls, "config_schema", None):
        cls.config_schema = list(manifest.config_schema)
    if manifest.description and not str(getattr(cls, "description", "") or ""):
        cls.description = manifest.description


# --------------------------------------------------------------------------- #
# 插件管理器
# --------------------------------------------------------------------------- #
class PluginManager:
    """插件发现 / 加载 / 启停 / 自检。"""

    def __init__(
        self,
        config: Optional[Config] = None,
        plugins_dir: Optional[str] = None,
    ):
        self.config = config or Config.load()
        plugins_cfg = self.config.section("plugins")
        self.enabled = bool(plugins_cfg.get("enabled", True))
        self.plugins_dir = str(
            plugins_dir or plugins_cfg.get("dir") or os.path.join("data", "plugins")
        )
        self._records: Dict[str, PluginRecord] = {}
        self._loaded = False
        #: (plugins_dir, enabled) 签名，供 ``load_plugins()`` 判断配置是否变化。
        self._signature: Tuple[str, bool] = (self.plugins_dir, self.enabled)

    # ------------------------------------------------------------------ #
    @property
    def state_path(self) -> str:
        """已安装状态文件路径：``<plugins_dir>/installed.json``。"""
        return os.path.join(self.plugins_dir, INSTALLED_STATE_FILE)

    # ------------------------------------------------------------------ #
    # 状态文件
    # ------------------------------------------------------------------ #
    def _read_state(self) -> Dict[str, Any]:
        path = self.state_path
        if not os.path.exists(path):
            return {"version": 1, "plugins": {}}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return {"version": 1, "plugins": {}}
        if not isinstance(data, dict):
            return {"version": 1, "plugins": {}}
        if not isinstance(data.get("plugins"), dict):
            data["plugins"] = {}
        return data

    def _write_state(self, state: Dict[str, Any]) -> None:
        _ensure_parent(self.state_path)
        payload = {
            "version": 1,
            "plugins": state.get("plugins", {}) or {},
        }
        tmp = f"{self.state_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, self.state_path)

    def _installed_map(self) -> Dict[str, Any]:
        return dict(self._read_state().get("plugins", {}) or {})

    def _set_installed(self, plugin_id: str, **fields: Any) -> None:
        state = self._read_state()
        entry = dict(state["plugins"].get(plugin_id) or {})
        entry.update(fields)
        entry.setdefault("installed_at", _now_iso())
        state["plugins"][plugin_id] = entry
        self._write_state(state)

    # ------------------------------------------------------------------ #
    # 加载主流程
    # ------------------------------------------------------------------ #
    @_with_plugin_lock
    def load_all(self) -> List[Dict[str, Any]]:
        """发现并加载全部插件，返回 ``list_plugins()`` 的结果（幂等）。"""
        if self._loaded:
            return self.list_plugins()
        self._records = {}
        if not self.enabled:
            self._loaded = True
            return self.list_plugins()

        installed = self._installed_map()
        for candidate, plugin_dir in self._discover_dirs():
            self._load_dir_plugin(candidate, plugin_dir, installed)
        for info in self._discover_entry_points():
            self._load_entry_point(info, installed)
        self._loaded = True
        return self.list_plugins()

    @_with_plugin_lock
    def reload(self) -> List[Dict[str, Any]]:
        """重新扫描并加载全部插件（先摘除已注册的外部插件）。"""
        self._unregister_external()
        _purge_plugin_modules()
        self._records = {}
        self._loaded = False
        return self.load_all()

    def _unregister_external(self) -> None:
        from .connectors.base import CONNECTORS
        from .integrations.base import INTEGRATIONS

        for registry in (CONNECTORS, INTEGRATIONS):
            for name in registry.names():
                origin = registry.origin(name)
                if not origin.get("builtin", True):
                    registry.unregister(name)

    # ------------------------------------------------------------------ #
    # 双通道发现
    # ------------------------------------------------------------------ #
    def _discover_dirs(self) -> List[Tuple[str, str]]:
        out: List[Tuple[str, str]] = []
        if not os.path.isdir(self.plugins_dir):
            return out
        for entry in sorted(os.listdir(self.plugins_dir)):
            # 跳过安装过程中的隐藏 staging / backup 目录与点文件。
            if entry.startswith("."):
                continue
            plugin_dir = os.path.join(self.plugins_dir, entry)
            manifest_path = os.path.join(plugin_dir, MANIFEST_FILE)
            if os.path.isdir(plugin_dir) and os.path.isfile(manifest_path):
                out.append((entry, plugin_dir))
        return out

    def _discover_entry_points(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        try:
            entry_points = importlib_metadata.entry_points()
        except Exception:  # noqa: BLE001 - 元数据不可用不应中断主流程
            return out

        for group, kind in ENTRY_POINT_GROUPS.items():
            try:
                if hasattr(entry_points, "select"):
                    selected = list(entry_points.select(group=group))
                else:  # pragma: no cover - 兼容旧 importlib.metadata
                    selected = list(entry_points.get(group, []))
            except Exception:  # noqa: BLE001 - 单组 entry_points 读取失败不影响其它组
                selected = []
            for ep in selected:
                name = getattr(ep, "name", "") or ""
                # 优先读 EntryPoints.value（"module:attr"），3.10 以下没有
                # .module/.attr 属性，只有 value 字符串。
                value = str(getattr(ep, "value", "") or "")
                if not value:
                    module = str(getattr(ep, "module", "") or "")
                    attr = str(getattr(ep, "attr", "") or "")
                    value = f"{module}:{attr}" if module else name
                out.append(
                    {
                        "plugin_id": name,
                        "name": name,
                        "kind": kind,
                        "entrypoint": value,
                        "obj": ep,
                    }
                )
        return out

    # ------------------------------------------------------------------ #
    # 加载目录插件
    # ------------------------------------------------------------------ #
    def _read_manifest(self, plugin_dir: str) -> PluginManifest:
        path = os.path.join(plugin_dir, MANIFEST_FILE)
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return PluginManifest.from_dict(data)

    def _load_dir_plugin(
        self, candidate_id: str, plugin_dir: str, installed_map: Dict[str, Any]
    ) -> None:
        record = PluginRecord(
            plugin_id=str(candidate_id),
            source=SOURCE_LOCAL,
            path=plugin_dir,
            builtin=False,
            trust_level="local",
        )
        try:
            manifest = self._read_manifest(plugin_dir)
            if self._is_builtin(manifest.id):
                raise ValueError(
                    f"插件 id 与内置插件冲突: {manifest.id}"
                    "（外部插件禁止覆盖内置项）"
                )
            if manifest.id in self._records:
                raise ValueError(
                    f"插件 id 重复: {manifest.id}（已在其它来源登记）"
                )
            record.plugin_id = manifest.id
            record.name = manifest.name
            record.version = manifest.version
            record.kind = manifest.kind
            record.entrypoint = manifest.entrypoint
            record.description = manifest.description
            record.author = manifest.author
            record.homepage = manifest.homepage
            entry = installed_map.get(record.plugin_id, {}) or {}
            record.trust_level = str(
                entry.get("trust_level") or manifest.trust_level or "local"
            )
            record.source = str(entry.get("source") or SOURCE_LOCAL)
            record.plugin_api_version = manifest.plugin_api_version
            record.sha256 = _dir_sha256(plugin_dir)
            record.installed_at = str(entry.get("installed_at") or "")
            record.registered = [
                str(name) for name in (entry.get("registered") or []) if str(name)
            ]

            if not entry.get("enabled", True):
                record.enabled = False
                record.status = STATUS_DISABLED
                self._store_record(record)
                return

            self._check_api_version(manifest.plugin_api_version)
            violations = audit_plugin_source(plugin_dir)
            if violations:
                raise ValueError("静态安全审计未通过: " + "；".join(violations))

            cls = _load_entrypoint_class(plugin_dir, manifest.entrypoint, manifest.id)
            _sync_manifest_to_class(manifest, cls)
            record.registered = self._register_class(manifest, cls)
            record.enabled = True
            record.status = STATUS_OK
        except Exception as exc:  # noqa: BLE001 - 单插件故障必须隔离
            record.enabled = False
            record.status = STATUS_ERROR
            record.error = redact_text(str(exc))
        self._store_record(record)

    # ------------------------------------------------------------------ #
    # 加载 entry_points 插件
    # ------------------------------------------------------------------ #
    def _load_entry_point(
        self, info: Dict[str, Any], installed_map: Dict[str, Any]
    ) -> None:
        plugin_id = str(info.get("plugin_id") or "").strip()
        safe_id = _safe_plugin_id(plugin_id) if plugin_id else ""
        record = PluginRecord(
            plugin_id=safe_id or plugin_id,
            name=str(info.get("name") or plugin_id),
            kind=str(info.get("kind") or ""),
            entrypoint=str(info.get("entrypoint") or ""),
            source=SOURCE_ENTRY_POINT,
            builtin=False,
            trust_level="community",
        )
        try:
            if not plugin_id:
                raise ValueError("entry_points 插件缺少 name")
            if self._is_builtin(record.plugin_id):
                raise ValueError(
                    f"插件 id 与内置插件冲突: {record.plugin_id}"
                    "（外部插件禁止覆盖内置项）"
                )
            if record.plugin_id in self._records:
                raise ValueError(
                    f"插件 id 重复: {record.plugin_id}（已在其它来源登记）"
                )
            entry = installed_map.get(record.plugin_id, {}) or {}
            if not entry.get("enabled", True):
                record.enabled = False
                record.status = STATUS_DISABLED
                self._store_record(record)
                return
            obj = info["obj"].load()
            cls = obj
            if not isinstance(cls, type):
                raise ValueError("entry_points 入口必须指向一个插件类")
            manifest = PluginManifest(
                id=record.plugin_id,
                name=str(getattr(cls, "label", "") or plugin_id),
                version=str(getattr(cls, "version", "0.0.0") or "0.0.0"),
                kind=info["kind"],
                entrypoint=str(info.get("entrypoint") or plugin_id),
                plugin_api_version=int(
                    getattr(cls, "plugin_api_version", PLUGIN_API_VERSION)
                    or PLUGIN_API_VERSION
                ),
                description=str(getattr(cls, "description", "") or ""),
                trust_level="community",
            )
            self._check_api_version(manifest.plugin_api_version)
            record.plugin_api_version = manifest.plugin_api_version
            _sync_manifest_to_class(manifest, cls)
            record.registered = self._register_class(manifest, cls)
            record.enabled = True
            record.status = STATUS_OK
        except Exception as exc:  # noqa: BLE001 - 单插件故障必须隔离
            record.enabled = False
            record.status = STATUS_ERROR
            record.error = redact_text(str(exc))
        self._store_record(record)

    def _store_record(self, record: PluginRecord) -> None:
        """写入插件记录；键已被占用时另存为带来源前缀的键，
        绝不覆盖已有记录。"""
        key = record.plugin_id
        if key in self._records:
            key = f"{record.source}:{key}"
            record.plugin_id = key
        self._records[key] = record

    # ------------------------------------------------------------------ #
    # 注册与版本校验
    # ------------------------------------------------------------------ #
    def _check_api_version(self, version: Any) -> None:
        try:
            value = int(version)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"plugin_api_version 非整数: {version!r}") from exc
        if value <= 0 or value > PLUGIN_API_VERSION:
            raise ValueError(
                f"插件 API 版本不兼容: {value}（主程序支持 <= {PLUGIN_API_VERSION}）"
            )

    def _register_class(self, manifest: PluginManifest, cls: type) -> List[str]:
        plugin_id = manifest.id
        if manifest.kind == PLUGIN_KIND_CONNECTOR:
            if not issubclass(cls, BaseConnector):
                raise ValueError("connector 插件必须继承 BaseConnector")
            name = str(getattr(cls, "name", "") or plugin_id)
            register_connector(name, cls, builtin=False, plugin_id=plugin_id)
            return [name]
        if manifest.kind == PLUGIN_KIND_INTEGRATION:
            if not issubclass(cls, BaseIntegration):
                raise ValueError("integration 插件必须继承 BaseIntegration")
            name = str(getattr(cls, "name", "") or plugin_id)
            register_integration(name, cls, builtin=False, plugin_id=plugin_id)
            return [name]
        raise ValueError(f"未知插件 kind: {manifest.kind}")

    # ------------------------------------------------------------------ #
    # 查询 / 启停 / 自检
    # ------------------------------------------------------------------ #
    def list_plugins(self) -> List[Dict[str, Any]]:
        """列出内置 + 外部插件（含状态、来源、版本）。"""
        from .connectors.base import CONNECTORS
        from .integrations.base import INTEGRATIONS

        result: List[Dict[str, Any]] = []
        for kind, registry in (
            (PLUGIN_KIND_CONNECTOR, CONNECTORS),
            (PLUGIN_KIND_INTEGRATION, INTEGRATIONS),
        ):
            for name in registry.names():
                origin = registry.origin(name)
                if not origin.get("builtin", True):
                    continue
                try:
                    cls = registry.get(name)
                except KeyError:  # pragma: no cover
                    continue
                result.append(
                    {
                        "id": name,
                        "plugin_id": name,
                        "name": str(getattr(cls, "label", name) or name),
                        "version": "",
                        "kind": kind,
                        "entrypoint": "",
                        "enabled": True,
                        "status": STATUS_OK,
                        "error": "",
                        "source": SOURCE_BUILTIN,
                        "sha256": "",
                        "trust_level": "builtin",
                        "builtin": True,
                        "path": "",
                        "plugin_api_version": int(
                            getattr(cls, "plugin_api_version", PLUGIN_API_VERSION) or 1
                        ),
                        "description": str(getattr(cls, "description", "") or ""),
                        "author": "",
                        "homepage": "",
                        "registered": [name],
                        "installed_at": "",
                    }
                )
        for record in self._records.values():
            result.append(record.to_dict())
        return result

    def get_record(self, plugin_id: str) -> Optional[PluginRecord]:
        """取外部插件记录；内置插件返回 None。"""
        return self._records.get(str(plugin_id))

    @_with_plugin_lock
    def enable(self, plugin_id: str) -> Dict[str, Any]:
        """启用插件（写状态并重新加载）。"""
        plugin_id = str(plugin_id)
        if self._is_builtin(plugin_id):
            return {
                "ok": True,
                "plugin_id": plugin_id,
                "builtin": True,
                "message": "内置插件始终启用",
            }
        record = self._records.get(plugin_id)
        if record is None:
            raise KeyError(f"未知插件: {plugin_id}")
        self._set_installed(
            plugin_id,
            enabled=True,
            source=record.source,
            sha256=record.sha256,
            trust_level=record.trust_level,
        )
        self.reload()
        loaded = self._records.get(plugin_id)
        return {
            "ok": bool(loaded and loaded.status == STATUS_OK),
            "plugin_id": plugin_id,
            "status": loaded.status if loaded else STATUS_ERROR,
            "error": loaded.error if loaded else "",
        }

    @_with_plugin_lock
    def disable(self, plugin_id: str) -> Dict[str, Any]:
        """禁用插件（从注册表摘除并写状态）。"""
        plugin_id = str(plugin_id)
        if self._is_builtin(plugin_id):
            raise ValueError(f"不能禁用内置插件: {plugin_id}")
        record = self._records.get(plugin_id)
        if record is None:
            raise KeyError(f"未知插件: {plugin_id}")
        self._set_installed(
            plugin_id,
            enabled=False,
            source=record.source,
            sha256=record.sha256,
            trust_level=record.trust_level,
            registered=list(record.registered),
        )
        from .connectors.base import CONNECTORS
        from .integrations.base import INTEGRATIONS

        for registry in (CONNECTORS, INTEGRATIONS):
            registry.unregister_by_plugin(plugin_id)
        record.enabled = False
        record.status = STATUS_DISABLED
        record.error = ""
        record.registered = []
        return {"ok": True, "plugin_id": plugin_id, "status": STATUS_DISABLED}

    def check_plugin(self, plugin_id: str) -> Dict[str, Any]:
        """对插件运行静态审计 + 元信息 / 脱敏自检。"""
        plugin_id = str(plugin_id)
        result: Dict[str, Any] = {
            "plugin_id": plugin_id,
            "ok": True,
            "errors": [],
            "warnings": [],
        }
        if self._is_builtin(plugin_id):
            result["warnings"].append("内置插件，已完成随包审计")
            return result
        record = self._records.get(plugin_id)
        if record is None:
            result["ok"] = False
            result["errors"].append(f"插件不存在: {plugin_id}")
            return result

        result["status"] = record.status
        if record.path and os.path.isdir(record.path):
            result["errors"].extend(audit_plugin_source(record.path))
            try:
                manifest = self._read_manifest(record.path)
                result["plugin_api_version"] = manifest.plugin_api_version
                self._check_api_version(manifest.plugin_api_version)
                for item in manifest.schema_fields():
                    if item.type == "secret" and item.default not in (None, "", DEFAULT_MASK):
                        result["warnings"].append(
                            f"secret 字段 {item.key} 不应携带默认值"
                        )
            except Exception as exc:  # noqa: BLE001 - 自检读清单失败记入 errors
                result["errors"].append(redact_text(str(exc)))
        if record.status == STATUS_ERROR and record.error:
            result["errors"].append(record.error)
        result["ok"] = not result["errors"]
        return result

    def _is_builtin(self, plugin_id: str) -> bool:
        from .connectors.base import CONNECTORS
        from .integrations.base import INTEGRATIONS

        for registry in (CONNECTORS, INTEGRATIONS):
            origin = registry.origin(plugin_id)
            if origin and origin.get("builtin", True):
                return True
        return False


# --------------------------------------------------------------------------- #
# 加载工具
# --------------------------------------------------------------------------- #
def _ensure_parent(path: str) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)


def _safe_plugin_id(value: str) -> str:
    """把任意来源的插件名规整成合法的 ``plugin id``。"""
    text = re.sub(r"[^a-z0-9_\-]+", "-", str(value or "").lower()).strip("-")
    if not text or not re.match(r"^[a-z0-9]", text):
        text = f"plugin-{text}".strip("-")
    if len(text) < 2:  # 合法 id 至少两个字符
        text = f"{text}-1"
    return text[:PLUGIN_ID_MAX_LENGTH]


def _dir_sha256(plugin_dir: str) -> str:
    """对插件目录内所有文件做稳定的 SHA256 摘要（用于来源追溯）。"""
    digest = hashlib.sha256()
    root = Path(plugin_dir)
    for path in sorted(root.rglob("*")):
        if "__pycache__" in path.parts:
            continue
        if not path.is_file():
            continue
        if path.suffix in (".pyc", ".pyo"):
            continue
        rel = path.relative_to(root).as_posix()
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError:  # pragma: no cover
            continue
        digest.update(b"\0")
    return digest.hexdigest()


def _invalidate_plugin_bytecode(plugin_dir: str) -> None:
    """删除插件目录下源码对应的字节码缓存。

    macOS 系统 Python 会把 ``__pycache__`` 重定向到
    ``~/Library/Caches/com.apple.python``，插件升级后若新旧源码大小与 mtime
    相同（ZIP 解压时间精度到秒），可能命中旧 ``.pyc`` 而加载旧代码。
    加载前按源码路径清理缓存，保证升级后总是编译当前文件。
    """
    try:
        # 加载入口类时使用 os.path.realpath 解析路径，缓存路径也以 realpath 为准；
        # 在 macOS 上 /var 与 /private/var 是符号链接，二者 cache_from_source
        # 可能指向不同的缓存文件，因此同时清理两种路径形态。
        roots = {Path(os.path.abspath(plugin_dir)), Path(os.path.realpath(plugin_dir))}
        if not any(root.is_dir() for root in roots):
            return
        seen: Set[str] = set()
        for root in roots:
            if not root.is_dir():
                continue
            for path in root.rglob("*.py"):
                key = str(path)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    cache = importlib.util.cache_from_source(key)
                except (NotImplementedError, ValueError):
                    continue
                if os.path.exists(cache):
                    try:
                        os.remove(cache)
                    except OSError:  # pragma: no cover - 清理失败不影响源码加载
                        pass
    except OSError:  # pragma: no cover - 目录扫描异常时保持原行为
        return


def _load_entrypoint_class(plugin_dir: str, entrypoint: str, plugin_id: str) -> type:
    """从插件目录加载 ``模块:属性`` 形式的入口类。

    安全约束：模块名每一段必须是合法 Python 标识符，解析出的文件
    必须位于插件目录内（``commonpath`` 二次兜底），杜绝
    ``plugin.json`` 用绝对路径或 ``..`` 穿越逃逸出 AST 审计范围。
    """
    module_name, _, attr = entrypoint.partition(":")
    module_name = module_name.strip()
    attr = attr.strip()
    if not module_name or not attr:
        raise ValueError(f"entrypoint 需为 '模块:属性' 形式: {entrypoint!r}")

    segments = module_name.split(".")
    if not all(seg.isidentifier() for seg in segments):
        raise ValueError(f"entrypoint 模块名非法: {entrypoint!r}")
    if not attr.isidentifier():
        raise ValueError(f"entrypoint 属性名非法: {entrypoint!r}")

    _invalidate_plugin_bytecode(plugin_dir)
    root = os.path.realpath(plugin_dir)
    rel = os.path.join(*segments)
    module_file = os.path.join(root, rel + ".py")
    pkg_init = os.path.join(root, rel, "__init__.py")
    if os.path.isfile(module_file):
        candidate = module_file
    elif os.path.isfile(pkg_init):
        candidate = pkg_init
    else:
        raise FileNotFoundError(f"找不到插件入口模块: {module_name}")
    # 二次兜底：入口文件必须仍在插件目录内（防符号链接 / 平台差异）。
    if os.path.commonpath([root, os.path.realpath(candidate)]) != root:
        raise ValueError(f"entrypoint 越出插件目录: {entrypoint!r}")

    unique = "_costhub_plugin_{}_{}".format(
        re.sub(r"[^0-9a-zA-Z_]", "_", plugin_id),
        hashlib.sha1(os.path.abspath(candidate).encode("utf-8")).hexdigest()[
            :MODULE_HASH_PREFIX_LEN
        ],
    )
    # 入口位于包内时，先把包按唯一名登记到 ``sys.modules``，
    # 这样入口模块里的相对导入（``from .helper import X``）才能解析。
    pkg_dir = os.path.dirname(candidate)
    init_file = os.path.join(pkg_dir, "__init__.py")
    if os.path.isfile(init_file):
        pkg_name = f"{unique}_pkg"
        pkg_spec = importlib.util.spec_from_file_location(
            pkg_name, init_file, submodule_search_locations=[pkg_dir]
        )
        if pkg_spec is None or pkg_spec.loader is None:
            raise ImportError(f"无法加载插件包: {pkg_dir}")
        pkg_module = importlib.util.module_from_spec(pkg_spec)
        sys.modules[pkg_name] = pkg_module
        try:
            pkg_spec.loader.exec_module(pkg_module)
        except Exception:  # noqa: BLE001 - 包初始化失败要清理半成品再上抛
            sys.modules.pop(pkg_name, None)
            raise
        if os.path.abspath(candidate) == os.path.abspath(init_file):
            # 入口就是包本身（``pkg:Cls``）：直接取属性，禁止二次执行
            # ``__init__.py``（双执行会重复顶层副作用并让相对导入失配）。
            if not hasattr(pkg_module, attr):
                raise AttributeError(f"插件入口缺少属性 {attr}")
            return getattr(pkg_module, attr)
        sub_module = os.path.splitext(os.path.relpath(candidate, pkg_dir))[0]
        module_full_name = f"{pkg_name}.{sub_module.replace(os.sep, '.')}"
    else:
        module_full_name = unique
    spec = importlib.util.spec_from_file_location(module_full_name, candidate)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载插件模块: {candidate}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_full_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:  # noqa: BLE001 - 加载失败要清理半成品模块再上抛
        sys.modules.pop(module_full_name, None)
        raise
    if not hasattr(module, attr):
        raise AttributeError(f"插件入口缺少属性 {attr}")
    return getattr(module, attr)


def _purge_plugin_modules(plugin_id: Optional[str] = None) -> None:
    """清理 ``sys.modules`` 中由插件加载器生成的模块。

    ``plugin_id=None`` 时清理全部外部插件模块（``reload`` 重扫前调用，保证包形式
    升级会重新导入子模块）；传入 ``plugin_id`` 时只清理该插件的模块。
    """
    if plugin_id is None:
        prefix = "_costhub_plugin_"
    else:
        safe = re.sub(r"[^0-9a-zA-Z_]", "_", str(plugin_id))
        prefix = f"_costhub_plugin_{safe}_"
    for name in list(sys.modules):
        if name == prefix.rstrip("_") or name.startswith(prefix):
            sys.modules.pop(name, None)


def _purge_modules_under(root: str) -> None:
    """清理 ``__file__`` 位于指定目录（如安装 staging）下的插件模块。"""
    real_root = os.path.realpath(root)
    prefix = real_root.rstrip(os.sep) + os.sep
    for name in list(sys.modules):
        if not name.startswith("_costhub_plugin_"):
            continue
        module = sys.modules.get(name)
        module_file = getattr(module, "__file__", None)
        if not module_file:
            continue
        try:
            real_file = os.path.realpath(str(module_file))
        except OSError:  # pragma: no cover - 路径异常直接清理
            sys.modules.pop(name, None)
            continue
        if real_file == real_root or real_file.startswith(prefix):
            sys.modules.pop(name, None)


# --------------------------------------------------------------------------- #
# 配置 / 引用查询工具
# --------------------------------------------------------------------------- #
def _cfg_section(cfg: Any, name: str) -> Dict[str, Any]:
    if hasattr(cfg, "section"):
        try:
            section = cfg.section(name)
            return dict(section) if isinstance(section, dict) else {}
        except Exception:  # noqa: BLE001 - 配置对象异常时按空分节处理
            return {}
    if isinstance(cfg, dict):
        value = cfg.get(name)
        return dict(value) if isinstance(value, dict) else {}
    return {}


def _cfg_value(cfg: Any, attr: str, key: str, default: Any = None) -> Any:
    value = getattr(cfg, attr, None) if not isinstance(cfg, dict) else None
    if value is not None:
        return value
    if isinstance(cfg, dict):
        return cfg.get(key, default)
    data = getattr(cfg, "data", None)
    if isinstance(data, dict):
        return data.get(key, default)
    return default


def _plugins_dir_for(cfg: Any) -> str:
    section = _cfg_section(cfg, "plugins")
    return str(
        section.get("dir") or os.path.join("data", "plugins")
    )


def _accounts_file_for(cfg: Any) -> str:
    return str(
        _cfg_value(cfg, "accounts_file", "accounts_file", "accounts.json")
        or "accounts.json"
    )


def _targets_file_for(cfg: Any) -> str:
    return str(
        _cfg_value(cfg, "targets_file", "targets_file", "targets.json")
        or "targets.json"
    )


def _read_json_safe(path: str) -> Any:
    """容错读取 JSON（缺失 / 损坏返回 None），仅用于引用检查等只读场景。"""
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def _plugin_known_names(
    plugin_id: str,
    names: Optional[List[str]] = None,
    manager: Optional[PluginManager] = None,
) -> List[str]:
    """汇总一个插件注册到连接器 / 出口注册表的名字（用于引用检查）。"""
    out: List[str] = []
    seen = set()

    def _add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)

    for name in names or []:
        _add(name)
    manager = manager or get_plugin_manager()
    if manager is not None:
        record = manager._records.get(plugin_id)
        if record is not None:
            for name in record.registered or []:
                _add(name)
        installed = manager._installed_map().get(plugin_id) or {}
        if isinstance(installed, dict):
            for name in installed.get("registered") or []:
                _add(name)
        from .connectors.base import CONNECTORS
        from .integrations.base import INTEGRATIONS

        for registry in (CONNECTORS, INTEGRATIONS):
            for name in registry.names():
                origin = registry.origin(name) or {}
                if (
                    not origin.get("builtin", True)
                    and str(origin.get("plugin_id") or "") == plugin_id
                ):
                    _add(name)
    if not out:
        _add(plugin_id)
    return out


def plugin_references(
    cfg: Any,
    plugin_id: str,
    names: Optional[List[str]] = None,
    manager: Optional[PluginManager] = None,
) -> List[Dict[str, Any]]:
    """返回账号 / 财务目标中引用该插件注册名的位置列表。

    只读账号与目标 JSON 文件，不访问 Hub / SQLite；文件缺失或损坏按「无引用」
    处理（卸载时宁可少拦一次，也不能因为读取失败就误删正在使用的插件）。
    """
    known = set(_plugin_known_names(plugin_id, names=names, manager=manager))
    refs: List[Dict[str, Any]] = []

    accounts_data = _read_json_safe(_accounts_file_for(cfg))
    if isinstance(accounts_data, dict) and isinstance(accounts_data.get("accounts"), dict):
        for name, spec in accounts_data["accounts"].items():
            if not isinstance(spec, dict):
                continue
            connector = str(spec.get("connector") or "").strip()
            if connector and connector in known:
                refs.append(
                    {
                        "type": "account",
                        "kind": "account",
                        "name": str(name),
                        "site": str(name),
                        "value": connector,
                    }
                )

    targets_data = _read_json_safe(_targets_file_for(cfg))
    if isinstance(targets_data, dict) and isinstance(targets_data.get("targets"), dict):
        for target_id, spec in targets_data["targets"].items():
            if not isinstance(spec, dict):
                continue
            integration = str(spec.get("integration") or "").strip()
            if integration and integration in known:
                refs.append(
                    {
                        "type": "target",
                        "kind": "target",
                        "name": str(target_id),
                        "site": str(target_id),
                        "value": integration,
                    }
                )
    return refs


# --------------------------------------------------------------------------- #
# 插件市场索引与缓存
# --------------------------------------------------------------------------- #
def _marketplace_cache_path(cfg: Any) -> str:
    return os.path.join(_plugins_dir_for(cfg), MARKETPLACE_CACHE_FILE)


def _read_marketplace_cache(cfg: Any) -> Dict[str, Any]:
    data = _read_json_safe(_marketplace_cache_path(cfg))
    if not isinstance(data, dict):
        return {"sources": {}}
    sources = data.get("sources")
    if not isinstance(sources, dict):
        sources = {}
    return {"sources": sources}


def _write_marketplace_cache(cfg: Any, cache: Dict[str, Any]) -> None:
    path = _marketplace_cache_path(cfg)
    _ensure_parent(path)
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(
                {"version": 1, "sources": cache.get("sources", {}) or {}},
                fh,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
        os.replace(tmp, path)
    except OSError:  # pragma: no cover - 缓存写失败不影响主流程
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _registry_urls(cfg: Any) -> List[str]:
    section = _cfg_section(cfg, "plugins")
    raw = section.get("registry_urls") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    for item in raw:
        url = str(item or "").strip()
        if url and url not in out:
            out.append(url)
    return out


def _normalize_market_entry(item: Any, source_url: str) -> Optional[Dict[str, Any]]:
    if not isinstance(item, dict):
        return None
    plugin_id = str(item.get("id") or "").strip()
    if not plugin_id:
        return None
    out = dict(item)
    out["id"] = plugin_id
    out["name"] = str(out.get("name") or plugin_id)
    out["version"] = str(out.get("version") or "")
    out["kind"] = str(out.get("kind") or "").strip().lower()
    out["author"] = str(out.get("author") or "")
    out["description"] = str(out.get("description") or "")
    homepage = str(out.get("homepage") or "").strip()
    out["homepage"] = homepage if _is_http_url(homepage) else ""
    out["download_url"] = str(out.get("download_url") or "")
    out["sha256"] = str(out.get("sha256") or "").strip().lower()
    trust = str(out.get("trust_level") or "community").strip().lower()
    out["trust_level"] = trust if trust in TRUST_LEVELS else "community"
    tags = out.get("tags")
    out["tags"] = [str(t) for t in tags] if isinstance(tags, list) else []
    perms = out.get("permissions")
    out["permissions"] = perms if isinstance(perms, dict) else {}
    out["source_url"] = source_url
    return out


def _fetch_marketplace_json(url: str) -> Dict[str, Any]:
    url = _require_http_url(url)
    safe_url = redact_url(url)
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "CostHub/1.0 plugin-marketplace",
        },
    )
    try:
        with _open_http_url(request, timeout=MARKETPLACE_HTTP_TIMEOUT) as resp:
            raw = resp.read(MAX_MARKETPLACE_INDEX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise ValueError(f"市场索引请求失败: HTTP {exc.code} {safe_url}") from exc
    except urllib.error.URLError as exc:
        raise ValueError(
            f"市场索引无法连接: {safe_url}（{redact_text(exc.reason)}）"
        ) from exc
    except OSError as exc:
        raise ValueError(
            f"市场索引读取失败: {safe_url}（{redact_text(exc)}）"
        ) from exc
    if len(raw) > MAX_MARKETPLACE_INDEX_BYTES:
        raise ValueError(f"市场索引文件过大: {safe_url}")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"市场索引不是合法 JSON: {safe_url}（{exc}）") from exc
    if not isinstance(data, dict) or not isinstance(data.get("plugins"), list):
        raise ValueError(f"市场索引格式错误: {safe_url}（需要 plugins 数组）")
    return data


@_with_plugin_lock
def fetch_marketplace_index(
    cfg: Any, force_refresh: bool = False
) -> Dict[str, Any]:
    """拉取并合并所有 ``plugins.registry_urls`` 指定的社区市场索引。

    返回 ``{schema_version, updated_at, plugins, errors, sources, cached,
    fetched_at}``。单源不可达时记录到 ``errors`` 并继续使用其它源（或旧缓存），
    绝不抛异常拖垮主流程。索引结果缓存到 ``<plugins_dir>/marketplace_cache.json``，
    默认 TTL 300 秒；``force_refresh=True`` 时忽略缓存重新拉取。
    """
    urls = _registry_urls(cfg)
    if not urls:
        return {
            "schema_version": 1,
            "updated_at": "",
            "plugins": [],
            "errors": [],
            "sources": [],
            "cached": False,
            "fetched_at": _now_iso(),
        }

    cache = _read_marketplace_cache(cfg)
    sources_cache: Dict[str, Any] = dict(cache.get("sources") or {})
    now = time.time()
    merged: List[Dict[str, Any]] = []
    seen = set()
    errors: List[Dict[str, str]] = []
    source_info: List[Dict[str, Any]] = []
    updated_candidates: List[str] = []
    all_cached = True
    changed = False

    for url in urls:
        safe_url = redact_url(url)
        cached_entry = sources_cache.get(url)
        if not isinstance(cached_entry, dict):
            cached_entry = None
        used_cache = False
        plugins: List[Dict[str, Any]] = []
        updated_at = ""
        ok = True
        error_message = ""

        fresh = False
        if cached_entry is not None:
            try:
                fetched_at = float(cached_entry.get("fetched_at") or 0.0)
                fresh = (now - fetched_at) < MARKETPLACE_CACHE_TTL_SECONDS
            except (TypeError, ValueError):
                fresh = False
        if fresh and not force_refresh:
            plugins = [
                p for p in (cached_entry.get("plugins") or []) if isinstance(p, dict)
            ]
            updated_at = str(cached_entry.get("updated_at") or "")
            used_cache = True
        else:
            try:
                index = _fetch_marketplace_json(url)
                for item in index.get("plugins") or []:
                    entry = _normalize_market_entry(item, url)
                    if entry is not None:
                        plugins.append(entry)
                updated_at = str(index.get("updated_at") or "")
                sources_cache[url] = {
                    "fetched_at": now,
                    "updated_at": updated_at,
                    "plugins": plugins,
                }
                changed = True
            except Exception as exc:  # noqa: BLE001 - 单源失败降级，不拖垮其它源
                ok = False
                error_message = redact_text(str(exc))
                errors.append({"url": safe_url, "message": error_message})
                if cached_entry is not None:
                    plugins = [
                        p
                        for p in (cached_entry.get("plugins") or [])
                        if isinstance(p, dict)
                    ]
                    updated_at = str(cached_entry.get("updated_at") or "")
                    used_cache = True
        if not used_cache or not ok:
            all_cached = False
        if updated_at:
            updated_candidates.append(updated_at)
        source_info.append(
            {
                "url": safe_url,
                "ok": ok,
                "cached": used_cache,
                "error": error_message,
                "count": len(plugins),
            }
        )
        for entry in plugins:
            plugin_id = str(entry.get("id") or "").strip()
            if not plugin_id or plugin_id in seen:
                continue
            seen.add(plugin_id)
            merged.append(dict(entry))

    if changed:
        cache["sources"] = sources_cache
        _write_marketplace_cache(cfg, cache)

    return {
        "schema_version": 1,
        "updated_at": max(updated_candidates) if updated_candidates else "",
        "plugins": merged,
        "errors": errors,
        "sources": source_info,
        "cached": bool(urls) and all_cached,
        "fetched_at": _now_iso(),
    }


# --------------------------------------------------------------------------- #
# ZIP 校验 / 安全解压 / 安装 / 卸载
# --------------------------------------------------------------------------- #
def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _zip_entry_is_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (int(getattr(info, "external_attr", 0) or 0) >> 16) & 0xFFFF
    return stat.S_ISLNK(mode)


def _safe_extract_zip(zf: zipfile.ZipFile, extract_dir: str) -> None:
    """安全解压：拦截绝对路径、``..`` 穿越、符号链接与解压炸弹。"""
    members = zf.infolist()
    if not members:
        raise ValueError("插件 ZIP 为空")
    total = 0
    for info in members:
        raw_name = str(info.filename or "")
        normalized = raw_name.replace("\\", "/")
        if "\x00" in normalized:
            raise ValueError(f"插件 ZIP 含非法文件名: {raw_name!r}")
        if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
            raise ValueError(f"插件 ZIP 含绝对路径条目: {raw_name!r}")
        parts = [p for p in normalized.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise ValueError(f"插件 ZIP 含路径穿越条目: {raw_name!r}")
        if _zip_entry_is_symlink(info):
            raise ValueError(f"插件 ZIP 含符号链接条目: {raw_name!r}")
        total += int(info.file_size or 0)
        if total > MAX_PLUGIN_UNCOMPRESSED_BYTES:
            raise ValueError(
                f"插件 ZIP 解压后超过上限（{MAX_PLUGIN_UNCOMPRESSED_BYTES} 字节）"
            )

    root = os.path.realpath(extract_dir)
    os.makedirs(root, exist_ok=True)
    written_total = 0
    for info in members:
        normalized = str(info.filename or "").replace("\\", "/")
        parts = [p for p in normalized.split("/") if p not in ("", ".")]
        if not parts:
            continue
        target = os.path.realpath(os.path.join(root, *parts))
        if os.path.commonpath([root, target]) != root:
            raise ValueError(f"插件 ZIP 条目越出解压目录: {info.filename!r}")
        if info.is_dir():
            os.makedirs(target, exist_ok=True)
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with zf.open(info, "r") as src, open(target, "wb") as dst:
            while True:
                chunk = src.read(64 * 1024)
                if not chunk:
                    break
                written_total += len(chunk)
                if written_total > MAX_PLUGIN_UNCOMPRESSED_BYTES:
                    raise ValueError(
                        "插件 ZIP 解压后超过上限"
                        f"（{MAX_PLUGIN_UNCOMPRESSED_BYTES} 字节）"
                    )
                dst.write(chunk)


def _find_plugin_manifest(extract_dir: str) -> Tuple[PluginManifest, str]:
    root = Path(extract_dir)
    manifests: List[Path] = []
    for path in root.rglob(MANIFEST_FILE):
        if "__MACOSX" in path.parts:
            continue
        if path.is_file():
            manifests.append(path)
    if not manifests:
        raise ValueError("插件 ZIP 缺少 plugin.json")
    if len(manifests) > 1:
        raise ValueError("插件 ZIP 包含多个 plugin.json，无法确定入口")
    manifest_path = manifests[0]
    try:
        with open(manifest_path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
        manifest = PluginManifest.from_dict(data)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f"plugin.json 校验失败: {redact_text(str(exc))}") from exc
    return manifest, str(manifest_path.parent)


def _restore_installed_entry(
    manager: PluginManager, plugin_id: str, old_entry: Dict[str, Any]
) -> None:
    state = manager._read_state()
    plugins = state.setdefault("plugins", {})
    if not isinstance(plugins, dict):
        plugins = {}
        state["plugins"] = plugins
    if old_entry:
        plugins[plugin_id] = dict(old_entry)
    else:
        plugins.pop(plugin_id, None)
    try:
        manager._write_state(state)
    except OSError:
        pass


def _plugin_target_registry(kind: str) -> Any:
    from .connectors.base import CONNECTORS
    from .integrations.base import INTEGRATIONS

    if kind == PLUGIN_KIND_CONNECTOR:
        return CONNECTORS
    if kind == PLUGIN_KIND_INTEGRATION:
        return INTEGRATIONS
    raise ValueError(f"未知插件 kind: {kind}")


def _check_registered_name_free(
    kind: str, registered_name: str, plugin_id: str
) -> None:
    registry = _plugin_target_registry(kind)
    origin = registry.origin(registered_name)
    if not origin:
        return
    if origin.get("builtin", True):
        raise ValueError(
            f"禁止覆盖内置插件: {registered_name}（外部插件不得覆盖内置项）"
        )
    owner = str(origin.get("plugin_id") or "")
    if owner and owner != plugin_id:
        raise ValueError(
            f"插件注册名冲突: {registered_name} 已被插件 {owner} 占用"
        )


@_with_plugin_lock
def install_from_zip(
    cfg: Any,
    zip_path: str,
    *,
    expected_sha256: Optional[str] = None,
    expected_plugin_id: Optional[str] = None,
    expected_kind: Optional[str] = None,
    trust_level: str = "local",
    source: str = SOURCE_ZIP,
) -> PluginRecord:
    """校验并安装一个本地插件 ZIP，返回热加载后的 :class:`PluginRecord`。

    校验顺序：体积 / 合法 ZIP → SHA256（如提供）→ ZipSlip / 符号链接检查 →
    唯一 ``plugin.json`` → API 版本 → 静态 AST 审计 → 防覆盖内置项 →
    原子替换目录 → 更新 ``installed.json`` → 热加载。

    ``expected_plugin_id`` / ``expected_kind`` 供市场安装时校验清单与索引条目一致，
    防止用索引条目 ``A`` 的 SHA256 装出清单 ``id=B`` 的插件覆盖其它插件。

    任何一步失败都抛 ``ValueError``，且不留下半安装目录 / 状态 / 注册项。
    """
    path = str(zip_path or "")
    if not path or not os.path.isfile(path):
        raise ValueError(f"插件 ZIP 不存在: {path}")
    size = os.path.getsize(path)
    if size <= 0:
        raise ValueError("插件 ZIP 为空")
    if size > MAX_PLUGIN_ZIP_BYTES:
        raise ValueError(
            f"插件 ZIP 超过大小上限（{size} > {MAX_PLUGIN_ZIP_BYTES} 字节）"
        )
    actual_sha = _sha256_file(path)
    expected = str(expected_sha256 or "").strip().lower()
    if expected:
        if not SHA256_HEX_RE.match(expected):
            raise ValueError(f"SHA256 格式非法: {expected_sha256!r}")
        if actual_sha != expected:
            raise ValueError(
                f"插件包 SHA256 校验失败（期望 {expected}，实际 {actual_sha}）"
            )
    if not zipfile.is_zipfile(path):
        raise ValueError("插件包不是合法 ZIP 文件")

    manager = load_plugins(cfg)
    if not manager.enabled:
        raise ValueError(
            "插件系统已禁用（config.plugins.enabled=false），无法安装插件"
        )
    plugins_dir = manager.plugins_dir
    os.makedirs(plugins_dir, exist_ok=True)
    staging_root = tempfile.mkdtemp(prefix=".staging-", dir=plugins_dir)
    extract_dir = os.path.join(staging_root, "extracted")
    try:
        try:
            with zipfile.ZipFile(path, "r") as zf:
                _safe_extract_zip(zf, extract_dir)
        except zipfile.BadZipFile as exc:
            raise ValueError(f"插件包不是合法 ZIP 文件: {exc}") from exc

        manifest, plugin_root = _find_plugin_manifest(extract_dir)
        if not os.path.isdir(plugin_root):
            raise ValueError("无法定位插件根目录")
        expect_id = str(expected_plugin_id or "").strip()
        if expect_id and manifest.id != expect_id:
            raise ValueError(
                f"插件清单 id 与索引条目不一致（索引 {expect_id}，"
                f"清单 {manifest.id}）"
            )
        expect_kind = str(expected_kind or "").strip().lower()
        if expect_kind and manifest.kind != expect_kind:
            raise ValueError(
                f"插件清单 kind 与索引条目不一致（索引 {expect_kind}，"
                f"清单 {manifest.kind}）"
            )
        manager._check_api_version(manifest.plugin_api_version)
        if manager._is_builtin(manifest.id):
            raise ValueError(
                f"禁止覆盖内置插件: {manifest.id}（外部插件不得覆盖内置项）"
            )
        violations = audit_plugin_source(plugin_root)
        if violations:
            raise ValueError(
                "静态安全审计未通过: " + "；".join(violations)
            )

        cls = _load_entrypoint_class(plugin_root, manifest.entrypoint, manifest.id)
        _sync_manifest_to_class(manifest, cls)
        if manifest.kind == PLUGIN_KIND_CONNECTOR:
            if not issubclass(cls, BaseConnector):
                raise ValueError("connector 插件必须继承 BaseConnector")
        elif manifest.kind == PLUGIN_KIND_INTEGRATION:
            if not issubclass(cls, BaseIntegration):
                raise ValueError("integration 插件必须继承 BaseIntegration")
        else:  # pragma: no cover - manifest 已校验 kind
            raise ValueError(f"未知插件 kind: {manifest.kind}")
        registered_name = str(getattr(cls, "name", "") or manifest.id).strip()
        if not registered_name:
            raise ValueError("插件注册名不能为空")
        _check_registered_name_free(manifest.kind, registered_name, manifest.id)

        trust = str(trust_level or "local").strip().lower()
        if trust not in TRUST_LEVELS:
            trust = "local"
        source_value = str(source or SOURCE_ZIP)

        target_dir = os.path.join(plugins_dir, manifest.id)
        plugins_real = os.path.realpath(plugins_dir)
        target_real = os.path.realpath(target_dir)
        if os.path.commonpath([plugins_real, target_real]) != plugins_real:
            raise ValueError(f"非法插件 id / 目标路径: {manifest.id}")

        state_before = manager._read_state()
        old_entry = dict(
            (state_before.get("plugins") or {}).get(manifest.id) or {}
        )
        backup_dir: Optional[str] = None
        if os.path.exists(target_dir):
            backup_dir = os.path.join(
                plugins_dir,
                f".backup-{manifest.id}-{os.getpid()}-{int(time.time() * 1000)}",
            )
            os.replace(target_dir, backup_dir)
        try:
            os.replace(plugin_root, target_dir)
            manager._set_installed(
                manifest.id,
                enabled=True,
                source=source_value,
                sha256=actual_sha,
                trust_level=trust,
                version=manifest.version,
                kind=manifest.kind,
                installed_at=_now_iso(),
                registered=[registered_name],
            )
            manager.reload()
            record = manager.get_record(manifest.id)
            if record is None:
                raise ValueError(f"插件 {manifest.id} 加载后未产生记录")
            if record.status != STATUS_OK:
                raise ValueError(
                    f"插件 {manifest.id} 加载失败: {record.error or '未知错误'}"
                )
            if backup_dir and os.path.exists(backup_dir):
                shutil.rmtree(backup_dir, ignore_errors=True)
            return record
        except Exception:
            if os.path.exists(target_dir):
                shutil.rmtree(target_dir, ignore_errors=True)
            if backup_dir and os.path.exists(backup_dir):
                try:
                    os.replace(backup_dir, target_dir)
                except OSError:
                    pass
            _restore_installed_entry(manager, manifest.id, old_entry)
            try:
                manager.reload()
            except Exception:  # noqa: BLE001 - 回滚后的加载失败不覆盖原始异常
                pass
            raise
    finally:
        # 清理预检阶段从 staging 加载的模块（注册表里只应保留目标目录版本）。
        _purge_modules_under(staging_root)
        shutil.rmtree(staging_root, ignore_errors=True)


def _download_file(url: str, dest_path: str) -> None:
    url = _require_http_url(url)
    safe_url = redact_url(url)
    request = urllib.request.Request(
        url, headers={"User-Agent": "CostHub/1.0 plugin-marketplace"}
    )
    try:
        with _open_http_url(request, timeout=MARKETPLACE_HTTP_TIMEOUT) as resp:
            length = resp.headers.get("Content-Length")
            if length is not None:
                try:
                    declared = int(length)
                except (TypeError, ValueError):
                    declared = 0
                if declared > MAX_PLUGIN_ZIP_BYTES:
                    raise ValueError(
                        f"插件包超过大小上限（{declared} > {MAX_PLUGIN_ZIP_BYTES} 字节）"
                    )
            total = 0
            with open(dest_path, "wb") as fh:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_PLUGIN_ZIP_BYTES:
                        raise ValueError(
                            f"插件包超过大小上限（> {MAX_PLUGIN_ZIP_BYTES} 字节）"
                        )
                    fh.write(chunk)
    except ValueError:
        raise
    except urllib.error.HTTPError as exc:
        raise ValueError(
            f"插件包下载失败: HTTP {exc.code} {safe_url}"
        ) from exc
    except urllib.error.URLError as exc:
        raise ValueError(
            f"插件包无法连接: {safe_url}（{redact_text(exc.reason)}）"
        ) from exc
    except OSError as exc:
        raise ValueError(
            f"插件包下载失败: {safe_url}（{redact_text(exc)}）"
        ) from exc


@_with_plugin_lock
def install_from_marketplace(cfg: Any, plugin_id: str) -> PluginRecord:
    """从社区市场索引查条目 → 下载 Release ZIP → 强制校验 SHA256 → 安装。"""
    target_id = str(plugin_id or "").strip()
    if not target_id:
        raise ValueError("缺少 plugin_id")
    index = fetch_marketplace_index(cfg)
    entry: Optional[Dict[str, Any]] = None
    for item in index.get("plugins") or []:
        if str(item.get("id") or "") == target_id:
            entry = item
            break
    if entry is None:
        # 缓存可能过期：索引里找不到时强制刷新一次再试。
        index = fetch_marketplace_index(cfg, force_refresh=True)
        for item in index.get("plugins") or []:
            if str(item.get("id") or "") == target_id:
                entry = item
                break
    if entry is None:
        raise ValueError(f"市场索引中不存在插件: {target_id}")
    download_url = str(entry.get("download_url") or "").strip()
    expected = str(entry.get("sha256") or "").strip().lower()
    if not download_url:
        raise ValueError(f"市场条目 {target_id} 缺少 download_url")
    if not SHA256_HEX_RE.match(expected):
        raise ValueError(f"市场条目 {target_id} 缺少合法的 64 位 sha256")

    fd, tmp_path = tempfile.mkstemp(prefix="costhub-market-", suffix=".zip")
    os.close(fd)
    try:
        _download_file(download_url, tmp_path)
        trust = str(entry.get("trust_level") or "community")
        return install_from_zip(
            cfg,
            tmp_path,
            expected_sha256=expected,
            expected_plugin_id=target_id,
            expected_kind=str(entry.get("kind") or "").strip().lower() or None,
            trust_level=trust,
            source=SOURCE_MARKETPLACE,
        )
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _find_plugin_dir(manager: PluginManager, plugin_id: str) -> Optional[str]:
    record = manager._records.get(plugin_id)
    if record is not None and record.path and os.path.isdir(record.path):
        return record.path
    plugins_dir = manager.plugins_dir
    if not os.path.isdir(plugins_dir):
        return None
    for entry, plugin_dir in manager._discover_dirs():
        try:
            manifest = manager._read_manifest(plugin_dir)
        except Exception:  # noqa: BLE001 - 损坏目录跳过
            continue
        if manifest.id == plugin_id:
            return plugin_dir
    direct = os.path.join(plugins_dir, plugin_id)
    return direct if os.path.isdir(direct) else None


@_with_plugin_lock
def uninstall_plugin(
    cfg: Any, plugin_id: str, *, force: bool = False
) -> Dict[str, Any]:
    """卸载外部插件：先检查账号 / 财务目标引用，再摘除注册项并删除目录。

    被引用且 ``force=False`` 时返回 ``{"ok": False, "references": [...]}``，
    不修改任何文件或注册表；``force=True`` 或确认无引用后返回
    ``{"ok": True, "removed": True, ...}``。内置插件与未知插件抛异常。
    """
    target_id = str(plugin_id or "").strip()
    if not target_id:
        raise ValueError("缺少 plugin_id")
    manager = load_plugins(cfg)
    if manager._is_builtin(target_id):
        raise ValueError(f"不能卸载内置插件: {target_id}")
    if not manager._loaded:
        manager.load_all()
    installed = manager._installed_map().get(target_id) or {}
    record = manager.get_record(target_id)
    plugin_dir = _find_plugin_dir(manager, target_id)
    if record is None and not installed and plugin_dir is None:
        raise KeyError(f"未知插件: {target_id}")
    source_value = str(
        (record.source if record is not None else "")
        or (installed.get("source") if isinstance(installed, dict) else "")
        or ""
    )
    if source_value == SOURCE_ENTRY_POINT and not plugin_dir:
        raise ValueError(
            f"插件 {target_id} 通过 Python entry_points 安装，"
            "请使用 pip uninstall 卸载，或先使用 disable 停用"
        )

    names = _plugin_known_names(target_id, manager=manager)
    references = plugin_references(cfg, target_id, names=names, manager=manager)
    if references and not force:
        return {
            "ok": False,
            "removed": False,
            "plugin_id": target_id,
            "references": references,
            "message": (
                f"插件仍被 {len(references)} 处配置引用，"
                "请先修改或删除引用，或确认后使用 force 卸载"
            ),
        }

    from .connectors.base import CONNECTORS
    from .integrations.base import INTEGRATIONS

    removed_names: List[str] = []
    for registry in (CONNECTORS, INTEGRATIONS):
        removed_names.extend(registry.unregister_by_plugin(target_id))

    if plugin_dir and os.path.isdir(plugin_dir):
        plugins_real = os.path.realpath(manager.plugins_dir)
        dir_real = os.path.realpath(plugin_dir)
        if os.path.commonpath([plugins_real, dir_real]) == plugins_real:
            shutil.rmtree(dir_real, ignore_errors=True)
        else:
            raise ValueError(f"拒绝删除插件目录之外的路径: {plugin_dir}")

    state = manager._read_state()
    plugins_state = state.get("plugins")
    if isinstance(plugins_state, dict):
        plugins_state.pop(target_id, None)
    else:
        state["plugins"] = {}
    manager._write_state(state)
    try:
        _purge_plugin_modules(target_id)
        manager.reload()
    except Exception:  # noqa: BLE001 - 卸载后的重扫失败不应留下半删注册项
        manager._records.pop(target_id, None)
    return {
        "ok": True,
        "removed": True,
        "plugin_id": target_id,
        "unregistered": removed_names,
        "references": references,
        "message": "插件已卸载",
    }


# --------------------------------------------------------------------------- #
# 进程级单例（启动时幂等加载）
# --------------------------------------------------------------------------- #
_MANAGER: Optional[PluginManager] = None


@_with_plugin_lock
def load_plugins(
    config: Optional[Config] = None, *, force: bool = False
) -> PluginManager:
    """幂等地加载全部插件，返回进程级 :class:`PluginManager`。

    CLI 与 ``api.app.create_app()`` 启动时各调用一次；重复调用不会重复注册。

    ``force=True`` 或 ``plugins.dir`` / ``plugins.enabled`` 配置发生变化时，
    会先摘除旧的外部注册项再重新加载（等价于一次完整 ``reload()``），
    避免外部插件二次注册撞上防覆盖检查。
    """
    global _MANAGER
    candidate = PluginManager(config)
    signature = (candidate.plugins_dir, candidate.enabled)
    if _MANAGER is not None and not force and signature == _MANAGER._signature:
        return _MANAGER
    # 复用旧管理器做 reload：先摘除旧外部注册项，再按新配置重新发现。
    manager = _MANAGER if _MANAGER is not None else candidate
    manager.plugins_dir = candidate.plugins_dir
    manager.enabled = candidate.enabled
    manager.config = candidate.config
    manager.reload()
    manager._signature = signature
    _MANAGER = manager
    return manager


def get_plugin_manager() -> Optional[PluginManager]:
    """取进程级插件管理器（尚未加载时返回 None）。"""
    return _MANAGER


__all__ = [
    "PluginManager",
    "PluginRecord",
    "audit_plugin_source",
    "fetch_marketplace_index",
    "install_from_zip",
    "install_from_marketplace",
    "uninstall_plugin",
    "plugin_references",
    "load_plugins",
    "get_plugin_manager",
    "MANIFEST_FILE",
    "INSTALLED_STATE_FILE",
    "MARKETPLACE_CACHE_FILE",
    "MARKETPLACE_CACHE_TTL_SECONDS",
    "ENTRY_POINT_GROUPS",
    "FORBIDDEN_IMPORTS",
    "STATUS_OK",
    "STATUS_ERROR",
    "STATUS_DISABLED",
]
