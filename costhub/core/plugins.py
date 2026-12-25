# -*- coding: utf-8 -*-
"""插件清单与配置 Schema 纯模型（L0 ``core`` 层）。

这里只放**与框架无关的纯数据结构与纯函数**：统一 ``plugin.json`` 清单
（:class:`PluginManifest`）、配置字段协议（:class:`FieldSchema`）以及供
后端设置校验 / 脱敏共用的工具函数。本模块不读文件、不访问网络、
不加载插件，因此可被连接器、业务出口、插件管理器与 Web 接口安全
复用。

依赖方向：仅标准库 + ``core.errors``。
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Dict, List, Optional, Set, Union

from .errors import SettingsError

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #
#: 插件与主程序之间的契约版本。主程序只会加载 ``<=`` 本版本的插件。
PLUGIN_API_VERSION = 1

PLUGIN_KIND_CONNECTOR = "connector"
PLUGIN_KIND_INTEGRATION = "integration"
PLUGIN_KINDS = (PLUGIN_KIND_CONNECTOR, PLUGIN_KIND_INTEGRATION)

#: 通用 Schema 支持的字段原语（前端据此渲染表单，后端据此校验脱敏）。
FIELD_TYPES = (
    "string",
    "number",
    "boolean",
    "url",
    "select",
    "secret",
    "kv_map",
    "json",
)

#: 信任等级：内置 / 官方 / 社区认证 / 社区 / 本地私有。
TRUST_LEVELS = ("builtin", "official", "verified", "community", "local")

#: 字段分组：凭证 / 通用 / 高级。前端据此分区渲染。
FIELD_GROUPS = ("credential", "general", "advanced")

#: 密钥字段回传给前端时的统一掩码（回传该值表示「保持原值不变」）。
DEFAULT_MASK = "••••••"

#: 插件 id 允许的字符：小写字母 / 数字开头，
#: 后面可含小写字母、数字、``_``、``-``。
PLUGIN_ID_PATTERN = r"^[a-z0-9][a-z0-9_\-]{1,48}$"
_PLUGIN_ID_RE = re.compile(PLUGIN_ID_PATTERN)


# --------------------------------------------------------------------------- #
# 字段 Schema
# --------------------------------------------------------------------------- #
@dataclass
class FieldSchema:
    """一个可配置字段的声明。

    字段原语见 :data:`FIELD_TYPES`；``secret`` 字段在读取视图里一律掩码，
    ``env_fallback=True`` 时允许绑定同名字段的环境变量名（``<key>_env``），
    这样密钥既可以明文填写，也可以只填环境变量名，由运行期解析。
    """

    key: str
    label: str = ""
    type: str = "string"
    required: bool = False
    default: Any = None
    description: str = ""
    placeholder: str = ""
    options: List[Any] = field(default_factory=list)
    env_fallback: bool = False
    group: str = "general"

    def __post_init__(self) -> None:
        self.key = str(self.key or "").strip()
        if not self.key:
            raise ValueError("FieldSchema.key 不能为空")
        self.type = str(self.type or "string").strip().lower()
        if self.type not in FIELD_TYPES:
            raise ValueError(
                f"FieldSchema.type 非法: {self.type}（可选 {', '.join(FIELD_TYPES)}）"
            )
        self.group = str(self.group or "general").strip().lower()
        if self.group not in FIELD_GROUPS:
            self.group = "general"
        if not isinstance(self.options, list):
            self.options = [self.options]
        self.env_fallback = bool(self.env_fallback)
        self.required = bool(self.required)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "FieldSchema":
        """从 ``plugin.json`` 里的字典构造字段声明。"""
        if not isinstance(data, dict):
            raise ValueError(f"FieldSchema 需要对象，收到: {type(data).__name__}")
        allowed = {f.name for f in fields(cls)}
        kwargs = {k: v for k, v in data.items() if k in allowed}
        return cls(**kwargs)

    def to_dict(self) -> Dict[str, Any]:
        """序列化为纯字典（可直接写 JSON / 下发前端）。"""
        return asdict(self)


def schema_fields(schema: Optional[List[Any]]) -> List[FieldSchema]:
    """把「字段声明列表」统一成 :class:`FieldSchema` 列表
    （元素可以是字典）。"""
    out: List[FieldSchema] = []
    for item in schema or []:
        if isinstance(item, FieldSchema):
            out.append(item)
        elif isinstance(item, dict):
            out.append(FieldSchema.from_dict(item))
        else:
            raise ValueError(f"非法字段声明: {item!r}")
    return out


def schema_to_dicts(schema: Optional[List[Any]]) -> List[Dict[str, Any]]:
    """把字段声明列表序列化为纯字典列表（供元信息 / JSON 输出）。"""
    return [f.to_dict() for f in schema_fields(schema)]


def _option_values(item: FieldSchema) -> List[Any]:
    """提取 ``select`` 字段的合法取值集合（兼容 ``{value, label}`` 形式）。"""
    values: List[Any] = []
    for opt in item.options:
        if isinstance(opt, dict):
            if "value" in opt:
                values.append(opt["value"])
        else:
            values.append(opt)
    return values


def _is_empty(value: Any) -> bool:
    """判断字段是否「未填写」（空串 / None / 空容器）。"""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (list, dict)):
        return len(value) == 0
    return False


def _coerce_number(value: Any) -> Union[int, float]:
    if isinstance(value, bool):
        raise SettingsError("应为数字，收到布尔值")
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip()
    if text == "":
        raise SettingsError("应为数字，收到空值")
    try:
        if re.fullmatch(r"[+-]?\d+", text):
            return int(text)
        return float(text)
    except (TypeError, ValueError) as exc:
        raise SettingsError(f"应为数字，收到: {value!r}") from exc


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off", ""):
        return False
    raise SettingsError(f"应为布尔值，收到: {value!r}")


def _coerce_json(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    text = str(value).strip()
    if text == "":
        raise SettingsError("应为 JSON，收到空值")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise SettingsError(f"应为合法 JSON: {exc}") from exc


def _validate_value(item: FieldSchema, value: Any) -> Any:
    """按字段类型校验并归一单个值，非法时抛 :class:`SettingsError`。"""
    if value is None:
        if item.required:
            raise SettingsError(f"缺少必填字段: {item.label or item.key}")
        return None

    kind = item.type
    if kind in ("string", "url", "secret"):
        text = value if isinstance(value, str) else str(value)
        if item.required and text.strip() == "":
            # 必填文本不允许空串 / 纯空白。
            raise SettingsError(f"{item.label or item.key} 不能为空")
        if kind == "url" and text.strip() and "://" not in text:
            raise SettingsError(
                f"{item.label or item.key} 应为 URL（含 http:// 或 https://）"
            )
        return text
    if kind == "number":
        return _coerce_number(value)
    if kind == "boolean":
        return _coerce_bool(value)
    if kind == "select":
        allowed = _option_values(item)
        if allowed and value not in allowed:
            raise SettingsError(
                f"{item.label or item.key} 取值非法: {value!r}（可选 {allowed}）"
            )
        return value
    if kind == "kv_map":
        data = _coerce_json(value)
        if not isinstance(data, dict):
            raise SettingsError(f"{item.label or item.key} 应为键值对象")
        return data
    if kind == "json":
        return _coerce_json(value)
    raise SettingsError(f"未知字段类型: {kind}")


# --------------------------------------------------------------------------- #
# Schema 工具函数
# --------------------------------------------------------------------------- #
def validate_config_schema(
    schema: Optional[List[Any]],
    payload: Optional[Dict[str, Any]],
    old: Optional[Dict[str, Any]] = None,
    mask: str = DEFAULT_MASK,
) -> Dict[str, Any]:
    """按 Schema 校验并归一一份配置，返回可直接落盘的字典。

    语义要点：

    * ``secret`` 字段回传掩码（``mask``）或缺失时**保留旧值**；
      显式空串表示清空明文（必填 ``secret`` 清空后仍要求有
      ``<key>_env`` 环境变量名，否则报错）；
    * ``env_fallback=True`` 的 ``secret`` 字段允许同时提交 ``<key>_env`` 环境变量名；
      显式提交空串 ``<key>_env`` 表示解绑；
      本次未提交时保留旧的环境变量名；
    * 数字 / 布尔 / ``select`` / ``kv_map`` / ``json`` 均做类型转换与取值校验；
    * 未提供且非必填的字段回落到旧值或默认值，不再出现在结果里。

    非法值时抛 :class:`SettingsError`（``ValueError`` 子类）。
    """
    items = schema_fields(schema)
    payload = dict(payload or {})
    old = dict(old or {})
    result: Dict[str, Any] = {}

    for item in items:
        key = item.key

        if item.type == "secret":
            env_key = f"{key}_env"
            env_supplied = False
            if item.env_fallback:
                if env_key in payload:
                    # 显式提交：非空则绑定，空串表示解绑（不再回落旧值）。
                    if _is_empty(payload.get(env_key)):
                        result.pop(env_key, None)
                    else:
                        result[env_key] = str(payload[env_key]).strip()
                        env_supplied = True
                elif env_key in old and not _is_empty(old[env_key]):
                    # 增量更新：本次未提交则保留旧值，不静默清空。
                    result[env_key] = old[env_key]
                    env_supplied = True

            raw = payload.get(key)
            if raw == mask or raw is None:
                old_val = old.get(key)
                if not _is_empty(old_val):
                    result[key] = old_val
            elif isinstance(raw, str) and raw == "":
                # 显式清空（secret 允许空串，语义是「清掉明文」）
                result[key] = ""
            else:
                result[key] = _validate_value(item, raw)

            # 必填校验看最终值：空串等于没配，除非绑定了环境变量。
            if item.required and _is_empty(result.get(key)) and not env_supplied:
                raise SettingsError(f"缺少必填字段: {item.label or key}")
            continue

        if key in payload:
            result[key] = _validate_value(item, payload[key])
        elif key in old:
            result[key] = old[key]
        elif item.default is not None:
            default = item.default
            # 字典 / 列表默认值做深拷贝，避免多处配置共享同一可变对象。
            result[key] = copy.deepcopy(default) if isinstance(
                default, (dict, list)
            ) else default
        elif item.required:
            raise SettingsError(f"缺少必填字段: {item.label or key}")

    return result


def mask_config_by_schema(
    schema: Optional[List[Any]],
    config: Optional[Dict[str, Any]],
    mask: str = DEFAULT_MASK,
) -> Dict[str, Any]:
    """按 Schema 把 ``secret`` 字段替换成掩码，返回脱敏副本。"""
    result = dict(config or {})
    for item in schema_fields(schema):
        if item.type != "secret":
            continue
        value = result.get(item.key)
        if not _is_empty(value):
            result[item.key] = mask
    return result


def secret_keys_from_schema(schema: Optional[List[Any]]) -> Set[str]:
    """返回所有 ``secret`` 字段的键名集合。"""
    return {item.key for item in schema_fields(schema) if item.type == "secret"}


# --------------------------------------------------------------------------- #
# 插件清单
# --------------------------------------------------------------------------- #
@dataclass
class PluginManifest:
    """统一 ``plugin.json`` 清单（数据源与财务出口共用）。"""

    id: str
    name: str
    version: str
    kind: str
    entrypoint: str
    plugin_api_version: int = PLUGIN_API_VERSION
    min_costhub_version: str = ""
    author: str = ""
    description: str = ""
    homepage: str = ""
    tags: List[str] = field(default_factory=list)
    dependencies: List[str] = field(default_factory=list)
    permissions: Dict[str, Any] = field(default_factory=dict)
    config_schema: List[Any] = field(default_factory=list)
    trust_level: str = "local"

    def __post_init__(self) -> None:
        self._validate()

    def _validate(self) -> None:
        self.id = str(self.id or "").strip()
        if not _PLUGIN_ID_RE.match(self.id):
            raise ValueError(
                f"插件 id 非法: {self.id!r}（需匹配 {PLUGIN_ID_PATTERN}）"
            )
        self.kind = str(self.kind or "").strip().lower()
        if self.kind not in PLUGIN_KINDS:
            raise ValueError(
                f"插件 kind 非法: {self.kind!r}（可选 {', '.join(PLUGIN_KINDS)}）"
            )
        self.entrypoint = str(self.entrypoint or "").strip()
        if ":" not in self.entrypoint:
            raise ValueError(
                f"插件 entrypoint 需为 '模块:属性' 形式，收到: {self.entrypoint!r}"
            )
        if not str(self.name or "").strip():
            raise ValueError("插件 name 不能为空")
        if not str(self.version or "").strip():
            raise ValueError("插件 version 不能为空")
        try:
            self.plugin_api_version = int(self.plugin_api_version)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"plugin_api_version 需为整数，收到: {self.plugin_api_version!r}"
            ) from exc
        self.trust_level = str(self.trust_level or "local").strip().lower()
        if self.trust_level not in TRUST_LEVELS:
            self.trust_level = "local"
        if not isinstance(self.tags, list):
            self.tags = [self.tags]
        if not isinstance(self.dependencies, list):
            self.dependencies = [self.dependencies]
        if not isinstance(self.permissions, dict):
            self.permissions = {}
        # 字段声明统一成字典列表，避免清单里出现非序列化对象。
        self.config_schema = schema_to_dicts(self.config_schema)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PluginManifest":
        """从 ``plugin.json`` 字典构造清单，做严格校验。"""
        if not isinstance(data, dict):
            raise ValueError("plugin.json 顶层必须是对象")
        required = ("id", "name", "version", "kind", "entrypoint")
        missing = [
            key for key in required if not str(data.get(key, "") or "").strip()
        ]
        if missing:
            raise ValueError(f"plugin.json 缺少必填字段: {', '.join(missing)}")
        allowed = {f.name for f in fields(cls)}
        kwargs = {k: v for k, v in data.items() if k in allowed}
        return cls(**kwargs)

    def schema_fields(self) -> List[FieldSchema]:
        """返回规范化后的字段声明列表。"""
        return schema_fields(self.config_schema)

    def to_dict(self) -> Dict[str, Any]:
        """序列化为纯字典（可直接写 ``plugin.json``）。"""
        return asdict(self)


__all__ = [
    "PLUGIN_API_VERSION",
    "PLUGIN_KIND_CONNECTOR",
    "PLUGIN_KIND_INTEGRATION",
    "PLUGIN_KINDS",
    "FIELD_TYPES",
    "TRUST_LEVELS",
    "FIELD_GROUPS",
    "DEFAULT_MASK",
    "PLUGIN_ID_PATTERN",
    "FieldSchema",
    "PluginManifest",
    "schema_fields",
    "schema_to_dicts",
    "validate_config_schema",
    "mask_config_by_schema",
    "secret_keys_from_schema",
]
