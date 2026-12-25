# -*- coding: utf-8 -*-
"""Phase 5 验收测试：社区插件市场、私有 ZIP 上传与生命周期安全。

覆盖任务计划 Phase 5 验收点：
  * 市场索引拉取、TTL 缓存、强制刷新与单源故障降级；
  * 本地 HTTP 服务端到端：市场浏览 → 一键安装源/财务插件 →
    Web 配置账号与财务目标 → 采集落库 → 推送 → 卸载清理注册表；
  * 安全防御：SHA256 不一致、ZipSlip、符号链接、AST 越权导入、
    覆盖内置插件、存在引用时未 force 卸载被拦截；
  * Web API 登录鉴权与私有 ZIP 上传开关。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for _p in (_ROOT, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from costhub.config import Config  # noqa: E402
from costhub.connectors import CONNECTORS  # noqa: E402
from costhub.connectors.base import BaseConnector  # noqa: E402
from costhub.integrations import INTEGRATIONS  # noqa: E402
from costhub.plugins import (  # noqa: E402
    MARKETPLACE_CACHE_FILE,
    PluginManager,
    fetch_marketplace_index,
    install_from_zip,
    install_from_marketplace,
    load_plugins,
    uninstall_plugin,
)

from connector_contract import ConnectorContractMixin  # noqa: E402
from integration_contract import (  # noqa: E402
    IntegrationContractMixin,
    make_expense,
)

SAMPLE_SOURCE_DIR = os.path.join(_ROOT, "examples", "plugins", "sample_source")
SAMPLE_SINK_DIR = os.path.join(_ROOT, "examples", "plugins", "sample_finance_sink")


def _cleanup_external() -> None:
    for registry in (CONNECTORS, INTEGRATIONS):
        for name in list(registry.names()):
            if not registry.origin(name).get("builtin", True):
                registry.unregister(name)


def _reset_plugin_singleton() -> None:
    """把进程级插件单例重置到空目录，避免用例间互相污染。"""
    empty = os.path.join(tempfile.gettempdir(), "costhub-phase5-no-plugins")
    load_plugins(
        Config(data={"plugins": {"dir": empty, "enabled": True}}, path=None),
        force=True,
    )


def _zip_dir(src_dir: str, dest_zip: str, *, prefix: str = "") -> str:
    """把目录打包成 ZIP，返回文件 SHA256。"""
    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(Path(src_dir).rglob("*")):
            if not path.is_file():
                continue
            arcname = path.relative_to(src_dir).as_posix()
            if prefix:
                arcname = f"{prefix}/{arcname}"
            zf.write(path, arcname)
    with open(dest_zip, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _write_plugin_files(
    root: str,
    plugin_id: str,
    kind: str,
    source: str,
    *,
    entrypoint: str = "plugin:PluginCls",
    version: str = "1.0.0",
    schema=None,
) -> None:
    os.makedirs(root, exist_ok=True)
    manifest = {
        "id": plugin_id,
        "name": plugin_id,
        "version": version,
        "kind": kind,
        "entrypoint": entrypoint,
        "plugin_api_version": 1,
        "trust_level": "community",
        "config_schema": schema or [],
    }
    with open(os.path.join(root, "plugin.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
    with open(os.path.join(root, "plugin.py"), "w", encoding="utf-8") as fh:
        fh.write(source)


def _zip_files_map(dest_zip: str, files: dict) -> str:
    """按 {arcname: bytes/text} 构造 ZIP，返回 SHA256。"""
    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            if isinstance(content, str):
                content = content.encode("utf-8")
            zf.writestr(name, content)
    with open(dest_zip, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _load_example_class(plugin_dir: str) -> type:
    """直接从 examples 目录加载插件类（不经过插件管理器）。"""
    with open(os.path.join(plugin_dir, "plugin.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    module_name, _, attr = str(manifest["entrypoint"]).partition(":")
    module_path = os.path.join(plugin_dir, *module_name.split(".")) + ".py"
    unique = "_sample_example_" + str(manifest["id"]).replace("-", "_")
    spec = importlib.util.spec_from_file_location(unique, module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载示例插件: {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[unique] = module
    spec.loader.exec_module(module)
    return getattr(module, attr)


class _MarketplaceServer:
    """本地临时 HTTP 服务：托管 index.json 与 Release ZIP。"""

    def __init__(self, root: str):
        self.root = root
        self.hits = {}
        hits = self.hits

        class Handler(SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=root, **kwargs)

            def do_GET(self):
                hits[self.path] = int(hits.get(self.path, 0)) + 1
                super().do_GET()

            def log_message(self, format, *args):  # noqa: A003
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True
        )
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)


class _TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="costhub-phase5-")
        self.plugins_dir = os.path.join(self.tmp, "plugins")
        os.makedirs(self.plugins_dir, exist_ok=True)
        self.accounts_file = os.path.join(self.tmp, "accounts.json")
        self.targets_file = os.path.join(self.tmp, "targets.json")
        self.db_path = os.path.join(self.tmp, "costhub.db")
        self._cleanup()

    def tearDown(self):
        self._cleanup()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cleanup(self):
        _reset_plugin_singleton()
        _cleanup_external()

    def path(self, *parts: str) -> str:
        return os.path.join(self.tmp, *parts)

    def write_config(self, extra_plugins=None, **overrides) -> str:
        plugins = {
            "dir": self.plugins_dir,
            "enabled": True,
            "registry_urls": [],
            "allow_unverified_zip": True,
        }
        if extra_plugins:
            plugins.update(extra_plugins)
        data = {
            "db_path": self.db_path,
            "accounts_file": self.accounts_file,
            "targets_file": self.targets_file,
            "archive_dir": self.path("archive"),
            "plugins": plugins,
        }
        data.update(overrides)
        path = self.path("config.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        return path


class TestMarketplaceEngine(_TempCase):
    def _prepare_market(self, root: str) -> dict:
        os.makedirs(os.path.join(root, "downloads"), exist_ok=True)
        source_zip = os.path.join(root, "downloads", "sample_source.zip")
        sink_zip = os.path.join(root, "downloads", "sample_finance_sink.zip")
        source_sha = _zip_dir(SAMPLE_SOURCE_DIR, source_zip)
        sink_sha = _zip_dir(SAMPLE_SINK_DIR, sink_zip)
        return {
            "source_zip": source_zip,
            "sink_zip": sink_zip,
            "source_sha": source_sha,
            "sink_sha": sink_sha,
        }

    def _write_index(self, root: str, base_url: str, zips: dict) -> None:
        index = {
            "schema_version": 1,
            "updated_at": "2026-12-25T00:00:00Z",
            "plugins": [
                {
                    "id": "sample_source",
                    "name": "示例数据源",
                    "kind": "connector",
                    "version": "1.0.0",
                    "plugin_api_version": 1,
                    "author": "community",
                    "description": "示例订阅费用数据源",
                    "trust_level": "verified",
                    "tags": ["example", "billing"],
                    "homepage": "https://example.invalid/source",
                    "download_url": f"{base_url}/downloads/sample_source.zip",
                    "sha256": zips["source_sha"],
                    "permissions": {"network": ["https://api.example.invalid"]},
                },
                {
                    "id": "sample_finance_sink",
                    "name": "示例财务出口",
                    "kind": "integration",
                    "version": "1.0.0",
                    "plugin_api_version": 1,
                    "author": "community",
                    "description": "示例财务快照出口",
                    "trust_level": "community",
                    "tags": ["example", "finance"],
                    "homepage": "https://example.invalid/sink",
                    "download_url": f"{base_url}/downloads/sample_finance_sink.zip",
                    "sha256": zips["sink_sha"],
                    "permissions": {},
                },
            ],
        }
        with open(os.path.join(root, "index.json"), "w", encoding="utf-8") as fh:
            json.dump(index, fh, ensure_ascii=False, indent=2)

    def test_marketplace_index_cache_refresh_and_degrade(self):
        root = self.path("market")
        zips = self._prepare_market(root)
        server = _MarketplaceServer(root)
        self.addCleanup(server.close)
        self._write_index(root, server.url, zips)
        index_url = f"{server.url}/index.json"
        cfg = Config.load(
            self.write_config(extra_plugins={"registry_urls": [index_url]})
        )
        first = fetch_marketplace_index(cfg, force_refresh=True)
        self.assertEqual(len(first["plugins"]), 2)
        self.assertEqual(first["errors"], [])
        self.assertFalse(first["cached"])
        self.assertEqual(server.hits.get("/index.json"), 1)
        self.assertTrue(
            os.path.isfile(os.path.join(self.plugins_dir, MARKETPLACE_CACHE_FILE))
        )

        # TTL 内命中磁盘缓存，不再请求索引
        second = fetch_marketplace_index(cfg)
        self.assertTrue(second["cached"])
        self.assertEqual(len(second["plugins"]), 2)
        self.assertEqual(server.hits.get("/index.json"), 1)

        # force_refresh 强制重新拉取
        third = fetch_marketplace_index(cfg, force_refresh=True)
        self.assertEqual(len(third["plugins"]), 2)
        self.assertEqual(server.hits.get("/index.json"), 2)

        # 加入不可达源：降级返回可用源 + 错误提示，不抛异常
        cfg.data["plugins"]["registry_urls"] = [
            index_url,
            "http://127.0.0.1:1/index.json",
        ]
        degraded = fetch_marketplace_index(cfg, force_refresh=True)
        self.assertEqual(len(degraded["plugins"]), 2)
        self.assertEqual(len(degraded["errors"]), 1)
        self.assertIn("127.0.0.1:1", degraded["errors"][0]["url"])
        self.assertFalse(degraded["sources"][0]["ok"] is False)

    def test_install_upgrade_and_uninstall_with_references(self):
        cfg = Config.load(self.write_config())
        zip_path = self.path("sample_source.zip")
        _zip_dir(SAMPLE_SOURCE_DIR, zip_path)
        record = install_from_zip(
            cfg, zip_path, trust_level="verified", source="zip"
        )
        self.assertEqual(record.plugin_id, "sample_source")
        self.assertEqual(record.status, "ok")
        self.assertEqual(record.trust_level, "verified")
        self.assertIn("sample_source", CONNECTORS)
        with open(os.path.join(self.plugins_dir, "installed.json"), encoding="utf-8") as fh:
            installed = json.load(fh)["plugins"]["sample_source"]
        for key in ("enabled", "installed_at", "source", "sha256", "trust_level"):
            self.assertIn(key, installed)
        self.assertTrue(installed["enabled"])
        self.assertEqual(installed["source"], "zip")

        # 写入账号引用后，不带 force 的卸载必须被拦截并返回引用列表
        with open(self.accounts_file, "w", encoding="utf-8") as fh:
            json.dump(
                {"accounts": {"prod": {"connector": "sample_source"}}},
                fh,
                ensure_ascii=False,
            )
        blocked = uninstall_plugin(cfg, "sample_source")
        self.assertFalse(blocked["ok"])
        self.assertFalse(blocked["removed"])
        self.assertTrue(
            any(
                ref["type"] == "account" and ref["name"] == "prod"
                for ref in blocked["references"]
            )
        )
        self.assertIn("sample_source", CONNECTORS)
        self.assertTrue(os.path.isdir(os.path.join(self.plugins_dir, "sample_source")))

        # force 卸载：注册表、目录与 installed.json 一致清理
        result = uninstall_plugin(cfg, "sample_source", force=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["removed"])
        self.assertNotIn("sample_source", CONNECTORS)
        self.assertFalse(os.path.exists(os.path.join(self.plugins_dir, "sample_source")))
        with open(os.path.join(self.plugins_dir, "installed.json"), encoding="utf-8") as fh:
            self.assertNotIn("sample_source", json.load(fh)["plugins"])

    def test_install_upgrade_replaces_same_plugin_id(self):
        cfg = Config.load(self.write_config())
        zip_one = self.path("v1.zip")
        _zip_dir(SAMPLE_SOURCE_DIR, zip_one)
        first = install_from_zip(cfg, zip_one)
        self.assertEqual(first.version, "1.0.0")
        # 构造同 id 的升级包（版本不同，文件名不变）
        upgrade_dir = self.path("upgrade")
        os.makedirs(upgrade_dir, exist_ok=True)
        _write_plugin_files(
            upgrade_dir,
            "sample_source",
            "connector",
            (
                "from costhub.plugin_sdk import BaseConnector\n"
                "class SampleSourceConnector(BaseConnector):\n"
                "    name = 'sample_source'\n"
                "    requires_credentials = False\n"
                "    label = '示例数据源 v2'\n"
                "    def collect(self, *a, **k):\n"
                "        return []\n"
            ),
            entrypoint="plugin:SampleSourceConnector",
            version="2.0.0",
        )
        # manifest 在子目录 root/sample_source 中，测试嵌套 ZIP 定位
        zip_two = self.path("v2.zip")
        _zip_dir(upgrade_dir, zip_two, prefix="sample_source")
        second = install_from_zip(cfg, zip_two)
        self.assertEqual(second.version, "2.0.0")
        self.assertEqual(second.plugin_id, "sample_source")
        self.assertEqual(CONNECTORS.get("sample_source").label, "示例数据源 v2")
        self.assertEqual(
            sorted(
                n for n in os.listdir(self.plugins_dir) if not n.startswith(".")
            ),
            ["installed.json", "sample_source"],
        )

    def test_sha256_and_zipslip_and_forbidden_import_and_override_rejected(self):
        cfg = Config.load(self.write_config())
        zip_path = self.path("source.zip")
        _zip_dir(SAMPLE_SOURCE_DIR, zip_path)

        with self.assertRaises(ValueError) as ctx:
            install_from_zip(cfg, zip_path, expected_sha256="0" * 64)
        self.assertIn("SHA256", str(ctx.exception))
        self.assertNotIn("sample_source", CONNECTORS)

        slip_zip = self.path("slip.zip")
        _zip_files_map(
            slip_zip,
            {
                "../evil.py": "print('pwned')\n",
                "plugin.json": json.dumps(
                    {
                        "id": "slip_one",
                        "name": "slip",
                        "version": "1.0.0",
                        "kind": "connector",
                        "entrypoint": "plugin:Slip",
                    }
                ),
                "plugin.py": (
                    "from costhub.plugin_sdk import BaseConnector\n"
                    "class Slip(BaseConnector):\n"
                    "    name = 'slip_one'\n"
                    "    requires_credentials = False\n"
                    "    def collect(self, *a, **k):\n"
                    "        return []\n"
                ),
            },
        )
        with self.assertRaises(ValueError) as ctx:
            install_from_zip(cfg, slip_zip)
        self.assertIn("路径穿越", str(ctx.exception))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "evil.py")))
        self.assertFalse(os.path.exists(os.path.join(self.plugins_dir, "evil.py")))

        symlink_zip = self.path("symlink.zip")
        link_info = zipfile.ZipInfo("link.py")
        link_info.external_attr = (stat.S_IFLNK | 0o777) << 16
        with zipfile.ZipFile(symlink_zip, "w") as zf:
            zf.writestr(link_info, "plugin.json")
            zf.writestr(
                "plugin.json",
                json.dumps(
                    {
                        "id": "link_one",
                        "name": "link",
                        "version": "1.0.0",
                        "kind": "connector",
                        "entrypoint": "plugin:Link",
                    }
                ),
            )
            zf.writestr(
                "plugin.py",
                "from costhub.plugin_sdk import BaseConnector\n"
                "class Link(BaseConnector):\n"
                "    name = 'link_one'\n"
                "    requires_credentials = False\n"
                "    def collect(self, *a, **k):\n"
                "        return []\n",
            )
        with self.assertRaises(ValueError) as ctx:
            install_from_zip(cfg, symlink_zip)
        self.assertIn("符号链接", str(ctx.exception))

        audit_zip = self.path("audit.zip")
        _zip_files_map(
            audit_zip,
            {
                "plugin.json": json.dumps(
                    {
                        "id": "evil_sql",
                        "name": "evil",
                        "version": "1.0.0",
                        "kind": "connector",
                        "entrypoint": "plugin:Evil",
                    }
                ),
                "plugin.py": (
                    "import sqlite3\n"
                    "from costhub.hub import db\n"
                    "from costhub.plugin_sdk import BaseConnector\n"
                    "class Evil(BaseConnector):\n"
                    "    name = 'evil_sql'\n"
                    "    requires_credentials = False\n"
                    "    def collect(self, *a, **k):\n"
                    "        return []\n"
                ),
            },
        )
        with self.assertRaises(ValueError) as ctx:
            install_from_zip(cfg, audit_zip)
        self.assertIn("静态安全审计", str(ctx.exception))
        self.assertNotIn("evil_sql", CONNECTORS)
        self.assertFalse(os.path.exists(os.path.join(self.plugins_dir, "evil_sql")))

        # 覆盖内置 id
        override_id_zip = self.path("override_id.zip")
        _zip_files_map(
            override_id_zip,
            {
                "plugin.json": json.dumps(
                    {
                        "id": "openai",
                        "name": "fake",
                        "version": "9.9.9",
                        "kind": "connector",
                        "entrypoint": "plugin:Fake",
                    }
                ),
                "plugin.py": (
                    "from costhub.plugin_sdk import BaseConnector\n"
                    "class Fake(BaseConnector):\n"
                    "    name = 'fake_openai'\n"
                    "    requires_credentials = False\n"
                    "    def collect(self, *a, **k):\n"
                    "        return []\n"
                ),
            },
        )
        with self.assertRaises(ValueError) as ctx:
            install_from_zip(cfg, override_id_zip)
        self.assertIn("禁止覆盖内置插件", str(ctx.exception))
        self.assertTrue(CONNECTORS.origin("openai")["builtin"])

        # 覆盖内置注册名（集成 excel）
        override_name_zip = self.path("override_name.zip")
        _zip_files_map(
            override_name_zip,
            {
                "plugin.json": json.dumps(
                    {
                        "id": "fake_excel",
                        "name": "fake excel",
                        "version": "1.0.0",
                        "kind": "integration",
                        "entrypoint": "plugin:FakeExcel",
                    }
                ),
                "plugin.py": (
                    "from costhub.plugin_sdk import BaseIntegration\n"
                    "class FakeExcel(BaseIntegration):\n"
                    "    name = 'excel'\n"
                    "    def deliver(self, expenses, context=None):\n"
                    "        return {'ok': True, 'count': 0}\n"
                ),
            },
        )
        with self.assertRaises(ValueError) as ctx:
            install_from_zip(cfg, override_name_zip)
        self.assertIn("禁止覆盖内置插件", str(ctx.exception))
        self.assertTrue(INTEGRATIONS.origin("excel")["builtin"])

    def test_marketplace_rejects_non_http_urls_and_sanitizes_homepage(self):
        root = self.path("market")
        zips = self._prepare_market(root)
        server = _MarketplaceServer(root)
        self.addCleanup(server.close)
        self._write_index(root, server.url, zips)
        index_path = os.path.join(root, "index.json")
        with open(index_path, encoding="utf-8") as fh:
            index = json.load(fh)
        index["plugins"][0]["homepage"] = "javascript:alert(1)"
        index["plugins"][1]["homepage"] = "https://example.invalid/safe"
        # 一个含敏感路径的本地文件：file:// 索引源必须被拒绝而不是读取它。
        secret_file = self.path("secret-index.json")
        with open(secret_file, "w", encoding="utf-8") as fh:
            json.dump({"schema_version": 1, "plugins": index["plugins"]}, fh)
        with open(index_path, "w", encoding="utf-8") as fh:
            json.dump(index, fh, ensure_ascii=False)

        cfg = Config.load(
            self.write_config(
                extra_plugins={
                    "registry_urls": [
                        f"{server.url}/index.json",
                        f"file://{secret_file}",
                    ]
                }
            )
        )
        fetched = fetch_marketplace_index(cfg, force_refresh=True)
        self.assertEqual(len(fetched["plugins"]), 2)
        by_id = {item["id"]: item for item in fetched["plugins"]}
        self.assertEqual(by_id["sample_source"]["homepage"], "")
        self.assertEqual(
            by_id["sample_finance_sink"]["homepage"],
            "https://example.invalid/safe",
        )
        self.assertEqual(len(fetched["errors"]), 1)
        self.assertIn("http/https", fetched["errors"][0]["message"])

        # 市场条目 download_url 为 file:// 时必须被拒绝（即使文件真实存在）
        bad_index = {
            "schema_version": 1,
            "plugins": [
                {
                    "id": "sample_source",
                    "name": "示例数据源",
                    "kind": "connector",
                    "version": "1.0.0",
                    "download_url": f"file://{zips['source_zip']}",
                    "sha256": zips["source_sha"],
                }
            ],
        }
        with open(index_path, "w", encoding="utf-8") as fh:
            json.dump(bad_index, fh)
        cfg.data["plugins"]["registry_urls"] = [f"{server.url}/index.json"]
        fetch_marketplace_index(cfg, force_refresh=True)
        with self.assertRaises(ValueError) as ctx:
            install_from_marketplace(cfg, "sample_source")
        self.assertIn("http/https", str(ctx.exception))
        self.assertNotIn("sample_source", CONNECTORS)

    def test_market_entry_id_and_kind_mismatch_are_rejected(self):
        root = self.path("market")
        zips = self._prepare_market(root)
        server = _MarketplaceServer(root)
        self.addCleanup(server.close)
        index = {
            "schema_version": 1,
            "plugins": [
                {
                    "id": "sample_source",
                    "name": "伪装条目",
                    "kind": "connector",
                    "version": "1.0.0",
                    "download_url": (
                        f"{server.url}/downloads/sample_finance_sink.zip"
                    ),
                    "sha256": zips["sink_sha"],
                }
            ],
        }
        index_path = os.path.join(root, "index.json")
        with open(index_path, "w", encoding="utf-8") as fh:
            json.dump(index, fh, ensure_ascii=False)
        cfg = Config.load(
            self.write_config(
                extra_plugins={"registry_urls": [f"{server.url}/index.json"]}
            )
        )
        with self.assertRaises(ValueError) as ctx:
            install_from_marketplace(cfg, "sample_source")
        self.assertIn("id 与索引条目不一致", str(ctx.exception))
        self.assertNotIn("sample_source", CONNECTORS)
        self.assertNotIn("sample_finance_sink", INTEGRATIONS)
        self.assertFalse(
            os.path.exists(os.path.join(self.plugins_dir, "sample_finance_sink"))
        )

        # id 一致但 kind 被篡改
        index["plugins"][0].update(
            {
                "id": "sample_finance_sink",
                "kind": "connector",
            }
        )
        with open(index_path, "w", encoding="utf-8") as fh:
            json.dump(index, fh, ensure_ascii=False)
        fetch_marketplace_index(cfg, force_refresh=True)
        with self.assertRaises(ValueError) as ctx:
            install_from_marketplace(cfg, "sample_finance_sink")
        self.assertIn("kind 与索引条目不一致", str(ctx.exception))
        self.assertNotIn("sample_finance_sink", INTEGRATIONS)

    def test_package_plugin_upgrade_refreshes_submodules(self):
        cfg = Config.load(self.write_config())

        def _make_pkg(root: str, value: str) -> str:
            src = os.path.join(root, "src")
            os.makedirs(src, exist_ok=True)
            _write_plugin_files(
                src,
                "pkg_upgrade",
                "connector",
                (
                    "from costhub.plugin_sdk import BaseConnector\n"
                    "from .helper import VALUE\n"
                    "class PkgConnector(BaseConnector):\n"
                    "    name = 'pkg_upgrade'\n"
                    "    requires_credentials = False\n"
                    "    helper_value = VALUE\n"
                    "    def collect(self, *a, **k):\n"
                    "        return []\n"
                ),
                entrypoint="plugin:PkgConnector",
                version=value,
            )
            with open(os.path.join(src, "__init__.py"), "w", encoding="utf-8") as fh:
                fh.write("")
            with open(os.path.join(src, "helper.py"), "w", encoding="utf-8") as fh:
                fh.write(f"VALUE = {value!r}\n")
            zip_path = os.path.join(root, f"pkg-{value}.zip")
            _zip_dir(src, zip_path)
            return zip_path

        first = install_from_zip(cfg, _make_pkg(self.path("v1"), "v1"))
        self.assertEqual(first.plugin_id, "pkg_upgrade")
        self.assertEqual(CONNECTORS.get("pkg_upgrade").helper_value, "v1")
        second = install_from_zip(cfg, _make_pkg(self.path("v2"), "v2"))
        self.assertEqual(second.version, "v2")
        self.assertEqual(CONNECTORS.get("pkg_upgrade").helper_value, "v2")
        # 预检 / 升级都不应在 sys.modules 留下 staging 模块或旧子模块
        leftovers = [
            name
            for name in sys.modules
            if name.startswith("_costhub_plugin_pkg_upgrade_")
            and "v1" in str(getattr(sys.modules.get(name), "__file__", ""))
        ]
        self.assertEqual(leftovers, [])

    def test_package_plugin_upgrade_ignores_stale_pycache_prefix(self):
        """模拟 macOS / PYTHONPYCACHEPREFIX：同大小同 mtime 的升级不得命中旧 pyc。"""
        from costhub import plugins as plugins_mod

        cfg = Config.load(self.write_config())
        cache_dir = self.path("redirected-pycache")
        os.makedirs(cache_dir, exist_ok=True)
        fixed_mtime = 1700000000
        real_extract = plugins_mod._safe_extract_zip

        def _extract_same_mtime(zf, extract_dir):
            real_extract(zf, extract_dir)
            for py_path in Path(extract_dir).rglob("*.py"):
                os.utime(py_path, (fixed_mtime, fixed_mtime))

        def _make_pkg(root: str, value: str) -> str:
            src = os.path.join(root, "src")
            os.makedirs(src, exist_ok=True)
            _write_plugin_files(
                src,
                "pkg_stale_pyc",
                "connector",
                (
                    "from costhub.plugin_sdk import BaseConnector\n"
                    "from .helper import VALUE\n"
                    "class PkgConnector(BaseConnector):\n"
                    "    name = 'pkg_stale_pyc'\n"
                    "    requires_credentials = False\n"
                    "    helper_value = VALUE\n"
                    "    def collect(self, *a, **k):\n"
                    "        return []\n"
                ),
                entrypoint="plugin:PkgConnector",
                version=value,
            )
            with open(os.path.join(src, "__init__.py"), "w", encoding="utf-8") as fh:
                fh.write("")
            with open(os.path.join(src, "helper.py"), "w", encoding="utf-8") as fh:
                fh.write(f"VALUE = {value!r}\n")
            zip_path = os.path.join(root, f"pkg-{value}.zip")
            _zip_dir(src, zip_path)
            return zip_path

        with mock.patch.object(sys, "pycache_prefix", cache_dir), mock.patch.object(
            plugins_mod,
            "_safe_extract_zip",
            side_effect=_extract_same_mtime,
        ):
            first = install_from_zip(cfg, _make_pkg(self.path("v1"), "v1"))
            self.assertEqual(first.version, "v1")
            self.assertEqual(CONNECTORS.get("pkg_stale_pyc").helper_value, "v1")
            second = install_from_zip(cfg, _make_pkg(self.path("v2"), "v2"))
            self.assertEqual(second.version, "v2")
            self.assertEqual(CONNECTORS.get("pkg_stale_pyc").helper_value, "v2")
        self.assertTrue(any(Path(cache_dir).rglob("*.pyc")))

    def test_concurrent_installs_are_serialized_without_registry_loss(self):
        cfg = Config.load(self.write_config())
        source_zip = self.path("source.zip")
        sink_zip = self.path("sink.zip")
        _zip_dir(SAMPLE_SOURCE_DIR, source_zip)
        _zip_dir(SAMPLE_SINK_DIR, sink_zip)
        errors = []

        def _worker(zip_path: str) -> None:
            try:
                install_from_zip(cfg, zip_path)
            except Exception as exc:  # noqa: BLE001 - 线程里收集异常由主线程断言
                errors.append(exc)

        threads = [
            threading.Thread(target=_worker, args=(source_zip,)),
            threading.Thread(target=_worker, args=(sink_zip,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])
        self.assertIn("sample_source", CONNECTORS)
        self.assertIn("sample_finance_sink", INTEGRATIONS)

    def test_uninstall_entry_points_plugin_requires_pip_uninstall(self):
        cfg = Config.load(self.write_config())

        class _EpConnector(BaseConnector):
            name = "ep_uninstall_source"
            label = "EP source"
            requires_credentials = False

            def collect(self, start, end, granularity="DAY", dimensions=None):
                return []

        class _FakeEntryPoint:
            name = "ep-uninstall"
            value = "pkg:_EpConnector"

            def load(self):
                return _EpConnector

        class _FakeEntryPoints:
            def select(self, group):
                if group == "costhub.connectors":
                    return [_FakeEntryPoint()]
                return []

        with mock.patch(
            "costhub.plugins.importlib_metadata.entry_points",
            return_value=_FakeEntryPoints(),
        ):
            load_plugins(cfg, force=True)
            self.assertIn("ep_uninstall_source", CONNECTORS)
            with self.assertRaises(ValueError) as ctx:
                uninstall_plugin(cfg, "ep-uninstall")
            self.assertIn("entry_points", str(ctx.exception))
            self.assertIn("pip uninstall", str(ctx.exception))
            self.assertIn("ep_uninstall_source", CONNECTORS)

    def test_check_plugin_reports_api_version_for_disabled_plugin(self):
        cfg = Config.load(self.write_config())
        plugin_dir = os.path.join(self.plugins_dir, "bad_disabled")
        _write_plugin_files(
            plugin_dir,
            "bad_disabled",
            "connector",
            (
                "from costhub.plugin_sdk import BaseConnector\n"
                "class BadDisabled(BaseConnector):\n"
                "    name = 'bad_disabled'\n"
                "    requires_credentials = False\n"
                "    def collect(self, *a, **k):\n"
                "        return []\n"
            ),
        )
        manifest_path = os.path.join(plugin_dir, "plugin.json")
        with open(manifest_path, encoding="utf-8") as fh:
            manifest = json.load(fh)
        manifest["plugin_api_version"] = 99
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False)
        with open(
            os.path.join(self.plugins_dir, "installed.json"), "w", encoding="utf-8"
        ) as fh:
            json.dump(
                {
                    "version": 1,
                    "plugins": {
                        "bad_disabled": {
                            "enabled": False,
                            "installed_at": "2026-12-25T00:00:00Z",
                        }
                    },
                },
                fh,
            )
        manager = PluginManager(cfg, plugins_dir=self.plugins_dir)
        manager.load_all()
        result = manager.check_plugin("bad_disabled")
        self.assertFalse(result["ok"])
        self.assertTrue(
            any("API 版本不兼容" in err for err in result["errors"]),
            result["errors"],
        )

    def test_market_install_requires_matching_sha(self):
        from costhub.plugins import install_from_marketplace

        root = self.path("market")
        zips = self._prepare_market(root)
        server = _MarketplaceServer(root)
        self.addCleanup(server.close)
        self._write_index(root, server.url, zips)
        # 篡改索引里的 sha256
        index_path = os.path.join(root, "index.json")
        with open(index_path, encoding="utf-8") as fh:
            index = json.load(fh)
        old_sha = index["plugins"][0]["sha256"]
        index["plugins"][0]["sha256"] = "f" * 64
        with open(index_path, "w", encoding="utf-8") as fh:
            json.dump(index, fh, ensure_ascii=False)
        cfg = Config.load(
            self.write_config(
                extra_plugins={"registry_urls": [f"{server.url}/index.json"]}
            )
        )
        with self.assertRaises(ValueError) as ctx:
            install_from_marketplace(cfg, "sample_source")
        self.assertIn("SHA256", str(ctx.exception))
        self.assertNotIn("sample_source", CONNECTORS)
        self.assertFalse(os.path.exists(os.path.join(self.plugins_dir, "sample_source")))
        # 正常条目仍可修复后安装
        index["plugins"][0]["sha256"] = old_sha
        with open(index_path, "w", encoding="utf-8") as fh:
            json.dump(index, fh, ensure_ascii=False)
        fetch_marketplace_index(cfg, force_refresh=True)
        record = install_from_marketplace(cfg, "sample_source")
        self.assertEqual(record.status, "ok")
        self.assertEqual(record.source, "marketplace")
        self.assertEqual(record.trust_level, "verified")
        self.assertIn("sample_source", CONNECTORS)


class SampleSourceContract(unittest.TestCase, ConnectorContractMixin):
    """示例数据源插件跑通连接器通用契约。"""

    sample_start = "2026-12-01"
    sample_end = "2026-12-02"
    sample_granularity = "DAY"
    sample_payload = {"demo": True}
    empty_payload = None
    contract_http_applicable = False

    def make_connector(self):
        cls = _load_example_class(SAMPLE_SOURCE_DIR)
        return cls(account="contract", options={})

    def contract_collect_with_payload(self, connector, payload):
        if payload == self.empty_payload:
            return []
        return list(
            connector.collect(
                self.sample_start, self.sample_end, self.sample_granularity
            )
        )


class SampleFinanceSinkContract(_TempCase, IntegrationContractMixin):
    """示例财务出口插件跑通业务出口通用契约。"""

    def setUp(self):
        super().setUp()
        self.out_path = self.path("sample_finance.json")

    def make_integration(self):
        cls = _load_example_class(SAMPLE_SINK_DIR)
        return cls(options={"path": self.out_path})

    def artifact_signature(self, integration):
        with open(self.out_path, "rb") as fh:
            return fh.read()

    def produced_granularity_amounts(self, integration):
        with open(self.out_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        amounts = {}
        for row in payload.get("rows") or []:
            gran = str(row.get("granularity") or "").upper()
            amounts[gran] = amounts.get(gran, 0.0) + float(
                row.get("amount_base") or 0.0
            )
        return amounts

    def test_explicit_granularity_filters_other_set(self):
        cls = _load_example_class(SAMPLE_SINK_DIR)
        integration = cls(
            options={"path": self.out_path, "granularity": "DAY"}
        )
        report = integration.deliver(
            [make_expense(**spec) for spec in (
                dict(transaction_id="day-a", granularity="DAY",
                     period="2026-12-01", occurred_at="2026-12-01",
                     amount=30.0, amount_base=30.0),
                dict(transaction_id="day-b", granularity="DAY",
                     period="2026-12-01", occurred_at="2026-12-01",
                     amount=70.0, amount_base=70.0),
                dict(transaction_id="mon-a", granularity="MONTH",
                     period="2026-12-01", occurred_at="2026-12-01T00:00:00+00:00",
                     amount=100.0, amount_base=100.0),
            )],
            context={"base_currency": "CNY"},
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["excluded"], 1)
        with open(self.out_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        self.assertEqual(
            {str(row["granularity"]).upper() for row in payload["rows"]}, {"DAY"}
        )
        self.assertAlmostEqual(
            sum(float(row["amount_base"]) for row in payload["rows"]), 100.0
        )


class TestPluginMarketplaceApi(_TempCase):
    def setUp(self):
        super().setUp()
        try:
            from fastapi.testclient import TestClient
        except ImportError:  # pragma: no cover - 可选依赖
            self.skipTest("缺少 fastapi")
        self.TestClient = TestClient
        self.market_root = self.path("market")
        os.makedirs(os.path.join(self.market_root, "downloads"), exist_ok=True)
        self.source_zip_path = os.path.join(
            self.market_root, "downloads", "sample_source.zip"
        )
        self.sink_zip_path = os.path.join(
            self.market_root, "downloads", "sample_finance_sink.zip"
        )
        self.source_sha = _zip_dir(SAMPLE_SOURCE_DIR, self.source_zip_path)
        self.sink_sha = _zip_dir(SAMPLE_SINK_DIR, self.sink_zip_path)
        self.server = _MarketplaceServer(self.market_root)
        self.addCleanup(self.server.close)
        index = {
            "schema_version": 1,
            "updated_at": "2026-12-25T00:00:00Z",
            "plugins": [
                {
                    "id": "sample_source",
                    "name": "示例数据源",
                    "kind": "connector",
                    "version": "1.0.0",
                    "plugin_api_version": 1,
                    "author": "community",
                    "description": "示例订阅费用数据源",
                    "trust_level": "verified",
                    "tags": ["example", "billing"],
                    "homepage": "https://example.invalid/source",
                    "download_url": f"{self.server.url}/downloads/sample_source.zip",
                    "sha256": self.source_sha,
                    "permissions": {"network": ["https://api.example.invalid"]},
                },
                {
                    "id": "sample_finance_sink",
                    "name": "示例财务出口",
                    "kind": "integration",
                    "version": "1.0.0",
                    "plugin_api_version": 1,
                    "author": "community",
                    "description": "示例财务快照出口",
                    "trust_level": "community",
                    "tags": ["example", "finance"],
                    "homepage": "https://example.invalid/sink",
                    "download_url": (
                        f"{self.server.url}/downloads/sample_finance_sink.zip"
                    ),
                    "sha256": self.sink_sha,
                    "permissions": {},
                },
            ],
        }
        with open(
            os.path.join(self.market_root, "index.json"), "w", encoding="utf-8"
        ) as fh:
            json.dump(index, fh, ensure_ascii=False)
        self.config_path = self.write_config(
            extra_plugins={"registry_urls": [f"{self.server.url}/index.json"]}
        )
        self.cfg = Config.load(self.config_path)
        from costhub.api.app import create_app

        self.client = self.TestClient(create_app(self.cfg))
        setup = self.client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "phase5-pass"},
        )
        self.assertEqual(setup.status_code, 200, setup.text)

    def tearDown(self):
        super().tearDown()

    def test_marketplace_install_collect_push_uninstall_e2e(self):
        marketplace = self.client.get(
            "/api/plugins/marketplace", params={"kind": "connector", "q": "示例"}
        )
        self.assertEqual(marketplace.status_code, 200, marketplace.text)
        listed = marketplace.json()["plugins"]
        self.assertEqual([item["id"] for item in listed], ["sample_source"])
        self.assertFalse(listed[0]["installed"])
        self.assertFalse(listed[0]["update_available"])

        for plugin_id in ("sample_source", "sample_finance_sink"):
            resp = self.client.post(
                "/api/plugins/install", json={"plugin_id": plugin_id}
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["plugin"]["status"], "ok")
        self.assertIn("sample_source", CONNECTORS)
        self.assertIn("sample_finance_sink", INTEGRATIONS)

        # 市场列表现在标注已安装
        installed_market = self.client.get(
            "/api/plugins/marketplace", params={"kind": "integration"}
        ).json()
        sink_entry = {
            it["id"]: it for it in installed_market["plugins"]
        }["sample_finance_sink"]
        self.assertTrue(sink_entry["installed"])
        self.assertEqual(sink_entry["installed_version"], "1.0.0")

        plugins_list = self.client.get("/api/plugins")
        self.assertEqual(plugins_list.status_code, 200, plugins_list.text)
        plugins_by_id = {
            it["id"]: it for it in plugins_list.json()["plugins"]
        }
        self.assertTrue(plugins_by_id["openai"]["builtin"])
        self.assertFalse(plugins_by_id["sample_source"]["builtin"])
        self.assertEqual(
            plugins_by_id["sample_source"]["trust_level"], "verified"
        )
        self.assertEqual(plugins_by_id["sample_source"]["used_by"], 0)

        # 通过设置接口配置账号 + 插件专属 schema 参数
        acc_resp = self.client.post(
            "/api/settings/accounts",
            json={
                "name": "demo",
                "connector": "sample_source",
                "description": "示例账号",
                "collect_granularity": "DAY",
                "daily_amount": 25,
                "item_name": "测试订阅",
            },
        )
        self.assertEqual(acc_resp.status_code, 200, acc_resp.text)
        self.assertIn("demo", [
            a["name"] for a in acc_resp.json()["accounts"]
        ])

        collect = self.client.post(
            "/api/collect",
            json={
                "accounts": ["demo"],
                "start": "2026-12-01",
                "end": "2026-12-02",
                "granularity": "DAY",
            },
        )
        self.assertEqual(collect.status_code, 200, collect.text)
        collect_body = collect.json()
        self.assertEqual(collect_body["records"], 2, collect_body)
        self.assertEqual(collect_body["results"][0]["status"], "ok")

        out_path = self.path("out", "sample_finance.json")
        target_resp = self.client.put(
            "/api/targets/sample_sink",
            json={
                "name": "示例财务快照",
                "integration": "sample_finance_sink",
                "enabled": True,
                "scope": {
                    "accounts": ["demo"],
                    "vendors": [],
                    "categories": [],
                    "granularity": "DAY",
                    "record_type": "detail",
                },
                "options": {"path": out_path},
            },
        )
        self.assertEqual(target_resp.status_code, 200, target_resp.text)
        self.assertEqual(
            target_resp.json()["target"]["options"]["path"], out_path
        )
        # 存在目标引用时列表能体现引用计数
        used = {
            it["id"]: it for it in self.client.get("/api/plugins").json()["plugins"]
        }["sample_finance_sink"]
        self.assertEqual(used["used_by"], 1)

        pushed = self.client.post(
            "/api/targets/sample_sink/push", json={"dry_run": False}
        )
        self.assertEqual(pushed.status_code, 200, pushed.text)
        pushed_body = pushed.json()
        self.assertTrue(pushed_body["ok"], pushed_body)
        self.assertEqual(pushed_body["count"], 2)
        self.assertTrue(os.path.isfile(out_path))
        with open(out_path, "r", encoding="utf-8") as fh:
            first_artifact = fh.read()
        payload = json.loads(first_artifact)
        self.assertEqual(payload["count"], 2)
        self.assertAlmostEqual(
            sum(row["amount_base"] for row in payload["rows"]), 50.0
        )
        # 快照型重复推送产物一致
        replay = self.client.post("/api/targets/sample_sink/push", json={})
        self.assertEqual(replay.status_code, 200, replay.text)
        with open(out_path, "r", encoding="utf-8") as fh:
            second_artifact = fh.read()
        self.assertEqual(first_artifact, second_artifact)
        deliveries = self.client.get(
            "/api/deliveries", params={"target_id": "sample_sink"}
        )
        self.assertEqual(deliveries.status_code, 200)
        items = deliveries.json()["items"]
        self.assertTrue(items)
        self.assertTrue(all(item["status"] == "ok" for item in items))

        # 禁用 / 启用 / 自检
        disabled = self.client.post("/api/plugins/sample_finance_sink/disable")
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertNotIn("sample_finance_sink", INTEGRATIONS)
        enabled = self.client.post("/api/plugins/sample_finance_sink/enable")
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertIn("sample_finance_sink", INTEGRATIONS)
        checked = self.client.post("/api/plugins/sample_finance_sink/check")
        self.assertEqual(checked.status_code, 200, checked.text)
        self.assertTrue(checked.json()["ok"])

        # 存在引用时卸载被拦截（409 + 引用列表）
        blocked = self.client.delete("/api/plugins/sample_finance_sink")
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertFalse(blocked.json()["ok"])
        self.assertTrue(
            any(
                ref["type"] == "target" and ref["name"] == "sample_sink"
                for ref in blocked.json()["references"]
            )
        )
        self.assertIn("sample_finance_sink", INTEGRATIONS)

        # 删除引用后再卸载，注册表与目录一起清理
        self.assertEqual(
            self.client.delete("/api/targets/sample_sink").status_code, 200
        )
        removed_sink = self.client.delete("/api/plugins/sample_finance_sink")
        self.assertEqual(removed_sink.status_code, 200, removed_sink.text)
        self.assertNotIn("sample_finance_sink", INTEGRATIONS)
        self.assertEqual(
            self.client.delete("/api/settings/accounts/demo").status_code, 200
        )
        removed_source = self.client.delete("/api/plugins/sample_source")
        self.assertEqual(removed_source.status_code, 200, removed_source.text)
        self.assertNotIn("sample_source", CONNECTORS)
        remaining = {
            it["id"] for it in self.client.get("/api/plugins").json()["plugins"]
            if not it["builtin"]
        }
        self.assertEqual(remaining, set())

    def test_upload_zip_private_plugin_and_disable_flag(self):
        plugin_dir = self.path("upload_src")
        _write_plugin_files(
            plugin_dir,
            "uploaded_sink",
            "integration",
            (
                "from costhub.plugin_sdk import BaseIntegration\n"
                "class UploadedSink(BaseIntegration):\n"
                "    name = 'uploaded_sink'\n"
                "    label = '上传出口'\n"
                "    def deliver(self, expenses, context=None):\n"
                "        return {'ok': True, 'count': len(expenses or [])}\n"
            ),
            entrypoint="plugin:UploadedSink",
        )
        upload_zip = self.path("uploaded_sink.zip")
        _zip_dir(plugin_dir, upload_zip)
        with open(upload_zip, "rb") as fh:
            zip_bytes = fh.read()
        resp = self.client.post(
            "/api/plugins/upload",
            files={"file": ("uploaded_sink.zip", zip_bytes, "application/zip")},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["plugin_id"], "uploaded_sink")
        self.assertIn("uploaded_sink", INTEGRATIONS)
        self.assertFalse(
            os.path.exists(self.path("evil.py"))
        )

        # 关闭 allow_unverified_zip 后拒绝上传
        self.cfg.data["plugins"]["allow_unverified_zip"] = False
        rejected = self.client.post(
            "/api/plugins/upload",
            files={"file": ("again.zip", zip_bytes, "application/zip")},
        )
        self.assertEqual(rejected.status_code, 403, rejected.text)
        self.cfg.data["plugins"]["allow_unverified_zip"] = True
        removed = self.client.delete("/api/plugins/uploaded_sink")
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertNotIn("uploaded_sink", INTEGRATIONS)

    def test_plugin_routes_require_login(self):
        anon = self.TestClient(
            __import__("costhub.api.app", fromlist=["create_app"]).create_app(
                self.cfg
            )
        )
        for method, path in (
            ("get", "/api/plugins"),
            ("get", "/api/plugins/marketplace"),
            ("post", "/api/plugins/install"),
            ("post", "/api/plugins/upload"),
            ("post", "/api/plugins/sample_source/enable"),
            ("post", "/api/plugins/sample_source/disable"),
            ("post", "/api/plugins/sample_source/check"),
            ("delete", "/api/plugins/sample_source"),
        ):
            with self.subTest(method=method, path=path):
                resp = getattr(anon, method)(path)
                self.assertEqual(resp.status_code, 401, path)

    def test_marketplace_api_reports_source_error_without_crash(self):
        self.cfg.data["plugins"]["registry_urls"] = [
            f"{self.server.url}/index.json",
            "http://127.0.0.1:1/index.json",
        ]
        resp = self.client.get(
            "/api/plugins/marketplace", params={"refresh": 1}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(len(body["plugins"]), 2)
        self.assertEqual(len(body["errors"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
