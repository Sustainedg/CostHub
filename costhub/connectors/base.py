# -*- coding: utf-8 -*-
"""第一层：数据源连接器基类与注册表。

连接器的唯一职责：**跟外部系统打交道，把厂商原始响应翻译成 RawRecord**。

硬性约束（架构红线）：
  * 连接器 **不得** 产出 ``Expense``（那是标准化层的活）；
  * 连接器 **不得** 改写金额/币种/供应商名（保持厂商原样）；
  * 连接器 **不得** 落库、也不得直接调用存储层；
  * 连接器只允许依赖 ``core``（共享契约）与外部 SDK / HTTP 库。

新增一个数据源：
    1. 继承 BaseConnector，实现 ``collect()`` 返回 RawRecord 列表；
    2. 在 ``costhub/connectors/__init__.py`` 里 import 一下即可生效；
    标准化层、费用管理中心、业务出口全部零改动。

坏行处理约定：解析层跳过的行 / 降级项必须通过 ``add_warning()`` 记到连接器上
（可定位到原始行号或条目），由 Hub 汇总进 ``CollectResult.warnings``，
不得静默丢弃。
"""

from __future__ import annotations

import os
from typing import Any, Dict, Iterable, List, Optional

from ..core.errors import ConnectorError, CredentialError
from ..core.models import (
    RECORD_TYPE_DETAIL,
    RECORD_TYPE_TOTAL,
    TXN_SCOPE_GLOBAL,
    RawRecord,
    register_connector_metadata,
)
from ..core.plugins import schema_to_dicts
from ..core.registry import Registry

# 连接器注册表（第一层）
CONNECTORS = Registry("连接器")

#: 旧连接器名 -> 现行连接器名。历史配置/账号里写过的旧名仍可解析。
CONNECTOR_ALIASES: Dict[str, str] = {
    "modelstudio": "aliyun_bailian",
}


def _env(name: Optional[str]) -> Optional[str]:
    """读取环境变量；名称为空时返回 None。"""
    return os.environ.get(name) if name else None


def _is_secret_option(key: str) -> bool:
    """判断连接器默认参数键是否可能携带密钥（元信息展示时剔除）。"""
    k = str(key or "").lower()
    if k in {"ak", "sk"}:
        return True
    return any(
        part in k for part in ("secret", "token", "api_key", "credential")
    )


