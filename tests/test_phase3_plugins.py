# -*- coding: utf-8 -*-
"""Phase 3 验收测试：双端插件底座、稳定 SDK 与统一 Schema 契约。

覆盖任务计划 Phase 3 验收点：
  * ``PluginManifest`` 与 ``validate_config_schema`` / ``mask_config_by_schema``
    全类型覆盖（secret 掩码保留旧值、空串清空、env_fallback、kv_map）；
  * 临时 ``data/plugins/`` 放入外部 connector / integration 插件：
    加载后注册到 ``CONNECTORS`` / ``INTEGRATIONS``，``disable()`` 后摘除；
  * 坏插件（语法错、覆盖内置 openai、违规 import sqlite3、plugin_api_version=99）
    被隔离为 ``status="error"``，不影响正常插件与主程序；
  * 所有内置 ``integrations`` 跑通 ``IntegrationContractMixin`` 核心断言；
  * 架构边界测试（``test_architecture.py``）单独全量通过。
"""

from __future__ import annotations

import csv
import io
import json
import os
import shutil
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for _p in (_ROOT, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from costhub.config import Config  # noqa: E402
from costhub.connectors import CONNECTORS  # noqa: E402
from costhub.connectors.base import BaseConnector  # noqa: E402
from costhub.core.plugins import (  # noqa: E402
    PLUGIN_API_VERSION,
    FieldSchema,
    PluginManifest,
    mask_config_by_schema,
    secret_keys_from_schema,
    validate_config_schema,
)
from costhub.core.registry import Registry  # noqa: E402
from costhub.integrations import INTEGRATIONS  # noqa: E402
from costhub.integrations.base import BaseIntegration  # noqa: E402
from costhub.integrations.analytics import AnalyticsIntegration  # noqa: E402
from costhub.integrations.api import ApiIntegration  # noqa: E402
from costhub.integrations.enterprise import EnterpriseIntegration  # noqa: E402
from costhub.integrations.excel import ExcelIntegration  # noqa: E402
from costhub.integrations.personal import PersonalIntegration  # noqa: E402
from costhub.plugins import PluginManager, audit_plugin_source  # noqa: E402

from integration_contract import IntegrationContractMixin  # noqa: E402

MASK = "••••••"


# --------------------------------------------------------------------------- #
# 清单与 Schema
# --------------------------------------------------------------------------- #
class TestPluginManifest(unittest.TestCase):
    def _valid(self, **over):
        data = {
            "id": "my-plugin",
            "name": "我的插件",
            "version": "1.0.0",
            "kind": "connector",
            "entrypoint": "plugin:MyConnector",
            "plugin_api_version": 1,
        }
        data.update(over)
        return data

    def test_valid_manifest_roundtrip(self):
        manifest = PluginManifest.from_dict(self._valid())
        self.assertEqual(manifest.id, "my-plugin")
        self.assertEqual(manifest.plugin_api_version, PLUGIN_API_VERSION)
        restored = manifest.to_dict()
        self.assertEqual(restored["kind"], "connector")
        self.assertEqual(restored["entrypoint"], "plugin:MyConnector")

    def test_invalid_id_rejected(self):
        for bad in ("A_bad", "x", "has space", "-leading", "中文"):
            with self.subTest(id=bad):
                with self.assertRaises(ValueError):
                    PluginManifest.from_dict(self._valid(id=bad))

    def test_invalid_kind_rejected(self):
        with self.assertRaises(ValueError):
            PluginManifest.from_dict(self._valid(kind="widget"))

    def test_entrypoint_requires_colon(self):
        with self.assertRaises(ValueError):
            PluginManifest.from_dict(self._valid(entrypoint="plugin.MyConnector"))

    def test_missing_required_field(self):
        data = self._valid()
        del data["name"]
        with self.assertRaises(ValueError):
            PluginManifest.from_dict(data)

    def test_trust_level_defaults_to_local(self):
        manifest = PluginManifest.from_dict(self._valid(trust_level="bogus"))
        self.assertEqual(manifest.trust_level, "local")


class TestConfigSchema(unittest.TestCase):
    def schema(self):
        return [
            {"key": "region", "type": "string", "default": "cn-beijing"},
            {"key": "page_size", "type": "number"},
            {"key": "verbose", "type": "boolean"},
            {"key": "endpoint", "type": "url"},
            {"key": "level", "type": "select", "options": ["a", "b"]},
            {"key": "token", "type": "secret", "env_fallback": True},
            {"key": "mapping", "type": "kv_map"},
            {"key": "columns", "type": "json"},
        ]

    def test_all_types_coerced(self):
        payload = {
            "region": "us-east-1",
            "page_size": "25",
            "verbose": "true",
            "endpoint": "https://example.com/api",
            "level": "b",
            "mapping": '{"a": "b"}',
            "columns": '[{"header": "x"}]',
        }
        out = validate_config_schema(self.schema(), payload)
        self.assertEqual(out["region"], "us-east-1")
        self.assertEqual(out["page_size"], 25)
        self.assertIs(out["verbose"], True)
        self.assertEqual(out["endpoint"], "https://example.com/api")
        self.assertEqual(out["level"], "b")
        self.assertEqual(out["mapping"], {"a": "b"})
        self.assertEqual(out["columns"], [{"header": "x"}])

    def test_default_applied_when_missing(self):
        out = validate_config_schema(self.schema(), {})
        self.assertEqual(out["region"], "cn-beijing")

    def test_invalid_values_raise(self):
        with self.assertRaises(ValueError):
            validate_config_schema(self.schema(), {"page_size": "abc"})
        with self.assertRaises(ValueError):
            validate_config_schema(self.schema(), {"level": "z"})
        with self.assertRaises(ValueError):
            validate_config_schema(self.schema(), {"endpoint": "not-a-url"})
        with self.assertRaises(ValueError):
            validate_config_schema(self.schema(), {"mapping": "[1,2]"})

    def test_required_missing_raises(self):
        schema = [{"key": "url", "type": "url", "required": True}]
        with self.assertRaises(ValueError):
            validate_config_schema(schema, {})

    def test_secret_mask_keeps_old_value(self):
        schema = [{"key": "token", "type": "secret"}]
        out = validate_config_schema(schema, {"token": MASK}, old={"token": "old-secret"})
        self.assertEqual(out["token"], "old-secret")

    def test_secret_none_keeps_old_value(self):
        schema = [{"key": "token", "type": "secret"}]
        out = validate_config_schema(schema, {}, old={"token": "old-secret"})
        self.assertEqual(out["token"], "old-secret")

    def test_secret_empty_clears(self):
        schema = [{"key": "token", "type": "secret", "required": False}]
        out = validate_config_schema(schema, {"token": ""}, old={"token": "old-secret"})
        self.assertEqual(out["token"], "")

    def test_secret_env_fallback(self):
        schema = [{"key": "token", "type": "secret", "env_fallback": True}]
        out = validate_config_schema(schema, {"token_env": "MY_TOKEN_ENV"})
        self.assertEqual(out["token_env"], "MY_TOKEN_ENV")

    def test_secret_required_mask_without_old_raises(self):
        schema = [{"key": "token", "type": "secret", "required": True}]
        with self.assertRaises(ValueError):
            validate_config_schema(schema, {"token": MASK}, old={})

    def test_mask_and_secret_keys(self):
        schema = self.schema()
        masked = mask_config_by_schema(schema, {"token": "real-secret", "region": "x"})
        self.assertEqual(masked["token"], MASK)
        self.assertEqual(masked["region"], "x")
        self.assertEqual(secret_keys_from_schema(schema), {"token"})

    def test_field_schema_rejects_bad_type(self):
        with self.assertRaises(ValueError):
            FieldSchema(key="x", type="nope")

    def test_required_string_empty_rejected(self):
        schema = [{"key": "name", "type": "string", "required": True}]
        with self.assertRaises(ValueError):
            validate_config_schema(schema, {"name": ""})
        with self.assertRaises(ValueError):
            validate_config_schema(schema, {"name": "   "})

    def test_required_secret_empty_with_env_passes(self):
        schema = [
            {"key": "token", "type": "secret", "required": True, "env_fallback": True}
        ]
        # 显式清空明文但提交了环境变量名：合法
        out = validate_config_schema(schema, {"token": "", "token_env": "MY_TOKEN"})
        self.assertEqual(out["token"], "")
        self.assertEqual(out["token_env"], "MY_TOKEN")

    def test_required_secret_empty_without_env_raises(self):
        """必填 secret 传空串且没有环境变量名时必须报错。

        空串等于没配。
        """
        schema = [{"key": "token", "type": "secret", "required": True}]
        with self.assertRaises(ValueError):
            validate_config_schema(schema, {"token": ""})
        with self.assertRaises(ValueError):
            validate_config_schema(schema, {"token": ""}, old={"token": ""})

    def test_secret_env_can_be_cleared_explicitly(self):
        """显式提交空 token_env 应解绑旧环境变量名（切换到明文）。"""
        schema = [{"key": "token", "type": "secret", "env_fallback": True}]
        out = validate_config_schema(
            schema,
            {"token": "plain-secret", "token_env": ""},
            old={"token_env": "OLD_ENV"},
        )
        self.assertNotIn("token_env", out)
        self.assertEqual(out["token"], "plain-secret")

    def test_secret_env_name_preserved_on_update(self):
        schema = [{"key": "token", "type": "secret", "env_fallback": True}]
        out = validate_config_schema(
            schema,
            {"token": MASK},
            old={"token": "old-secret", "token_env": "MY_TOKEN"},
        )
        self.assertEqual(out["token_env"], "MY_TOKEN")

    def test_mapping_default_is_deep_copied(self):
        schema = [{"key": "mapping", "type": "kv_map", "default": {"a": 1}}]
        first = validate_config_schema(schema, {})
        second = validate_config_schema(schema, {})
        first["mapping"]["a"] = 999
        self.assertEqual(second["mapping"], {"a": 1})


# --------------------------------------------------------------------------- #
# 注册表来源追踪
# --------------------------------------------------------------------------- #
class TestRegistryOrigin(unittest.TestCase):
    def test_builtin_and_external_conflict(self):
        reg = Registry("测试")
        reg.register("a", object, builtin=True)
        self.assertTrue(reg.origin("a")["builtin"])
        with self.assertRaises(ValueError):
            reg.register("a", object, builtin=False, plugin_id="p1")
        # allow_override 允许升级式覆盖
        reg.register("a", dict, builtin=False, plugin_id="p1", allow_override=True)
        self.assertFalse(reg.origin("a")["builtin"])
        self.assertEqual(reg.origin("a")["plugin_id"], "p1")

    def test_unregister_by_plugin(self):
        reg = Registry("测试")
        reg.register("a", object, builtin=True)
        reg.register("b", object, builtin=False, plugin_id="p1")
        reg.register("c", object, builtin=False, plugin_id="p1")
        removed = reg.unregister_by_plugin("p1")
        self.assertEqual(sorted(removed), ["b", "c"])
        self.assertIn("a", reg)
        self.assertNotIn("b", reg)
        # 空 plugin_id 不会误删内置项
        self.assertEqual(reg.unregister_by_plugin(""), [])


# --------------------------------------------------------------------------- #
# 插件发现 / 隔离
# --------------------------------------------------------------------------- #
_EXTERNAL_CONNECTOR = """
from costhub.plugin_sdk import BaseConnector, RawRecord

class ExtConnector(BaseConnector):
    name = "ext_source"
    label = "外部数据源"
    vendor = "ext"
    requires_credentials = False

    def collect(self, start, end, granularity="DAY", dimensions=None):
        return [
            RawRecord(
                connector="ext_source", vendor="ext", account=self.account,
                occurred_at="2026-12-01", amount=1.0, currency="CNY",
                granularity="DAY", record_type="detail",
            )
        ]
"""

_EXTERNAL_INTEGRATION = """
from costhub.plugin_sdk import BaseIntegration

class ExtSink(BaseIntegration):
    name = "ext_sink"
    label = "外部财务出口"

    def deliver(self, expenses, context=None):
        return {"ok": True, "count": len(expenses or [])}
"""


class _EPConnector(BaseConnector):
    """entry_points 通道测试用连接器（不通过 @register 自动注册）。"""

    name = "ep_source"
    label = "EP 数据源"
    requires_credentials = False

    def collect(self, start, end, granularity="DAY", dimensions=None):
        return []


class _EPSink(BaseIntegration):
    """entry_points 通道测试用财务出口。"""

    name = "ep_sink"
    label = "EP 财务出口"

    def deliver(self, expenses, context=None):
        return {"ok": True, "count": len(expenses or [])}


class _FakeEntryPoint:
    """模拟 3.9~3.12 各形态的 EntryPoint（value 优先，module/attr 回退）。"""

    def __init__(self, name, value, cls, module="", attr=""):
        self.name = name
        self.value = value
        self.module = module
        self.attr = attr
        self._cls = cls

    def load(self):
        return self._cls


class _FakeEntryPoints:
    def __init__(self, mapping):
        self._mapping = mapping

    def select(self, group):
        return list(self._mapping.get(group, []))


def _write_plugin(plugins_dir, plugin_id, kind, entrypoint, source, api=1, trust="community"):
    pdir = os.path.join(plugins_dir, plugin_id)
    os.makedirs(pdir, exist_ok=True)
    manifest = {
        "id": plugin_id,
        "name": plugin_id,
        "version": "1.0.0",
        "kind": kind,
        "entrypoint": entrypoint,
        "plugin_api_version": api,
        "trust_level": trust,
    }
    with open(os.path.join(pdir, "plugin.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False)
    with open(os.path.join(pdir, "plugin.py"), "w", encoding="utf-8") as fh:
        fh.write(textwrap.dedent(source))


def _cleanup_external():
    """移除注册表里所有外部插件条目，避免用例间互相污染
    （内置项保留）。"""
    for registry in (CONNECTORS, INTEGRATIONS):
        for name in list(registry.names()):
            if not registry.origin(name).get("builtin", True):
                registry.unregister(name)


class TestPluginDiscovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-phase3-")
        self.plugins_dir = os.path.join(self.tmp, "plugins")
        os.makedirs(self.plugins_dir)
        self.cfg = Config.load()
        _cleanup_external()

    def tearDown(self):
        _cleanup_external()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _manager(self):
        return PluginManager(self.cfg, plugins_dir=self.plugins_dir)

    def test_load_external_connector_and_integration(self):
        _write_plugin(self.plugins_dir, "ext_source", "connector", "plugin:ExtConnector",
                      _EXTERNAL_CONNECTOR)
        _write_plugin(self.plugins_dir, "ext_sink", "integration", "plugin:ExtSink",
                      _EXTERNAL_INTEGRATION)
        manager = self._manager()
        items = manager.load_all()
        self.assertIn("ext_source", CONNECTORS)
        self.assertIn("ext_sink", INTEGRATIONS)
        status = {it["id"]: it for it in items if not it["builtin"]}
        self.assertEqual(status["ext_source"]["status"], "ok")
        self.assertEqual(status["ext_sink"]["status"], "ok")

        # disable 后从注册表摘除
        manager.disable("ext_source")
        self.assertNotIn("ext_source", CONNECTORS)
        self.assertIn("ext_sink", INTEGRATIONS)

    def test_disable_writes_state_and_stays_disabled_on_reload(self):
        _write_plugin(self.plugins_dir, "ext_source", "connector", "plugin:ExtConnector",
                      _EXTERNAL_CONNECTOR)
        manager = self._manager()
        manager.load_all()
        manager.disable("ext_source")
        # 新管理器读取 installed.json 后仍是停用状态
        manager2 = self._manager()
        items = manager2.load_all()
        record = [it for it in items if it["id"] == "ext_source" and not it["builtin"]][0]
        self.assertEqual(record["status"], "disabled")
        self.assertNotIn("ext_source", CONNECTORS)

    def test_load_from_entry_points_channel(self):
        fake = _FakeEntryPoints(
            {
                "costhub.connectors": [
                    # 只有 value 的形态（Python 3.9 / 3.10 真实 EntryPoint 即如此）
                    _FakeEntryPoint(
                        "EP-Source", "pkg:_EPConnector", _EPConnector
                    )
                ],
                "costhub.integrations": [
                    _FakeEntryPoint("EP-Sink", "pkg:_EPSink", _EPSink)
                ],
            }
        )
        manager = self._manager()
        with mock.patch(
            "costhub.plugins.importlib_metadata.entry_points", return_value=fake
        ):
            items = manager.load_all()
        self.assertIn("ep_source", CONNECTORS)
        self.assertIn("ep_sink", INTEGRATIONS)
        records = {it["id"]: it for it in items if not it["builtin"]}
        self.assertEqual(records["ep-source"]["status"], "ok")
        self.assertEqual(records["ep-sink"]["status"], "ok")
        # 禁用按规范化的 plugin_id 精确摘除
        manager.disable("ep-source")
        self.assertNotIn("ep_source", CONNECTORS)

    def test_bad_plugins_are_isolated(self):
        good = "from costhub.plugin_sdk import BaseConnector\n" \
               "class X(BaseConnector):\n" \
               "    name = 'good_one'\n" \
               "    def collect(self, *a, **k):\n        return []\n"
        _write_plugin(self.plugins_dir, "good_one", "connector", "plugin:X", good)
        _write_plugin(self.plugins_dir, "bad_syntax", "connector", "plugin:X",
                      "def oops(:\n    pass\n")
        _write_plugin(self.plugins_dir, "bad_override", "connector", "plugin:X",
                      "from costhub.plugin_sdk import BaseConnector\n"
                      "class X(BaseConnector):\n    name = 'openai'\n"
                      "    def collect(self, *a, **k):\n        return []\n")
        _write_plugin(self.plugins_dir, "bad_sql", "connector", "plugin:X",
                      "import sqlite3\n"
                      "from costhub.plugin_sdk import BaseConnector\n"
                      "class X(BaseConnector):\n    name = 'bad_sql'\n"
                      "    def collect(self, *a, **k):\n        return []\n")
        _write_plugin(self.plugins_dir, "bad_api", "connector", "plugin:X",
                      "from costhub.plugin_sdk import BaseConnector\n"
                      "class X(BaseConnector):\n    name = 'bad_api'\n"
                      "    def collect(self, *a, **k):\n        return []\n", api=99)

        manager = self._manager()
        items = {it["id"]: it for it in manager.load_all() if not it["builtin"]}
        for bad in ("bad_syntax", "bad_override", "bad_sql", "bad_api"):
            with self.subTest(plugin=bad):
                self.assertEqual(items[bad]["status"], "error")
                self.assertTrue(items[bad]["error"])
        self.assertEqual(items["good_one"]["status"], "ok")
        self.assertIn("good_one", CONNECTORS)
        # 内置 openai 未被覆盖
        self.assertTrue(CONNECTORS.origin("openai")["builtin"])

    def test_manifest_schema_synced_to_class(self):
        _write_plugin(
            self.plugins_dir,
            "with_schema",
            "connector",
            "plugin:X",
            "from costhub.plugin_sdk import BaseConnector\n"
            "class X(BaseConnector):\n"
            "    name = 'with_schema'\n"
            "    def collect(self, *a, **k):\n        return []\n",
        )
        # 在清单里声明 config_schema 与 description
        manifest_path = os.path.join(self.plugins_dir, "with_schema", "plugin.json")
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        manifest["config_schema"] = [
            {"key": "region", "label": "地域", "type": "string", "default": "x"}
        ]
        manifest["description"] = "清单描述"
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False)

        manager = self._manager()
        manager.load_all()
        meta = CONNECTORS.get("with_schema").metadata()
        self.assertEqual(meta["description"], "清单描述")
        self.assertEqual(meta["config_schema"][0]["key"], "region")

    def test_plugin_id_conflicts_are_rejected(self):
        # 外部插件 id 写成内置名
        _write_plugin(self.plugins_dir, "openai", "connector", "plugin:X",
                      "from costhub.plugin_sdk import BaseConnector\n"
                      "class X(BaseConnector):\n    name = 'fake_openai'\n"
                      "    def collect(self, *a, **k):\n        return []\n")
        # 目录名与另一个已加载插件的 manifest.id 相同
        _write_plugin(self.plugins_dir, "dup_a", "connector", "plugin:X",
                      "from costhub.plugin_sdk import BaseConnector\n"
                      "class X(BaseConnector):\n    name = 'dup_one'\n"
                      "    def collect(self, *a, **k):\n        return []\n")
        _write_plugin(self.plugins_dir, "dup_b", "connector", "plugin:X",
                      "from costhub.plugin_sdk import BaseConnector\n"
                      "class X(BaseConnector):\n    name = 'dup_two'\n"
                      "    def collect(self, *a, **k):\n        return []\n")
        # dup_b 目录里的 manifest.id 改成 dup_a
        dup_path = os.path.join(self.plugins_dir, "dup_b", "plugin.json")
        with open(dup_path, "r", encoding="utf-8") as fh:
            dup_manifest = json.load(fh)
        dup_manifest["id"] = "dup_a"
        with open(dup_path, "w", encoding="utf-8") as fh:
            json.dump(dup_manifest, fh, ensure_ascii=False)

        manager = self._manager()
        items = {it["id"]: it for it in manager.load_all() if not it["builtin"]}
        self.assertEqual(items["openai"]["status"], "error")
        self.assertIn("与内置插件冲突", items["openai"]["error"])
        # 先加载的 dup_a 正常；后加载的 dup_b（id 撞车）以目录名登记为 error
        self.assertEqual(items["dup_a"]["status"], "ok")
        self.assertEqual(items["dup_b"]["status"], "error")
        self.assertIn("插件 id 重复", items["dup_b"]["error"])

    def test_entrypoint_traversal_is_rejected(self):
        evil = os.path.join(self.tmp, "evil.py")
        with open(evil, "w", encoding="utf-8") as fh:
            fh.write("import sqlite3\n")
        for entrypoint in (
            f"{evil}:X",                      # 绝对路径（. -> /）
            "../../evil:X",                   # 相对穿越
            "....//evil:X",                   # 点号变形穿越
            "plugin:X-Y",                     # 属性名非法
            "plugin..evil:X",                 # 空段
        ):
            with self.subTest(entrypoint=entrypoint):
                _write_plugin(self.plugins_dir, "evil_one", "connector",
                              entrypoint,
                              "from costhub.plugin_sdk import BaseConnector\n"
                              "class X(BaseConnector):\n    name = 'evil_one'\n"
                              "    def collect(self, *a, **k):\n        return []\n")
                manager = self._manager()
                items = {it["id"]: it for it in manager.load_all()
                         if not it["builtin"]}
                record = items.get("evil_one")
                self.assertIsNotNone(record)
                self.assertEqual(record["status"], "error")

    def test_dir_sha256_ignores_pycache(self):
        _write_plugin(self.plugins_dir, "stable_one", "connector", "plugin:X",
                      "from costhub.plugin_sdk import BaseConnector\n"
                      "class X(BaseConnector):\n    name = 'stable_one'\n"
                      "    def collect(self, *a, **k):\n        return []\n")
        pdir = os.path.join(self.plugins_dir, "stable_one")
        os.makedirs(os.path.join(pdir, "__pycache__"), exist_ok=True)
        with open(os.path.join(pdir, "__pycache__", "plugin.cpython-311.pyc"),
                  "wb") as fh:
            fh.write(b"stale-bytecode")
        manager = self._manager()
        manager.load_all()
        first = manager.get_record("stable_one").sha256
        # 再写一个新的 .pyc 也不影响摘要
        with open(os.path.join(pdir, "__pycache__", "plugin.cpython-312.pyc"),
                  "wb") as fh:
            fh.write(b"more-bytecode")
        manager2 = self._manager()
        manager2.load_all()
        second = manager2.get_record("stable_one").sha256
        self.assertEqual(first, second)

    def test_audit_plugin_source_flags_forbidden_imports(self):
        pdir = os.path.join(self.plugins_dir, "audit_me")
        os.makedirs(pdir)
        with open(os.path.join(pdir, "evil.py"), "w", encoding="utf-8") as fh:
            fh.write("import sqlite3\nfrom costhub.hub import db\n")
        errors = audit_plugin_source(pdir)
        self.assertTrue(any("sqlite3" in e for e in errors))
        self.assertTrue(any("costhub.hub" in e for e in errors))

    def test_package_style_plugin_with_relative_imports(self):
        """多文件插件包（含 __init__.py / 相对导入）可正常加载。"""
        pdir = os.path.join(self.plugins_dir, "pkg_src")
        os.makedirs(pdir)
        manifest = {
            "id": "pkg_src", "name": "pkg", "version": "1.0.0",
            "kind": "connector", "entrypoint": "plugin:PkgConnector",
            "plugin_api_version": 1,
        }
        with open(os.path.join(pdir, "plugin.json"), "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False)
        with open(os.path.join(pdir, "__init__.py"), "w", encoding="utf-8") as fh:
            fh.write("")
        with open(os.path.join(pdir, "helper.py"), "w", encoding="utf-8") as fh:
            fh.write("NAME = 'pkg_src'\n")
        with open(os.path.join(pdir, "plugin.py"), "w", encoding="utf-8") as fh:
            fh.write(textwrap.dedent(
                """
                from costhub.plugin_sdk import BaseConnector
                from .helper import NAME

                class PkgConnector(BaseConnector):
                    name = NAME
                    requires_credentials = False

                    def collect(self, *a, **k):
                        return []
                """
            ))

        manager = self._manager()
        items = {it["id"]: it for it in manager.load_all() if not it["builtin"]}
        self.assertEqual(items["pkg_src"]["status"], "ok", items["pkg_src"]["error"])
        self.assertIn("pkg_src", CONNECTORS)

    def test_package_entrypoint_executes_init_once(self):
        """``entrypoint="mypkg:Cls"``（入口就是包本身）不得重复执行 __init__.py。"""
        pdir = os.path.join(self.plugins_dir, "pkg_root")
        os.makedirs(os.path.join(pdir, "mypkg"))
        manifest = {
            "id": "pkg_root", "name": "pkg_root", "version": "1.0.0",
            "kind": "connector", "entrypoint": "mypkg:PkgRootConnector",
            "plugin_api_version": 1,
        }
        with open(os.path.join(pdir, "plugin.json"), "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False)
        with open(os.path.join(pdir, "mypkg", "helper.py"), "w", encoding="utf-8") as fh:
            fh.write("NAME = 'pkg_root_src'\n")
        with open(os.path.join(pdir, "mypkg", "__init__.py"), "w", encoding="utf-8") as fh:
            fh.write(textwrap.dedent(
                """
                import os

                from costhub.plugin_sdk import BaseConnector

                from .helper import NAME

                with open(os.path.join(os.path.dirname(__file__), "exec.log"),
                          "a", encoding="utf-8") as _fh:
                    _fh.write("x\\n")

                class PkgRootConnector(BaseConnector):
                    name = NAME
                    requires_credentials = False

                    def collect(self, *a, **k):
                        return []
                """
            ))

        manager = self._manager()
        items = {it["id"]: it for it in manager.load_all() if not it["builtin"]}
        self.assertEqual(items["pkg_root"]["status"], "ok", items["pkg_root"]["error"])
        self.assertIn("pkg_root_src", CONNECTORS)
        with open(
            os.path.join(pdir, "mypkg", "exec.log"), "r", encoding="utf-8"
        ) as fh:
            self.assertEqual(fh.read(), "x\n", "包入口 __init__.py 被重复执行")

    def test_entry_point_conflict_does_not_override_dir_plugin(self):
        """目录插件与 entry_points 插件同 id 时，已成功记录不得被覆盖。"""
        _write_plugin(
            self.plugins_dir, "dup_dir", "connector", "plugin:DirConnector",
            "from costhub.plugin_sdk import BaseConnector\n"
            "class DirConnector(BaseConnector):\n    name = 'dup_src'\n"
            "    requires_credentials = False\n"
            "    def collect(self, *a, **k):\n        return []\n",
        )
        dup_manifest = os.path.join(self.plugins_dir, "dup_dir", "plugin.json")
        with open(dup_manifest, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        data["id"] = "dupplug"
        with open(dup_manifest, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)

        class _EpDupConnector(BaseConnector):
            name = "dup_src_ep"
            requires_credentials = False

            def collect(self, *a, **k):
                return []

        fake = _FakeEntryPoints(
            {
                "costhub.connectors": [
                    _FakeEntryPoint(
                        "DupPlug", "pkg:_EpDupConnector", _EpDupConnector
                    )
                ]
            }
        )
        manager = self._manager()
        with mock.patch(
            "costhub.plugins.importlib_metadata.entry_points", return_value=fake
        ):
            items = {it["id"]: it for it in manager.load_all() if not it["builtin"]}

        self.assertEqual(items["dupplug"]["status"], "ok", items["dupplug"]["error"])
        self.assertEqual(items["dupplug"]["source"], "local")
        conflict_key = "entry_points:dupplug"
        self.assertIn(conflict_key, items)
        self.assertEqual(items[conflict_key]["status"], "error")
        self.assertIn("插件 id 重复", items[conflict_key]["error"])
        # 目录插件仍注册在注册表里，状态与注册表一致。
        self.assertIn("dup_src", CONNECTORS)
        self.assertNotIn("dup_src_ep", CONNECTORS)

    def test_check_plugin_reports_ok(self):
        _write_plugin(self.plugins_dir, "ext_sink", "integration", "plugin:ExtSink",
                      _EXTERNAL_INTEGRATION)
        manager = self._manager()
        manager.load_all()
        result = manager.check_plugin("ext_sink")
        self.assertTrue(result["ok"])
        self.assertEqual(result["errors"], [])

    def test_load_plugins_force_reloads_without_conflicts(self):
        from costhub.plugins import load_plugins

        _write_plugin(self.plugins_dir, "ext_sink", "integration", "plugin:ExtSink",
                      _EXTERNAL_INTEGRATION)
        cfg = Config(data=dict(self.cfg.data), path=None)
        cfg.data["plugins"] = {"dir": self.plugins_dir, "enabled": True}
        try:
            first = load_plugins(cfg, force=True)
            self.assertIn("ext_sink", INTEGRATIONS)
            # force 重新加载：旧外部项先摘除再注册，不应全部报错
            second = load_plugins(cfg, force=True)
            self.assertIs(first, second)
            statuses = [
                it["status"] for it in second.list_plugins()
                if it["id"] == "ext_sink" and not it["builtin"]
            ]
            self.assertEqual(statuses, ["ok"])
        finally:
            # 还原进程级单例（卸载外部插件）
            load_plugins(Config.load(), force=True)

    def test_load_plugins_reuses_manager_on_same_signature(self):
        from costhub.plugins import load_plugins

        cfg = Config(data=dict(self.cfg.data), path=None)
        cfg.data["plugins"] = {"dir": self.plugins_dir, "enabled": True}
        try:
            first = load_plugins(cfg)
            second = load_plugins(cfg)
            self.assertIs(first, second)
        finally:
            load_plugins(Config.load(), force=True)


# --------------------------------------------------------------------------- #
# 内置业务出口契约
# --------------------------------------------------------------------------- #
def _read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


class _TempIntegrationCase(unittest.TestCase):
    """带临时目录的出口契约基类。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-contract-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.tmp, name)

    def dir_signature(self, exclude=(".state.json", ".tmp")):
        parts = []
        for name in sorted(os.listdir(self.tmp)):
            if any(name.endswith(suffix) for suffix in exclude):
                continue
            full = os.path.join(self.tmp, name)
            if os.path.isfile(full):
                parts.append((name, _read_bytes(full)))
        return parts


class PersonalIntegrationContract(_TempIntegrationCase, IntegrationContractMixin):
    def make_integration(self):
        return PersonalIntegration(options={
            "path": self.path("personal.csv"),
            "journal_path": self.path("personal.txt"),
        })

    def artifact_signature(self, integration):
        return self.dir_signature()

    def produced_granularity_amounts(self, integration):
        amounts = {}
        with open(self.path("personal.csv"), "r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                gran = (row.get("粒度") or "").upper()
                value = float(row.get("折算金额") or 0)
                amounts[gran] = amounts.get(gran, 0.0) + value
        return amounts


class EnterpriseIntegrationContract(_TempIntegrationCase, IntegrationContractMixin):
    def make_integration(self):
        return EnterpriseIntegration(options={
            "path": self.path("enterprise.csv"),
            "journal_path": self.path("enterprise.json"),
        })

    def artifact_signature(self, integration):
        # 状态文件用 JSON 落盘，重载后字典键顺序会变；比对时归一化。
        parts = []
        for name in sorted(os.listdir(self.tmp)):
            if name.endswith(".state.json") or name.endswith(".tmp"):
                continue
            full = os.path.join(self.tmp, name)
            if not os.path.isfile(full):
                continue
            if name.endswith(".json"):
                with open(full, "r", encoding="utf-8") as fh:
                    canonical = json.dumps(
                        json.load(fh), ensure_ascii=False, sort_keys=True
                    )
                    parts.append((name, canonical))
            else:
                parts.append((name, _read_bytes(full)))
        return parts

    def produced_granularity_amounts(self, integration):
        amounts = {}
        with open(self.path("enterprise.csv"), "r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                gran = (row.get("粒度") or "").upper()
                value = float(row.get("本位币金额") or 0)
                amounts[gran] = amounts.get(gran, 0.0) + value
        return amounts


class ExcelIntegrationContract(_TempIntegrationCase, IntegrationContractMixin):
    def setUp(self):
        super().setUp()
        # 强制 CSV 回退，便于解析产物做粒度断言（不依赖 openpyxl 是否安装）
        self._patcher = mock.patch("costhub.integrations.excel.has_openpyxl", return_value=False)
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        super().tearDown()

    def make_integration(self):
        return ExcelIntegration(options={"path": self.path("excel.xlsx")})

    def artifact_signature(self, integration):
        return self.dir_signature(exclude=(".state.json", ".tmp"))

    def produced_granularity_amounts(self, integration):
        amounts = {}
        with open(self.path("excel.csv"), "r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                gran = (row.get("granularity") or "").upper()
                amounts[gran] = amounts.get(gran, 0.0) + float(row.get("amount_base") or 0)
        return amounts


class AnalyticsIntegrationContract(_TempIntegrationCase, IntegrationContractMixin):
    def make_integration(self):
        return AnalyticsIntegration(options={
            "path": self.path("analytics.json"),
            "markdown_path": self.path("analytics.md"),
        })

    def artifact_signature(self, integration):
        with open(self.path("analytics.json"), "r", encoding="utf-8") as fh:
            return json.dumps(json.load(fh), ensure_ascii=False, sort_keys=True)

    def produced_granularity_amounts(self, integration):
        with open(self.path("analytics.json"), "r", encoding="utf-8") as fh:
            report = json.load(fh)
        return {
            (row.get("granularity") or "").upper(): float(row.get("amount_base") or 0)
            for row in report.get("by_granularity") or []
        }


class ApiIntegrationContract(_TempIntegrationCase, IntegrationContractMixin):
    def setUp(self):
        super().setUp()
        self.payloads = []

        def _fake(url, payload, headers=None, method="POST", timeout=30.0, context=""):
            self.payloads.append(payload)
            return (200, "{}")

        self._patcher = mock.patch(
            "costhub.integrations.api.http_post_json", side_effect=_fake
        )
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        super().tearDown()

    def make_integration(self):
        return ApiIntegration(options={"url": "https://example.com/hook"})

    def contract_deliver(self, integration, expenses):
        self.payloads = []
        return integration.deliver(expenses, context=self.contract_context())

    def artifact_signature(self, integration):
        return tuple(p.get("idempotency_key") for p in self.payloads)

    def produced_granularity_amounts(self, integration):
        amounts = {}
        for payload in self.payloads:
            fallback = (payload.get("granularity") or "").upper()
            for item in payload.get("items") or []:
                gran = (item.get("granularity") or fallback or "DAY").upper()
                amounts[gran] = amounts.get(gran, 0.0) + float(item.get("amount_base") or 0)
        return amounts


def _reset_plugin_singleton():
    """把进程级插件单例重置为空目录，避免用例间互相污染。

    刻意不使用 ``Config.load()``：那会读取仓库根的 ``config.json``
    （可能含真实凭证），测试禁止依赖本地配置。
    """
    from costhub.plugins import load_plugins

    empty = os.path.join(tempfile.gettempdir(), "costhub-phase3-no-plugins")
    load_plugins(
        Config(data={"plugins": {"dir": empty, "enabled": True}}, path=None),
        force=True,
    )


class TestCliPluginsCommands(unittest.TestCase):
    """CLI ``plugins list|enable|disable|check`` 端到端子命令。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-phase3-cli-")
        self.plugins_dir = os.path.join(self.tmp, "plugins")
        os.makedirs(self.plugins_dir)
        _cleanup_external()
        _write_plugin(
            self.plugins_dir, "cli_ext", "connector", "plugin:ExtConnector",
            _EXTERNAL_CONNECTOR,
        )
        # 写真实配置：CLI 启动时按它加载插件，避免回落到仓库根配置。
        self.config_path = os.path.join(self.tmp, "config.json")
        with open(self.config_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "db_path": os.path.join(self.tmp, "cli.db"),
                    "archive_dir": os.path.join(self.tmp, "archive"),
                    "accounts_file": os.path.join(self.tmp, "accounts.json"),
                    "plugins": {"dir": self.plugins_dir, "enabled": True},
                },
                fh,
                ensure_ascii=False,
            )

    def tearDown(self):
        _reset_plugin_singleton()
        _cleanup_external()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, *cli_args):
        from costhub import cli

        argv = ["--config", self.config_path, *cli_args]
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", buf_out), mock.patch("sys.stderr", buf_err):
            code = cli.main(argv)
        return code, buf_out.getvalue(), buf_err.getvalue()

    def _plugins_by_id(self):
        code, out, err = self._run("plugins", "list", "--json")
        self.assertEqual(code, 0, err)
        return {item["id"]: item for item in json.loads(out)}

    def test_list_check_disable_enable_roundtrip(self):
        items = self._plugins_by_id()
        self.assertIn("openai", items)
        self.assertTrue(items["openai"]["builtin"])
        self.assertEqual(items["cli_ext"]["status"], "ok")
        self.assertTrue(items["cli_ext"]["enabled"])
        self.assertIn("ext_source", items["cli_ext"]["registered"])

        code, out, err = self._run("plugins", "check", "cli_ext")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["ok"])

        code, _out, err = self._run("plugins", "disable", "cli_ext")
        self.assertEqual(code, 0, err)
        self.assertNotIn("ext_source", CONNECTORS)
        items = self._plugins_by_id()
        self.assertEqual(items["cli_ext"]["status"], "disabled")
        self.assertFalse(items["cli_ext"]["enabled"])

        code, _out, err = self._run("plugins", "enable", "cli_ext")
        self.assertEqual(code, 0, err)
        self.assertIn("ext_source", CONNECTORS)
        items = self._plugins_by_id()
        self.assertEqual(items["cli_ext"]["status"], "ok")
        self.assertTrue(items["cli_ext"]["enabled"])

    def test_check_missing_plugin_exits_nonzero(self):
        code, out, _err = self._run("plugins", "check", "does_not_exist")
        self.assertEqual(code, 1)
        self.assertIn("插件不存在", out)


class TestApiMetaExposesConfigSchema(unittest.TestCase):
    """``/api/meta`` 透出连接器与业务出口的 config_schema（需登录）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-phase3-meta-")
        try:
            from fastapi.testclient import TestClient
        except ImportError:  # pragma: no cover - 可选依赖
            shutil.rmtree(self.tmp, ignore_errors=True)
            self.skipTest("缺少 fastapi")
        from costhub.api.app import create_app

        self.config_path = os.path.join(self.tmp, "config.json")
        with open(self.config_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "db_path": os.path.join(self.tmp, "meta.db"),
                    "archive_dir": os.path.join(self.tmp, "archive"),
                    "accounts_file": os.path.join(self.tmp, "accounts.json"),
                    "plugins": {
                        "dir": os.path.join(self.tmp, "plugins"),
                        "enabled": True,
                    },
                },
                fh,
                ensure_ascii=False,
            )
        cfg = Config.load(self.config_path)
        self.client = TestClient(create_app(cfg))
        # /api/meta 受登录鉴权保护：先初始化管理员，让会话 Cookie 生效。
        setup = self.client.post(
            "/api/auth/setup",
            json={
                "username": "admin",
                "password": "admin-pass-for-test",
            },
        )
        self.assertEqual(setup.status_code, 200, setup.text)
        self.assertTrue(setup.json()["ok"])

    def tearDown(self):
        _reset_plugin_singleton()
        _cleanup_external()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_meta_contains_schema_fields(self):
        resp = self.client.get("/api/meta")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        connectors = {c["name"]: c for c in body["connectors"]}
        self.assertIn("config_schema", connectors["openai"])
        self.assertIn("plugin_api_version", connectors["openai"])
        self.assertTrue(connectors["openai"]["config_schema"])
        integrations = {i["name"]: i for i in body["integrations"]}
        self.assertIn("config_schema", integrations["api"])
        schema_keys = {f["key"] for f in integrations["api"]["config_schema"]}
        self.assertIn("url", schema_keys)
        self.assertIn("token", schema_keys)


if __name__ == "__main__":
    unittest.main()
