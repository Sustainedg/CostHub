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
import hashlib
import importlib.util
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import Config
from .connectors.base import BaseConnector, register_connector
from .core.plugins import (
    DEFAULT_MASK,
    PLUGIN_API_VERSION,
    PLUGIN_KIND_CONNECTOR,
    PLUGIN_KIND_INTEGRATION,
    PluginManifest,
)
from .core.redact import redact_text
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

#: 生成合法 plugin id 时的最大长度（与 ``core.plugins`` 的 id 正则对齐）。
PLUGIN_ID_MAX_LENGTH = 49
#: 模块唯一名里拼入的文件路径摘要前缀长度。
MODULE_HASH_PREFIX_LEN = 10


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

    def reload(self) -> List[Dict[str, Any]]:
        """重新扫描并加载全部插件（先摘除已注册的外部插件）。"""
        self._unregister_external()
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
            record.trust_level = manifest.trust_level
            record.plugin_api_version = manifest.plugin_api_version
            record.sha256 = _dir_sha256(plugin_dir)
            entry = installed_map.get(record.plugin_id, {}) or {}
            record.installed_at = str(entry.get("installed_at") or "")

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


# --------------------------------------------------------------------------- #
# 进程级单例（启动时幂等加载）
# --------------------------------------------------------------------------- #
_MANAGER: Optional[PluginManager] = None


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
    "load_plugins",
    "get_plugin_manager",
    "MANIFEST_FILE",
    "INSTALLED_STATE_FILE",
    "ENTRY_POINT_GROUPS",
    "FORBIDDEN_IMPORTS",
    "STATUS_OK",
    "STATUS_ERROR",
    "STATUS_DISABLED",
]