def _merge_default_options(
    defaults: Dict[str, Any], options: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """连接器默认参数 + 账号/显式参数合并；显式 None 不覆盖已有默认值。"""
    merged = dict(defaults or {})
    for key, value in (options or {}).items():
        if value is None and key in merged:
            continue
        merged[key] = value
    return merged


# --------------------------------------------------------------------------- #
# 基类
# --------------------------------------------------------------------------- #
class BaseConnector:
    """所有连接器的统一接口。"""

    # 连接器唯一标识，落库时写进 Expense.source
    name: str = "base"
    # 统一供应商（标准化层会再做一次映射确认）
    vendor: str = "base"
    # 中文显示名
    label: str = "Base"
    # 是否支持按业务维度分组采集
    supports_dimensions: bool = False
    # 连接器专属默认参数（账号配置 / connectors.<name> 配置覆盖这里）
    default_options: Dict[str, Any] = {}
    # 调用方未指定维度时使用的默认维度
    default_dimensions: List[str] = []
    # 能力声明（供 /api/meta 与上层判断平台差异，禁止放密钥）
    capabilities: Dict[str, Any] = {
        "granularities": ["DAY", "MONTH"],
        "emits_total": False,
        "record_kinds": ["cost"],
        "data_start_date": None,
    }
    # 词典声明：由 @register 自动登记到 core，新增平台无需改共享词典表
    vendor_aliases: Dict[str, str] = {}
    dimension_catalog: List[Dict[str, str]] = []
    default_category: str = ""
    # 凭证声明
    requires_credentials: bool = True
    credential_fields: List[str] = []
    # ---- Phase 2：多厂商语义声明 ----
    #: 身份作用域：``global``（交易号全局唯一）或 ``account``（交易号只在账号内唯一）
    txn_scope: str = TXN_SCOPE_GLOBAL
    #: 是否按窗口返回全量快照（true 时 L3 会把本窗口缺席的旧行标为 superseded）
    full_snapshot: bool = False
    #: 厂商维度键 -> 规范属性（见 ``core.models.CANONICAL_ATTRIBUTES``）
    dimension_mapping: Dict[str, str] = {}
    #: 设置页可选的凭证模式（``env`` / ``ak_env`` / ``ak`` / ``api_key_env`` ...）
    credential_modes: List[Any] = []
    # ---- Phase 3：插件契约元数据 ----
    #: 连接器遵循的插件 API 版本（与 ``core.plugins.PLUGIN_API_VERSION`` 对应）
    plugin_api_version: int = 1
    #: 通用配置 Schema（``core.plugins.FieldSchema`` 的字典形式），
    #: 驱动设置页自动渲染
    config_schema: List[Dict[str, Any]] = []
    #: 一句话说明（供插件市场 / 元信息展示）
    description: str = ""

    def __init__(self, account: str, options: Optional[Dict[str, Any]] = None):
        self.account = account
        self.options = _merge_default_options(self.default_options, options)
        self._warnings: List[str] = []

    # ------------------------------------------------------------------ #
    # 采集
    # ------------------------------------------------------------------ #
    def collect(
        self,
        start: str,
        end: str,
        granularity: str = "DAY",
        dimensions: Optional[Iterable[str]] = None,
    ) -> List[RawRecord]:
        """采集 [start, end] 区间的原始记录。start/end 形如 YYYY-MM-DD。

        抛 ``ConnectorError`` 表示整次采集失败；单行坏数据应跳过并
        通过 ``add_warning()`` 记录可定位的说明。
        """
        raise NotImplementedError

    # ------------------------------------------------------------------ #
    # 工具
    # ------------------------------------------------------------------ #
    @property
    def credentials(self) -> Dict[str, Any]:
        """账号配置里的 ``credentials`` 段（未配置时为空字典）。"""
        return self.options.get("credentials") or {}

    @property
    def warnings(self) -> List[str]:
        """最近一次 ``collect`` 中被跳过 / 降级处理的行说明（副本）。"""
        return list(self._warnings)

    def add_warning(self, message: str) -> None:
        """追加一条可定位的坏行 / 降级说明。"""
        self._warnings.append(str(message))

    def clear_warnings(self) -> None:
        """清空警告（新的 ``collect`` 开始时调用）。"""
        self._warnings = []

    def requested_dimensions(
        self, dimensions: Optional[Iterable[str]] = None
    ) -> List[str]:
        """解析本次采集使用的维度。

        优先级：显式参数 > 账号/配置里的 ``dimensions``（或 ``dimension``）
        > 连接器类声明的 ``default_dimensions``。
        """
        if dimensions:
            return [str(d) for d in dimensions]
        opt = self.opt("dimensions")
        if isinstance(opt, str):
            parts = [d.strip() for d in opt.split(",") if d.strip()]
            if parts:
                return parts
        elif opt:
            return [str(d) for d in opt]
        single = self.opt("dimension")
        if single:
            if isinstance(single, str):
                return [single]
            return [str(d) for d in single]
        return [str(d) for d in (self.default_dimensions or [])]

    def opt(self, key: str, default: Any = None) -> Any:
        """读取一项配置；没配（或值为 None）时返回 ``default``。"""
        v = self.options.get(key)
        return default if v is None else v

    def resolve_secret(
        self,
        *names: str,
        required: bool = True,
        default: Optional[str] = None,
    ) -> Optional[str]:
        """从已解析的凭证字典取值；缺失且 ``required`` 时抛 ``ConnectorError``。

        凭证必须在账号配置里显式声明，由 ``resolve_credentials`` 解析后注入；
        这里不再静默回落读进程环境变量。
        """
        creds = self.credentials
        for n in names:
            val = creds.get(n)
            if val:
                return str(val)
        if required:
            raise ConnectorError(
                f"[{self.name}] 缺少凭证: {'/'.join(names)}"
                f"（请在 accounts.json 里显式配置凭证来源）"
            )
        return default

    # ------------------------------------------------------------------ #
    # 凭证解析（连接器插件自己负责，accounts 只做委托）
    # ------------------------------------------------------------------ #
    @classmethod
    def resolve_credentials(
        cls, spec: Dict[str, Any], name: str = ""
    ) -> Dict[str, Any]:
        """从账号配置解析凭证。

        默认支持三种通用形态：API Key（``api_key`` / ``api_key_env``）、
        token（``token`` / ``token_env``）、通用 AK/SK（明文或 ``*_env``）。
        云厂商专属凭证链（如阿里云 profile / OIDC）由对应连接器覆盖本方法。

        返回扁平字典，至少包含不含密钥的 ``source`` 说明；失败抛
        :class:`CredentialError`。
        """
        spec = spec or {}
        label = f"账号 '{name}'" if name else "账号"

        api_key = spec.get("api_key")
        if api_key:
            return {
                "api_key": str(api_key),
                "source": f"{label} 的 api_key（明文，不推荐）",
            }
        api_key_env = spec.get("api_key_env")
        if api_key_env:
            val = _env(str(api_key_env))
            if val:
                return {"api_key": val, "source": f"环境变量 {api_key_env}"}

        token = spec.get("token")
        if token:
            return {
                "token": str(token),
                "source": f"{label} 的 token（明文，不推荐）",
            }
        token_env = spec.get("token_env")
        if token_env:
            val = _env(str(token_env))
            if val:
                return {"token": val, "source": f"环境变量 {token_env}"}

        ak_env_spec = spec.get("access_key_id_env")
        sk_env_spec = spec.get("access_key_secret_env")
        ak = spec.get("access_key_id") or _env(
            str(ak_env_spec) if ak_env_spec else None
        )
        sk = spec.get("access_key_secret") or _env(
            str(sk_env_spec) if sk_env_spec else None
        )
        if ak and sk:
            session_token = spec.get("session_token") or spec.get("security_token")
            if not session_token:
                token_env_name = spec.get("session_token_env") or spec.get(
                    "security_token_env"
                )
                session_token = _env(str(token_env_name) if token_env_name else None)
            source = (
                "access_key_id/access_key_secret"
                if spec.get("access_key_id") or spec.get("access_key_secret")
                else f"环境变量 {ak_env_spec} / {sk_env_spec}"
            )
            return {
                "access_key_id": ak,
                "access_key_secret": sk,
                "session_token": session_token,
                "source": source,
            }

        if not cls.requires_credentials:
            return {"source": "无需凭证（本地文件型数据源）"}

        raise CredentialError(
            f"{label} 的 {cls.name} 连接器没有可用凭证。请在账号配置里显式配置 "
            f"api_key_env / token_env，或 access_key_id_env + access_key_secret_env"
            f"（也支持明文，不推荐）。不会静默读取默认环境变量。"
        )

    # ------------------------------------------------------------------ #
    # 元信息
    # ------------------------------------------------------------------ #
    @classmethod
    def metadata(cls) -> Dict[str, Any]:
        """连接器元信息（供 CLI / ``/api/meta`` 展示，不含任何密钥值）。"""
        safe_options = {
            k: v
            for k, v in (cls.default_options or {}).items()
            if not _is_secret_option(str(k))
        }
        return {
            "name": cls.name,
            "label": cls.label,
            "vendor": cls.vendor,
            "supports_dimensions": bool(cls.supports_dimensions),
            "default_dimensions": list(cls.default_dimensions or []),
            "dimensions": [dict(d) for d in (cls.dimension_catalog or [])],
            "default_options": safe_options,
            "capabilities": dict(cls.capabilities or {}),
            "vendor_aliases": dict(cls.vendor_aliases or {}),
            "default_category": str(cls.default_category or ""),
            "credential_fields": list(cls.credential_fields or []),
            "requires_credentials": bool(cls.requires_credentials),
            "txn_scope": str(getattr(cls, "txn_scope", TXN_SCOPE_GLOBAL) or TXN_SCOPE_GLOBAL),
            "full_snapshot": bool(getattr(cls, "full_snapshot", False)),
            "dimension_mapping": dict(getattr(cls, "dimension_mapping", None) or {}),
            "credential_modes": [
                dict(m) if isinstance(m, dict) else {"mode": str(m), "label": ""}
                for m in (getattr(cls, "credential_modes", None) or [])
            ],
            "credential_mode_codes": [
                (m.get("mode") if isinstance(m, dict) else str(m))
                for m in (getattr(cls, "credential_modes", None) or [])
            ],
            "description": str(getattr(cls, "description", "") or ""),
            "config_schema": schema_to_dicts(
                getattr(cls, "config_schema", None) or []
            ),
            "plugin_api_version": int(
                getattr(cls, "plugin_api_version", 1) or 1
            ),
        }


# --------------------------------------------------------------------------- #
# 注册表
# --------------------------------------------------------------------------- #
def register(name: str, cls: Optional[type] = None) -> Any:
    """注册连接器（转发到 core.Registry）并登记其声明的词典元数据。

    ``cls`` 给定则立即注册并返回该类；否则返回装饰器。
    """
    if cls is not None:
        CONNECTORS.register(name, cls)
        _register_metadata(name, cls)
        return cls

    def _deco(target: type) -> type:
        CONNECTORS.register(name, target)
        _register_metadata(name, target)
        return target

    return _deco


def register_connector(
    name: str,
    cls: type,
    *,
    builtin: bool = True,
    plugin_id: str = "",
    allow_override: bool = False,
) -> type:
    """注册连接器（含来源追踪），并登记其声明的词典元数据。

    供插件管理器加载外部连接器时使用：``builtin=False`` 会触发注册表的
    防覆盖校验，``plugin_id`` 用于插件禁用 / 卸载时精确摘除。
    """
    CONNECTORS.register(
        name,
        cls,
        builtin=builtin,
        plugin_id=plugin_id,
        allow_override=allow_override,
    )
    _register_metadata(name, cls)
    return cls


def _register_metadata(name: str, cls: type) -> None:
    """把连接器类上声明的供应商别名 / 维度 / 默认分类登记到 core。"""
    dims = [
        dict(d)
        for d in (getattr(cls, "dimension_catalog", None) or [])
        if isinstance(d, dict) and d.get("code")
    ]
    register_connector_metadata(
        connector=str(getattr(cls, "name", "") or name),
        vendor=str(getattr(cls, "vendor", "") or ""),
        label=str(getattr(cls, "label", "") or ""),
        vendor_aliases=dict(getattr(cls, "vendor_aliases", None) or {}),
        dimensions=dims,
        default_category=str(getattr(cls, "default_category", "") or ""),
        txn_scope=str(getattr(cls, "txn_scope", TXN_SCOPE_GLOBAL) or TXN_SCOPE_GLOBAL),
        full_snapshot=bool(getattr(cls, "full_snapshot", False)),
        dimension_mapping=dict(getattr(cls, "dimension_mapping", None) or {}),
        credential_modes=list(getattr(cls, "credential_modes", None) or []),
    )


def get_connector_class(name: str) -> type:
    """按名字取连接器类；未注册时抛 :class:`ConnectorError`。

    支持 ``CONNECTOR_ALIASES`` 里的旧名（如 ``modelstudio`` -> ``aliyun_bailian``）。
    """
    target = CONNECTOR_ALIASES.get(str(name), name)
    try:
        return CONNECTORS.get(target)
    except KeyError as e:
        raise ConnectorError(str(e)) from e


def create_connector(
    name: str, account: str, options: Optional[Dict[str, Any]] = None
) -> BaseConnector:
    """按名字创建一个连接器实例。"""
    return get_connector_class(name)(account=account, options=options)


def list_connectors() -> List[str]:
    """列出所有已注册的连接器名字。"""
    return CONNECTORS.names()


__all__ = [
    "BaseConnector",
    "ConnectorError",
    "CONNECTORS",
    "CONNECTOR_ALIASES",
    "register",
    "register_connector",
    "get_connector_class",
    "create_connector",
    "list_connectors",
    "RawRecord",
    "RECORD_TYPE_DETAIL",
    "RECORD_TYPE_TOTAL",
]
