# -*- coding: utf-8 -*-
"""命令行入口：bailian_cost.cli

    python -m bailian_cost.cli init                 # 生成 config.json / accounts.json 模板
    python -m bailian_cost.cli accounts             # 列出账号与凭证是否就绪
    python -m bailian_cost.cli collect --all-accounts
    python -m bailian_cost.cli query --granularity MONTH
    python -m bailian_cost.cli records --limit 50
    python -m bailian_cost.cli export --format csv --out out/cost.csv
    python -m bailian_cost.cli push --sink csv
    python -m bailian_cost.cli serve --port 8000
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import sys
from datetime import datetime
from typing import List, Optional

from .accounting import SinkError, create_sink, list_sink_types
from .config import Config
from .db import connect
from .models import LEDGER_FIELDS, ledger_rows
from .services import collect as collect_service
from .services import query as query_service


# --------------------------------------------------------------------------- #
def _p(msg: str = "") -> None:
    print(msg)


def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


# --------------------------------------------------------------------------- #
# init
# --------------------------------------------------------------------------- #
def cmd_init(args, cfg: Config) -> int:
    created = []
    config_path = cfg.path or "config.json"
    accounts_path = cfg.accounts_file

    want_config = bool(args.config) or not os.path.exists(config_path)
    want_accounts = bool(args.accounts) or not os.path.exists(accounts_path)

    if want_config:
        try:
            from .config import Config as _C

            _C.write_template(config_path, overwrite=bool(args.force))
            created.append(config_path)
        except FileExistsError:
            _err(f"配置文件已存在，未覆盖: {config_path}（加 --force 覆盖）")
    if want_accounts:
        try:
            import bailian_accounts as accounts_mod

            accounts_mod.write_template(accounts_path, overwrite=bool(args.force))
            created.append(accounts_path)
        except Exception as e:  # noqa: BLE001
            _err(f"账号模板未生成: {e}")
    for c in created:
        _p(f"已生成: {c}")
    if not created:
        _p("配置文件都已存在，未改动（加 --force 覆盖）")
    return 0


# --------------------------------------------------------------------------- #
# accounts
# --------------------------------------------------------------------------- #
def cmd_accounts(args, cfg: Config) -> int:
    import bailian_accounts as accounts_mod

    try:
        data = accounts_mod.load_accounts_file(cfg.accounts_file)
    except Exception as e:  # noqa: BLE001
        _err(str(e))
        return 1
    accounts_mod.print_accounts(data, cfg.accounts_file)
    return 0


# --------------------------------------------------------------------------- #
# collect
# --------------------------------------------------------------------------- #
def cmd_collect(args, cfg: Config) -> int:
    conn = connect(cfg.db_path)
    try:
        results = collect_service.collect(
            conn,
            accounts_file=cfg.accounts_file,
            account=args.account,
            all_accounts=args.all_accounts,
            start=args.start,
            end=args.end,
            granularity=(args.granularity or cfg.get("granularity") or "DAY"),
            dimensions=args.dimensions,
            config=cfg,
            collector_name=args.collector,
        )
    finally:
        conn.close()

    for r in results:
        _p(
            f"[{r['account']}] 状态={r['status']} 记录={r.get('records', 0)} "
            f"写入={r.get('written', 0)} 清理旧明细={r.get('cleaned', 0)}  "
            f"{r.get('message', '')}"
        )
    total = sum(r.get("records", 0) for r in results)
    failed = [r for r in results if r.get("status") == "failed"]
    _p(f"共采集 {total} 条记录（{len(results)} 个账号）")
    return 1 if failed else 0


# --------------------------------------------------------------------------- #
# query
# --------------------------------------------------------------------------- #
def cmd_query(args, cfg: Config) -> int:
    conn = connect(cfg.db_path)
    try:
        data = query_service.summary(
            conn,
            granularity=args.granularity,
            start=args.start,
            end=args.end,
            account=args.account,
            dimension=args.dimension,
        )
    finally:
        conn.close()

    if args.json:
        _p(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    t = data["total"]
    _p(f"区间 {data.get('start') or '(全部)'} ~ {data.get('end') or '(全部)'}  "
       f"粒度 {data['granularity']}  币种 {data.get('currency')}")
    _p(f"总金额: {t['amount']}   不含税: {t['pretax_amount']}   税: {t['tax_amount']}")
    if data["by_account"]:
        _p("按账号:")
        for a in data["by_account"]:
            _p(f"  - {a['account']}: {a['amount']}")
    if data["by_dimension"]:
        _p("按维度:")
        for d in data["by_dimension"][:30]:
            _p(f"  - [{d['dimension_name']}] {d['group_key']} ({d['group_name']}): {d['amount']}")
    if data["series"]:
        _p("期间序列:")
        for s in data["series"]:
            _p(f"  {s['date']}: {s['amount']}")
    return 0


# --------------------------------------------------------------------------- #
# records
# --------------------------------------------------------------------------- #
def cmd_records(args, cfg: Config) -> int:
    conn = connect(cfg.db_path)
    try:
        data = query_service.records(
            conn,
            start=args.start,
            end=args.end,
            account=args.account,
            dimension=args.dimension,
            limit=args.limit,
            offset=args.offset,
            exclude_total=not args.include_total,
            exclude_zero=not args.include_zero,
        )
    finally:
        conn.close()

    if args.json:
        _p(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    _p(f"共 {data['total']} 条，显示 {len(data['items'])} 条")
    # LEDGER_FIELDS 已含「数据口径 + 日期」两列，直接按它输出即可
    _p("  " + " | ".join(LEDGER_FIELDS))
    for it in data["items"]:
        _p("  " + " | ".join(str(it.get(k, "")) for k in LEDGER_FIELDS))
    return 0


# --------------------------------------------------------------------------- #
# export
# --------------------------------------------------------------------------- #
def cmd_export(args, cfg: Config) -> int:
    conn = connect(cfg.db_path)
    try:
        recs = query_service.export_records(
            conn,
            start=args.start,
            end=args.end,
            account=args.account,
            dimension=args.dimension,
            granularity=args.granularity,
        )
    finally:
        conn.close()

    fmt = args.format.lower()
    if fmt == "jsonl":
        body = "\n".join(json.dumps(r.to_dict(), ensure_ascii=False) for r in recs)
        out = args.out or "out/cost.jsonl"
        _write(out, body + ("\n" if body else ""))
    else:
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=LEDGER_FIELDS)
        w.writeheader()
        for row in ledger_rows(recs):
            w.writerow(row)
        out = args.out or "out/cost.csv"
        _write(out, buf.getvalue())
    _p(f"已导出 {len(recs)} 条到 {out}")
    return 0


def _write(path: str, content: str) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig" if path.endswith(".csv") else "utf-8") as f:
        f.write(content)


# --------------------------------------------------------------------------- #
# push
# --------------------------------------------------------------------------- #
def cmd_push(args, cfg: Config) -> int:
    sinks = cfg.sinks
    if args.sink not in sinks:
        _err(f"未配置的输出端: {args.sink}，可用: {', '.join(sinks) or '(空)'}")
        _err("在 config.json 的 sinks 段里添加，例如："
             '\n  "sinks": {"erp": {"type": "webhook", "url": "https://..."}}')
        return 1

    conn = connect(cfg.db_path)
    try:
        recs, basis = query_service.push_records(
            conn,
            start=args.start,
            end=args.end,
            account=args.account,
            dimension=args.dimension,
            granularity=args.granularity,
        )
    finally:
        conn.close()

    try:
        sink = create_sink(args.sink, sinks[args.sink])
        result = sink.push(
            recs,
            context={
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "start": args.start,
                "end": args.end,
                "account": args.account,
                "dimension": basis["dimension"],
                "granularity": basis["granularity"],
            },
        )
    except SinkError as e:
        _err(str(e))
        return 1
    _p(f"口径: 维度={basis['dimension']} 粒度={basis['granularity']}")
    _p(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


# --------------------------------------------------------------------------- #
# serve
# --------------------------------------------------------------------------- #
def cmd_serve(args, cfg: Config) -> int:
    try:
        import uvicorn
    except ImportError:  # pragma: no cover
        _err("缺少 uvicorn，请执行: pip install uvicorn fastapi")
        return 1
    host = args.host or cfg.get("server", {}).get("host", "127.0.0.1")
    port = int(args.port or cfg.get("server", {}).get("port", 8000))
    _p(f"看板地址: http://{host}:{port}/   数据库: {cfg.db_path}")
    uvicorn.run("bailian_cost.api.app:app", host=host, port=port, reload=args.reload)
    return 0


# --------------------------------------------------------------------------- #
# sinks
# --------------------------------------------------------------------------- #
def cmd_sinks(args, cfg: Config) -> int:
    _p("已注册输出端类型: " + ", ".join(list_sink_types()))
    _p("config.json 中已配置的输出端:")
    for name, spec in cfg.sinks.items():
        _p(f"  - {name}: type={spec.get('type', name)}  {spec}")
    return 0


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bailian_cost",
        description="百炼成本归集：采集 / 看板 / 记账系统对接",
    )
    p.add_argument("--config", help="配置文件路径，默认 ./config.json")
    sub = p.add_subparsers(dest="command", required=True)

    # init
    sp = sub.add_parser("init", help="生成 config.json / accounts.json 模板")
    sp.add_argument("--force", action="store_true", help="覆盖已存在的文件")
    sp.add_argument("--config", action="store_true", help="只生成 config.json")
    sp.add_argument("--accounts", action="store_true", help="只生成 accounts.json")

    # accounts
    sub.add_parser("accounts", help="列出账号与凭证状态")

    # collect
    sp = sub.add_parser("collect", help="采集账单入库")
    sp.add_argument("--start", help="开始日期 YYYY-MM-DD")
    sp.add_argument("--end", help="结束日期 YYYY-MM-DD")
    sp.add_argument("--granularity", choices=["DAY", "MONTH"],
                    help="采集粒度，默认取 config.json 的 granularity")
    sp.add_argument("--dimensions", nargs="*", help="要采集的维度，默认取 config")
    sp.add_argument("--account", help="只采集指定账号")
    sp.add_argument("--all-accounts", action="store_true", help="采集所有账号")
    sp.add_argument("--collector", default="modelstudio", help="采集器名")

    # query
    sp = sub.add_parser("query", help="查看汇总")
    sp.add_argument("--granularity", default="DAY", choices=["DAY", "MONTH"])
    sp.add_argument("--start")
    sp.add_argument("--end")
    sp.add_argument("--account")
    sp.add_argument("--dimension")
    sp.add_argument("--json", action="store_true")

    # records
    sp = sub.add_parser("records", help="查看明细")
    sp.add_argument("--start")
    sp.add_argument("--end")
    sp.add_argument("--account")
    sp.add_argument("--dimension")
    sp.add_argument("--limit", type=int, default=50)
    sp.add_argument("--offset", type=int, default=0)
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--include-total", action="store_true",
                    help="显示 TOTAL 合计行（默认隐藏）")
    sp.add_argument("--include-zero", action="store_true",
                    help="显示金额为 0 的记录（默认隐藏）")

    # export
    sp = sub.add_parser("export", help="导出 CSV / JSONL")
    sp.add_argument("--format", default="csv", choices=["csv", "jsonl"])
    sp.add_argument("--out")
    sp.add_argument("--start")
    sp.add_argument("--end")
    sp.add_argument("--account")
    sp.add_argument("--dimension")
    sp.add_argument("--granularity", choices=["DAY", "MONTH"])

    # push
    sp = sub.add_parser("push", help="推送到记账系统")
    sp.add_argument("--sink", required=True, help="config.json 里 sinks 段的名称")
    sp.add_argument("--start")
    sp.add_argument("--end")
    sp.add_argument("--account")
    sp.add_argument("--dimension")
    sp.add_argument("--granularity", choices=["DAY", "MONTH"])

    # sinks
    sub.add_parser("sinks", help="列出记账输出端")

    # serve
    sp = sub.add_parser("serve", help="启动看板")
    sp.add_argument("--host")
    sp.add_argument("--port", type=int)
    sp.add_argument("--reload", action="store_true")

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = Config.load(args.config)
    except ValueError as e:
        _err(str(e))
        return 1

    handlers = {
        "init": cmd_init,
        "accounts": cmd_accounts,
        "collect": cmd_collect,
        "query": cmd_query,
        "records": cmd_records,
        "export": cmd_export,
        "push": cmd_push,
        "sinks": cmd_sinks,
        "serve": cmd_serve,
    }
    handler = handlers.get(args.command)
    if handler is None:  # pragma: no cover
        parser.print_help()
        return 1
    try:
        return handler(args, cfg)
    except KeyboardInterrupt:  # pragma: no cover
        _err("已中断")
        return 130


if __name__ == "__main__":
    sys.exit(main())
