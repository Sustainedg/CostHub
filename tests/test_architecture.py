"""检查 CostHub 的静态导入边界，无需加载插件或读取配置。"""
import ast
import unittest
from importlib.util import resolve_name
from pathlib import Path


PACKAGE = Path(__file__).resolve().parents[1] / "costhub"
ENTRY_DEPS = {
    "core",
    "accounts",
    "config",
    "connectors",
    "hub",
    "integrations",
    "plugins",
    "targets",
}
# 同包内部可以互相引用。跨包例外精确到文件。
ALLOWED = {
    "__init__": set(),
    "__main__": {"cli"},
    "accounts": {"core", "connectors"},  # 账号模块只委托连接器解析凭证
    "config": set(),
    "core": set(),
    "connectors": {"core"},
    "normalization": {"core"},
    "hub": {"core"},
    "integrations": {"core"},
    "plugin_sdk": {"core", "connectors", "integrations"},
    "plugins": {"core", "config", "connectors", "integrations"},
    "targets": {"core", "integrations"},
    "api": ENTRY_DEPS | {"jobs"},
    "cli": ENTRY_DEPS | {"jobs"},
    "jobs": ENTRY_DEPS,
}
EXTRA = {
    "hub/service.py": {"connectors", "normalization"},
    "hub/db.py": {"normalization"},  # 旧账迁移复用汇率换算
}


def imports(source, path):
    package = ".".join(("costhub", *path.parent.parts))
    for node in ast.walk(ast.parse(source, filename=str(path))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            if module == "costhub":
                # 包括 from .. import hub as h 等没有 module 的写法。
                for alias in node.names:
                    yield node.lineno, f"costhub.{alias.name}"
            else:
                yield node.lineno, module


def violations(path, source):
    layer = Path(path.parts[0]).stem
    if layer not in ALLOWED:
        yield f"{path} 未声明模块归属"
        return
    allowed = ALLOWED[layer] | {layer} | EXTRA.get(path.as_posix(), set())
    for line, module in imports(source, path):
        root, _, child = module.partition(".")
        if root == "costhub":
            forbidden = child.split(".")[0] not in allowed
        else:
            forbidden = root in {"sqlite3", "_sqlite3"} and layer != "hub"
        if forbidden:
            yield f"{path}:{line} 禁止导入 {module}"


class TestArchitecture(unittest.TestCase):
    def test_package_boundaries(self):
        paths = sorted(PACKAGE.rglob("*.py"))
        self.assertTrue(paths)
        errors = [
            error
            for path in paths
            for error in violations(path.relative_to(PACKAGE), path.read_text(encoding="utf-8-sig"))
        ]
        self.assertFalse(errors, "\n".join(errors))

    def test_forbidden_import_forms(self):
        for path, source in [
            ("core/models.py", "from costhub import hub as h"),
            ("connectors/x.py", "import os, costhub.normalization"),
            ("normalization/x.py", "from ..connectors.base import BaseConnector"),
            ("hub/query.py", "from .. import connectors"),
            ("hub/service.py", "from ..integrations import create_integration"),
            ("integrations/sub/x.py", "def send():\n    from ... import hub as h"),
            ("api/app.py", "from sqlite3.dbapi2 import connect"),
            ("cli.py", "import costhub.normalization as n"),
            ("plugins.py", "from .hub import db"),
            ("plugins.py", "import sqlite3"),
            ("plugin_sdk.py", "from .hub import ExpenseHub"),
        ]:
            with self.subTest(path=path, source=source):
                self.assertTrue(list(violations(Path(path), source)))
