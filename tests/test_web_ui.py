# -*- coding: utf-8 -*-
"""前端静态资源回归：方案 A「清爽 SaaS 工作台」壳与模块引用。

前端保持零构建：所有资源来自 ``costhub/web/static/``，不引用外链脚本或样式。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "costhub" / "web" / "static"

VIEWS = (
    "overview", "records", "reconcile", "archives",
    "targets", "deliveries", "plugins", "settings",
)
ASSETS = (
    "/static/styles.css",
    "/static/vendor/echarts.min.js",
    "/static/js/core.js",
    "/static/js/charts.js",
    "/static/js/settings.js",
    "/static/js/dashboard.js",
    "/static/js/plugins.js",
    "/static/app.js",
)


class TestWebUiAssets(unittest.TestCase):
    def test_index_contains_scheme_a_views_and_local_assets(self):
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        for view in VIEWS:
            self.assertIn('id="view-%s"' % view, html, view)
        for asset in ASSETS:
            self.assertIn(asset, html, asset)
        self.assertEqual(html.count("id=\"auth-gate\""), 1)
        self.assertEqual(html.count("id=\"confirm-dialog\""), 1)
        self.assertEqual(html.count("id=\"task-dialog\""), 1)
        self.assertEqual(html.count("id=\"drawer\""), 1)
        self.assertEqual(html.count("id=\"push-dialog\""), 1)

    def test_zero_build_assets_exist_without_external_dependencies(self):
        for rel in ("styles.css", "app.js", "js/core.js", "js/charts.js",
                    "js/settings.js", "js/dashboard.js", "js/plugins.js"):
            self.assertTrue((STATIC / rel).is_file(), rel)
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        self.assertIsNone(
            re.search(r'<(?:script|link)[^>]+(?:src|href)="https?://', html),
            "前端静态页不应引用外链脚本或样式",
        )

    def test_frontend_keeps_expected_api_contract_paths(self):
        scripts = "\n".join(
            (STATIC / rel).read_text(encoding="utf-8")
            for rel in ("app.js", "js/core.js", "js/charts.js",
                        "js/settings.js", "js/dashboard.js", "js/plugins.js")
        )
        for endpoint in (
            "/summary", "/records", "/export", "/reconcile", "/anomalies",
            "/archives", "/collect", "/push", "/targets", "/deliveries",
            "/plugins", "/settings", "/health", "/meta",
        ):
            self.assertIn("CH.API_BASE + '%s" % endpoint, scripts, endpoint)
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        self.assertIn("/static/styles.css", html)


if __name__ == "__main__":
    unittest.main()
