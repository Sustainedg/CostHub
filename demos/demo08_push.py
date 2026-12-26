# -*- coding: utf-8 -*-
"""Demo 08 · 业务出口投递与幂等重试。

依次把同一批费用投递给 personal / excel / enterprise，每个出口都投两次：
第一次 count=N，第二次 count=0、skipped=N，产物不重复。
最后用财务目标（targets.json）演示 dry-run 与目标级投递账本。
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from _bootstrap import (
    RECORD_TYPE_TOTAL,
    expect,
    fresh_dir,
    make_hub,
    make_raw,
    step,
    title,
)


def _deliver_twice(integration, items) -> tuple:
    first = integration.deliver(items)
    second = integration.deliver(items)
    return first, second


def main() -> int:
    work = fresh_dir("demo08")
    hub = make_hub(work)
    try:
        title("Demo 08 · 业务出口投递与幂等重试")
        hub.import_records(
            [
                make_raw(
                    connector="aliyun_bailian", vendor="aliyun_bailian",
                    account="demo-a", occurred_at="2026-12-01",
                    amount=100.0, transaction_id="push-1",
                    item="qwen-max", fee_type="usage",
                ),
                make_raw(
                    connector="openai", vendor="openai", account="demo-a",
                    occurred_at="2026-12-02", amount=10.0, currency="USD",
                    transaction_id="push-2", item="gpt-4o", fee_type="usage",
                ),
                make_raw(
                    connector="saas", vendor="saas", account="demo-b",
                    occurred_at="2026-12-03", amount=68.0,
                    transaction_id="push-3", item="NoteApp 团队版",
                    fee_type="subscription",
                ),
                make_raw(
                    connector="aliyun_bailian", vendor="aliyun_bailian",
                    account="demo-a", occurred_at="2026-12-01",
                    amount=100.0, granularity="MONTH",
                    transaction_id="push-month-1", item="qwen-max",
                    fee_type="usage",
                ),
            ],
            source="mixed", account="demo-a", archive=False,
        )
        items = hub.records(record_type="detail", granularity="DAY")
        expect(len(items) == 3, "DAY 明细 3 条（MONTH 明细不混入）")

        from costhub.integrations import create_integration

        step("personal：个人账本（CSV + 纯文本流水）")
        personal = create_integration(
            "personal",
            {
                "path": str(work / "personal.csv"),
                "journal_path": str(work / "personal_journal.txt"),
            },
        )
        p1, p2 = _deliver_twice(personal, items)
        print(f"  第一次 count={p1['count']} skipped={p1['skipped']} total={p1['total']}")
        print(f"  第二次 count={p2['count']} skipped={p2['skipped']} total={p2['total']}")
        expect(p1["count"] == 3 and p1["skipped"] == 0, "首次投递 3 条")
        expect(p2["count"] == 0 and p2["skipped"] == 3 and p2["total"] == 3,
               "重试时 3 条全部命中状态文件被跳过，账本仍是 3 条")
        csv_rows = list(csv.DictReader(
            (work / "personal.csv").open(encoding="utf-8-sig")
        ))
        expect(len(csv_rows) == 3, "personal.csv 行数 = 3（无重复）")
        expect((work / "personal.csv.state.json").exists(),
               "生成幂等状态文件 personal.csv.state.json")

        step("excel：Excel 导出（无 openpyxl 时自动降级 CSV）")
        excel = create_integration("excel", {"path": str(work / "costhub_demo.xlsx")})
        e1, e2 = _deliver_twice(excel, items)
        print(f"  第一次 count={e1['count']} format={e1['format']} path={Path(e1['path']).name}")
        print(f"  第二次 count={e2['count']} skipped={e2['skipped']}")
        expect(e1["count"] == 3 and e1["skipped"] == 0, "Excel 首次导出 3 条")
        expect(e2["count"] == 0 and e2["skipped"] == 3, "Excel 重试不重复导出")
        expect(Path(e1["path"]).exists(), f"产物存在：{Path(e1['path']).name}")

        step("enterprise：企业财务总账（CSV + 凭证 JSON 台账）")
        enterprise = create_integration(
            "enterprise",
            {
                "path": str(work / "enterprise.csv"),
                "journal_path": str(work / "enterprise_journal.json"),
            },
        )
        n1, n2 = _deliver_twice(enterprise, items)
        print(f"  第一次 count={n1['count']} skipped={n1['skipped']} total={n1['total']}")
        print(f"  第二次 count={n2['count']} skipped={n2['skipped']} total={n2['total']}")
        expect(n1["count"] == 3 and n2["count"] == 0 and n2["skipped"] == 3,
               "企业出口重试幂等（3 -> 0 / skipped 3）")
        expect((work / "enterprise_journal.json").exists(),
               "生成凭证台账 enterprise_journal.json")

        step("财务目标 targets.json：dry-run -> 投递 -> 重投")
        from costhub.config import Config, DEFAULTS
        from costhub.jobs import run_push_target

        targets_path = work / "targets.json"
        targets_path.write_text(
            json.dumps(
                {
                    "targets": {
                        "demo-personal": {
                            "name": "演示个人账本",
                            "integration": "personal",
                            "enabled": True,
                            "scope": {"granularity": "DAY", "record_type": "detail"},
                            "options": {
                                "path": str(work / "target_personal.csv"),
                                "journal_path": str(work / "target_personal_journal.txt"),
                            },
                        }
                    }
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        cfg_data = json.loads(json.dumps(DEFAULTS))
        cfg_data.update(
            {
                "db_path": str(work / "costhub.db"),
                "archive_dir": str(work / "archive"),
                "accounts_file": str(work / "accounts.json"),
                "targets_file": str(targets_path),
            }
        )
        cfg = Config(data=cfg_data)
        dry = run_push_target(cfg, "demo-personal", dry_run=True)
        print(f"  dry-run ok={dry['ok']} count={dry['count']} message={dry['message']}")
        expect(dry["ok"] is True and dry["count"] == 3
               and "dry-run" in dry["message"],
               "dry-run 计算将投递 3 条但不落产物")
        expect(not (work / "target_personal.csv").exists(),
               "dry-run 后目标文件尚未生成")
        real_1 = run_push_target(cfg, "demo-personal")
        real_2 = run_push_target(cfg, "demo-personal")
        print(f"  实推 1 ok={real_1['ok']} count={real_1['count']} "
              f"skipped={real_1['skipped']}")
        print(f"  实推 2 ok={real_2['ok']} count={real_2['count']} "
              f"skipped={real_2['skipped']}")
        expect(real_1["ok"] is True and real_1["count"] == 3,
               "财务目标首次投递 3 条")
        expect(real_2["ok"] is True and real_2["count"] == 0
               and real_2["skipped"] == 3,
               "财务目标重投命中 deliveries 账本，全部跳过")
        expect((work / "target_personal.csv").exists(), "目标产物已生成")
    finally:
        hub.close()
    print(f"\n产物目录: {work}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
