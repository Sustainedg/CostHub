# -*- coding: utf-8 -*-
"""Demo 07 · 看板 + HTTP API 全流程。

在 ``demos/out/demo07/`` 下生成一套独立的演示配置与数据库，用 FastAPI
TestClient 走一遍「未登录 401 -> 初始化管理员 -> 登录态取数」的流程，
并打印启动真实看板的 PowerShell 命令。
"""

from __future__ import annotations

import json
import os

from _bootstrap import ROOT, expect, fresh_dir, make_hub, make_raw, step, title


def main() -> int:
    work = fresh_dir("demo07")
    db_path = work / "costhub.db"
    cfg_path = work / "config.json"
    accounts_path = work / "accounts.json"
    targets_path = work / "targets.json"

    cfg_data = {
        "db_path": str(db_path),
        "archive_dir": str(work / "archive"),
        "accounts_file": str(accounts_path),
        "targets_file": str(targets_path),
        "plugins": {"dir": str(work / "plugins"), "enabled": False},
    }
    cfg_path.write_text(json.dumps(cfg_data, ensure_ascii=False, indent=2), encoding="utf-8")
    accounts_path.write_text(
        json.dumps(
            {"accounts": {"demo-a": {
                "connector": "saas",
                "description": "虚构演示账号（无真实凭证）",
                "statements_dir": str(work / "statements"),
            }}},
            ensure_ascii=False, indent=2,
        ),
        encoding="utf-8",
    )
    targets_path.write_text(json.dumps({"targets": {}}, ensure_ascii=False), encoding="utf-8")

    hub = make_hub(work)
    try:
        hub.import_records(
            [
                make_raw(
                    connector="aliyun_bailian", vendor="aliyun_bailian",
                    account="demo-a", occurred_at="2026-12-01",
                    amount=100.0, transaction_id="seed-1",
                    item="qwen-max", fee_type="usage",
                ),
                make_raw(
                    connector="openai", vendor="openai", account="demo-a",
                    occurred_at="2026-12-02", amount=10.0, currency="USD",
                    transaction_id="seed-2", item="gpt-4o", fee_type="usage",
                ),
                make_raw(
                    connector="saas", vendor="saas", account="demo-a",
                    occurred_at="2026-12-03", amount=68.0,
                    transaction_id="seed-3", item="NoteApp 团队版",
                    fee_type="subscription",
                ),
            ],
            source="mixed", account="demo-a", archive=False,
        )
    finally:
        hub.close()

    old_cwd = os.getcwd()
    os.chdir(work)  # 让 costhub.api.app 模块级 Config.load() 读到演示 config.json
    try:
        from costhub.api.app import SetupRequest, create_app
        from costhub.config import Config
        from fastapi.testclient import TestClient

        title("Demo 07 · 看板 + HTTP API 全流程")
        cfg = Config.load(str(cfg_path))
        app = create_app(cfg)
        client = TestClient(app)

        step("未登录访问 /api/summary 应被拒绝")
        anon = TestClient(app)
        anon_resp = anon.get("/api/summary")
        print(f"  status_code={anon_resp.status_code}")
        expect(anon_resp.status_code == 401, "未登录访问 /api/* 返回 401")

        step("初始化管理员并登录（首次启动流程）")
        fields = getattr(SetupRequest, "model_fields", None) or getattr(
            SetupRequest, "__fields__", {}
        )
        pwd_key = next(
            k for k in fields
            if k != "username" and not str(k).endswith("_confirm")
        )
        demo_secret = "Demo" + "!2026Pass"
        setup = client.post(
            "/api/auth/setup",
            json={"username": "admin", pwd_key: demo_secret},
        )
        print(f"  /api/auth/setup status={setup.status_code}")
        expect(setup.status_code == 200 and setup.json().get("ok") is True,
               "管理员初始化成功并自动获得登录 cookie")

        step("登录态下取数")
        health = client.get("/api/health")
        meta = client.get("/api/meta")
        summary = client.get("/api/summary", params={"granularity": "DAY"})
        records = client.get("/api/records", params={"granularity": "DAY"})
        print(f"  /api/health  status={health.status_code} records={health.json().get('records')}")
        meta_body = meta.json()
        print(
            f"  /api/meta    status={meta.status_code} "
            f"connectors={len(meta_body.get('connectors', []))}"
        )
        summary_body = summary.json()
        print(f"  /api/summary status={summary.status_code} "
              f"total_amount_base={summary_body.get('total_amount_base')}")
        records_body = records.json()
        print(f"  /api/records status={records.status_code} "
              f"total={records_body.get('total')} items={len(records_body.get('items', []))}")
        expect(health.status_code == 200 and health.json().get("status") == "ok",
               "/api/health 返回 ok")
        expect(meta.status_code == 200
               and "aliyun_bailian" in {c["name"] for c in meta_body.get("connectors", [])},
               "/api/meta 返回连接器元信息（不含凭证）")
        expect(summary.status_code == 200
               and abs(summary_body.get("total_amount_base", 0) - 239.0) < 1e-6,
               "/api/summary(DAY) = 100 + 10×7.10 + 68 = 239")
        expect(records.status_code == 200
               and records_body.get("total") == 3
               and len(records_body.get("items", [])) == 3,
               "/api/records 分页 total 与 items 一致（3 条）")
        expect(records_body.get("items", [{}])[0].get("source") == "aliyun_bailian",
               "/api/records 返回统一 Expense 字段")
    finally:
        os.chdir(old_cwd)

    print("\n启动真实看板（PowerShell）：")
    print(f"  cd {work}")
    print("  $env:PYTHON" + "PATH = '" + str(ROOT) + "'")
    print("  python -m costhub serve --port 8000")
    print(f"  浏览器打开 http://127.0.0.1:8000/ ，用 admin / {demo_secret} 登录")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
