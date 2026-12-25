# -*- coding: utf-8 -*-
"""命令行入口：``python -m costhub``

    python -m costhub init                     # 生成 config.json / accounts.json 模板
    python -m costhub connectors               # 列出第一层的数据源连接器
    python -m costhub accounts                 # 列出账号与凭证是否就绪
    python -m costhub collect --connector aliyun_bailian --account prod
    python -m costhub summary --granularity MONTH
    python -m costhub records --limit 50
    python -m costhub reconcile                 # 第三层：对账
    python -m costhub anomalies                 # 第三层：异常检测
    python -m costhub export --format csv --out out/cost.csv
    python -m costhub push --integration excel # 第四层：推送到业务系统
    python -m costhub integrations              # 列出第四层业务出口
    python -m costhub serve --port 8000
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .config import Config
from .core.redact import redact_text


# --------------------------------------------------------------------------- #
# 输出小工具
# --------------------------------------------------------------------------- #
def _p(msg: str = "") -> None:
    print(msg)


def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


def _json_dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)


def _record_type_arg(args: argparse.Namespace) -> str:
    """把 CLI 的 ``--record-type`` 转成查询层参数：``all`` -> ``""``（不过滤）。"""
    value = getattr(args, "record_type", "") or ""
    return "" if value == "all" else value


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# init
# --------------------------------------------------------------------------- #
def cmd_init(args: argparse.Namespace, cfg: Config) -> int:
    from . import accounts as accounts_mod

    config_path = cfg.path or "config.json"
    accounts_path = cfg.accounts_file
    created: List[str] = []

    want_config = bool(args.config) or not os.path.exists(config_path)
    want_accounts = bool(args.accounts) or not os.path.exists(accounts_path)

    if want_config:
        try:
            Config.write_template(config_path, overwrite=bool(args.force))
            created.append(config_path)
        except FileExistsError:
            _err(f"配置文件已存在，未覆盖: {config_path}（加 --force 覆盖）")
    if want_accounts:
        try:
            accounts_mod.write_template(accounts_path, overwrite=bool(args.force))
            created.append(accounts_path)
        except Exception as e:  # noqa: BLE001
            _err(f"账号模板未生成: {e}")

    for c in created:
        _p(f"已生成: {c}")
    if not created:
        _p("配置文件都已存在，未改动（加 --force 覆盖）")
    else:
        _p("")
        _p("下一步：")
        _p(f"  1) 编辑 {accounts_path}，填好每个账号的连接器与凭证来源")
        _p("  2) 按 accounts 里各账号的凭证字段配置环境变量（如 OPENAI_API_KEY / DEEPSEEK_API_KEY）")
        _p("  3) python -m costhub accounts        # 确认凭证就绪")
        _p("  4) python -m costhub collect --account prod")
    return 0


# --------------------------------------------------------------------------- #
# connectors / integrations（列出插件）
# --------------------------------------------------------------------------- #
def cmd_connectors(args: argparse.Namespace, cfg: Config) -> int:
    from .connectors import CONNECTORS, list_connectors

    if args.json:
        _p(_json_dump(list_connectors()))
        return 0
    _p("第一层 · 数据源连接器:")
    for name in list_connectors():
        cls = CONNECTORS.get(name)
        label = getattr(cls, "label", "")
        vendor = getattr(cls, "vendor", "")
        dim = "支持维度分组" if getattr(cls, "supports_dimensions", False) else "维度固定"
        _p(f"  - {name:<18} {label:<20} vendor={vendor:<16} {dim}")
    _p("")
    _p("用法: python -m costhub collect --connector <名字> --account <账号名>")
    return 0


def cmd_integrations(args: argparse.Namespace, cfg: Config) -> int:
    from .integrations import INTEGRATIONS, list_integrations

    if args.json:
        _p(_json_dump(list_integrations()))
        return 0
    _p("第四层 · 业务出口:")
    for name in list_integrations():
        cls = INTEGRATIONS.get(name)
        label = getattr(cls, "label", "")
        req = getattr(cls, "required_options", []) or []
        _p(f"  - {name:<14} {label:<24} 必需配置: {', '.join(req) if req else '(无)'}")
    _p("")
    _p("用法: python -m costhub push --integration <名字> [--option k=v ...]")
    return 0


# --------------------------------------------------------------------------- #
# plugins（插件管理，Phase 3）
# --------------------------------------------------------------------------- #
def cmd_plugins(args: argparse.Namespace, cfg: Config) -> int:
    from .plugins import get_plugin_manager, load_plugins

    manager = get_plugin_manager() or load_plugins(cfg)
    action = getattr(args, "plugins_action", "") or "list"

    if action == "list":
        items = manager.list_plugins()
        if args.json:
            _p(_json_dump(items))
            return 0
        if not items:
            _p("还没有发现任何插件。")
            return 0
        _p("插件列表（内置 + 外部）:")
        for item in items:
            kind = item.get("kind") or ""
            badge = "内置" if item.get("builtin") else item.get("trust_level", "local")
            state = item.get("status", "")
            enabled = "启用" if item.get("enabled") else "停用"
            version = f" v{item['version']}" if item.get("version") else ""
            _p(
                f"  - {item.get('id', ''):<28} [{kind:<10}] {badge:<9} "
                f"{enabled} {state}{version}"
            )
            if item.get("error"):
                _err(f"      ! {redact_text(item['error'])}")
        return 0

    plugin_id = args.plugin_id
    try:
        if action == "enable":
            result = manager.enable(plugin_id)
        elif action == "disable":
            result = manager.disable(plugin_id)
        elif action == "check":
            result = manager.check_plugin(plugin_id)
        else:  # pragma: no cover
            _err(f"未知操作: {action}")
            return 1
    except KeyError as e:
        _err(str(e))
        return 1
    except Exception as e:  # noqa: BLE001 - 统一给出可读错误
        _err(redact_text(str(e)))
        return 1

    _p(_json_dump(result))
    if action == "check":
        return 0 if result.get("ok") else 1
    return 0 if result.get("ok", True) else 1


# --------------------------------------------------------------------------- #
# accounts
# --------------------------------------------------------------------------- #
def cmd_accounts(args: argparse.Namespace, cfg: Config) -> int:
    from . import accounts as accounts_mod

    try:
        data = accounts_mod.load_accounts_file(cfg.accounts_file)
    except Exception as e:  # noqa: BLE001
        _err(str(e))
        return 1
    if args.json:
        _p(_json_dump(accounts_mod.check_credentials(data)))
        return 0
    accounts_mod.print_accounts(data, cfg.accounts_file)
    return 0


# --------------------------------------------------------------------------- #
# collect
# --------------------------------------------------------------------------- #
def _resolve_account_spec(cfg: Config, account: str) -> Dict[str, Any]:
    from . import accounts as accounts_mod

    data = accounts_mod.load_accounts_file(cfg.accounts_file) or {}
    spec = accounts_mod.get_account_spec(data, account)
    return spec


def cmd_collect(args: argparse.Namespace, cfg: Config) -> int:
    from . import accounts as accounts_mod
    from .jobs import build_collect_targets, run_collect_targets

    try:
        data = accounts_mod.load_accounts_file(cfg.accounts_file) or {}
    except Exception as e:  # noqa: BLE001
        _err(redact_text(str(e)))
        return 1
    names = accounts_mod.account_names(data)
    if not names:
        _err(f"账号配置文件 {cfg.accounts_file} 里没有账号。先跑: python -m costhub init")
        return 1

    targets: List[str] = []
    if args.all_accounts:
        targets = list(names)
    elif args.account:
        targets = [args.account]
    else:
        default = accounts_mod.default_account_name(data)
        if not default:
            _err("请用 --account 指定账号，或用 --all-accounts 采集全部账号")
            return 1
        targets = [default]

    start = args.start or ""
    end = args.end or ""
    granularity = (args.granularity or "").upper() or None
    dimensions = list(args.dimensions) if args.dimensions else None

    build_errors: List[Dict[str, Any]] = []
    built = build_collect_targets(
        cfg,
        accounts=targets,
        connector_override=args.connector,
        start=start,
        end=end,
        granularity=granularity,
        dimensions=dimensions,
        strict=False,
        errors=build_errors,
    )
    failed = 0
    for err in build_errors:
        _err(redact_text(str(err.get("message") or "")))
        failed += 1
    for t in built:
        _p(
            f"→ 采集 {t.connector} / {t.account}  {start or '(不限)'} ~ {end or '(不限)'}  [{t.granularity}]"
        )

    results = run_collect_targets(
        cfg, built, archive=bool(cfg.hub.get("archive", True))
    )
    for item in results:
        if item.get("status") == "failed":
            _err(f"  采集失败: {redact_text(str(item.get('message') or ''))}")
            failed += 1
            continue
        d = item
        _p(
            f"  原始 {d.get('raw_count', 0)} 条 → 标准化 {d.get('expense_count', 0)} 条"
            f"（去重 {d.get('duplicates', 0)}）"
        )
        _p(
            f"  入库：新增 {d.get('inserted', 0)} / 更新 {d.get('updated', 0)}"
            f"    清理旧明细 {d.get('cleaned', 0)}"
            f"    合计 {float(d.get('amount_base') or 0):.2f} {d.get('base_currency', 'CNY')}"
        )
        _p(
            f"  核对：一致 {d.get('reconcile_ok', 0)} / 不一致 {d.get('reconcile_mismatch', 0)}"
            f" / 缺合计 {d.get('reconcile_missing', 0)}    异常 {d.get('anomalies', 0)} 条"
        )
        for msg in d.get("warnings") or []:
            _err(f"  ! 警告: {redact_text(str(msg))}")
        for msg in d.get("errors") or []:
            _err(f"  ! {redact_text(str(msg))}")

    return 1 if failed else 0


# --------------------------------------------------------------------------- #
# summary
# --------------------------------------------------------------------------- #
def cmd_summary(args: argparse.Namespace, cfg: Config) -> int:
    from .hub import ExpenseHub

    hub = ExpenseHub(db_path=cfg.db_path, config=cfg.data)
    try:
        data = hub.summary(
            start=args.start or "",
            end=args.end or "",
            granularity=args.granularity,
            source=args.source or "",
            vendor=args.vendor or "",
            account=args.account or "",
            fee_type=args.fee_type or "",
            category=args.category or "",
            record_type=_record_type_arg(args),
        )
    finally:
        hub.close()

    if args.json:
        _p(_json_dump(data))
        return 0

    gran_rows = data.get("granularity_rows") or ""
    gran_note = f"    行粒度={gran_rows}" if gran_rows and gran_rows != data["granularity"] else ""
    _p(
        f"总额 {data['total_amount_base']:.2f} {data['base_currency']}"
        f"    口径={data['record_type']}    粒度={data['granularity']}"
        f"{gran_note}"
        f"    条数={data['count']}"
    )
    if data["period_min"]:
        _p(f"区间 {data['period_min']} ~ {data['period_max']}")

    for label, key in (
        ("按供应商", "by_vendor"),
        ("按分类", "by_category"),
        ("按费用类型", "by_fee_type"),
        ("按账号", "by_account"),
        ("按来源", "by_source"),
    ):
        rows = data.get(key) or []
        if not rows:
            continue
        _p(f"{label}:")
        for r in rows[:15]:
            _p(f"  - {r['key'] or '(空)'}: {r['amount_base']:.2f}  ({r['count']} 条)")

    if data.get("by_currency"):
        _p("按币种（原币）:")
        for r in data["by_currency"]:
            _p(f"  - {r['currency']}: {r['amount']:.2f}  ({r['count']} 条)")
    return 0


# --------------------------------------------------------------------------- #
# records
# --------------------------------------------------------------------------- #
def cmd_records(args: argparse.Namespace, cfg: Config) -> int:
    from .core.models import LEDGER_FIELDS
    from .hub import ExpenseHub

    hub = ExpenseHub(db_path=cfg.db_path, config=cfg.data)
    try:
        record_type = _record_type_arg(args)
        if getattr(args, "include_total", False):
            record_type = ""
        items = hub.records(
            start=args.start or "",
            end=args.end or "",
            source=args.source or "",
            vendor=args.vendor or "",
            account=args.account or "",
            fee_type=args.fee_type or "",
            category=args.category or "",
            record_type=record_type,
            granularity=args.granularity or "",
            limit=args.limit,
            offset=args.offset,
            exclude_zero=not getattr(args, "include_zero", False),
        )
    finally:
        hub.close()

    rows = [
        {
            "period": e.period,
            "occurred_at": e.occurred_at,
            "account": e.account,
            "source": e.source,
            "vendor": e.vendor,
            "transaction_id": e.transaction_id,
            "item": e.item,
            "fee_type": e.fee_type,
            "category": e.category,
            "amount": e.amount,
            "currency": e.currency,
            "amount_base": e.amount_base,
            "base_currency": e.base_currency,
            "tax_amount": e.tax_amount,
            "pretax_amount": e.pretax_amount,
            "quantity": e.quantity,
            "unit": e.unit or "",
            "granularity": e.granularity,
            "record_type": e.record_type,
        }
        for e in items
    ]

    if args.json:
        _p(_json_dump(rows))
        return 0

    _p(f"共 {len(rows)} 条")
    _p("  " + " | ".join(LEDGER_FIELDS))
    for r in rows:
        _p("  " + " | ".join(str(r.get(k, "") if r.get(k) is not None else "") for k in LEDGER_FIELDS))
    return 0


# --------------------------------------------------------------------------- #
# reconcile / anomalies / archives
# --------------------------------------------------------------------------- #
def cmd_reconcile(args: argparse.Namespace, cfg: Config) -> int:
    from .hub import ExpenseHub

    hub = ExpenseHub(db_path=cfg.db_path, config=cfg.data)
    try:
        rows = hub.reconciliations(limit=args.limit)
    finally:
        hub.close()

    if args.json:
        _p(_json_dump(rows))
        return 0
    if not rows:
        _p("还没有核对记录，先跑一次 collect。")
        return 0
    _p(f"最近 {len(rows)} 条核对结果:")
    for r in rows:
        flag = {"ok": "✓", "mismatch": "✗", "missing_total": "?"}.get(r["status"], "-")
        _p(
            f"  [{flag}] {r['source']}/{r['account']} {r['period']} ({r['granularity']}) "
            f"合计={r['total_amount_base']:.2f} 明细={r['detail_amount_base']:.2f} "
            f"差={r['diff']:.4f} {r['message']}"
        )
    return 0


def cmd_anomalies(args: argparse.Namespace, cfg: Config) -> int:
    from .hub import ExpenseHub

    hub = ExpenseHub(db_path=cfg.db_path, config=cfg.data)
    try:
        rows = hub.anomalies(limit=args.limit, kind=args.kind or "")
    finally:
        hub.close()

    if args.json:
        _p(_json_dump(rows))
        return 0
    if not rows:
        _p("没有检测到异常。")
        return 0
    _p(f"最近 {len(rows)} 条异常:")
    for r in rows:
        _p(f"  [{r['severity']}] {r['kind']}: {r['message']}")
    return 0


def cmd_archives(args: argparse.Namespace, cfg: Config) -> int:
    from .hub import ExpenseHub

    hub = ExpenseHub(db_path=cfg.db_path, config=cfg.data)
    try:
        rows = hub.archives(limit=args.limit)
    finally:
        hub.close()

    if args.json:
        _p(_json_dump(rows))
        return 0
    if not rows:
        _p("还没有归档记录。")
        return 0
    _p(f"最近 {len(rows)} 个归档:")
    for r in rows:
        _p(
            f"  {r['source']}/{r['account']} {r['period']} [{r['kind']}] "
            f"{r['record_count']} 条  {r['file_path']}"
        )
    return 0


# --------------------------------------------------------------------------- #
# export
# --------------------------------------------------------------------------- #
def cmd_export(args: argparse.Namespace, cfg: Config) -> int:
    from .core.models import BUSINESS_LEDGER_FIELDS, expense_to_ledger_row, ledger_rows
    from .hub import ExpenseHub

    hub = ExpenseHub(db_path=cfg.db_path, config=cfg.data)
    try:
        items = hub.records(
            start=args.start or "",
            end=args.end or "",
            source=args.source or "",
            vendor=args.vendor or "",
            account=args.account or "",
            fee_type=args.fee_type or "",
            category=args.category or "",
            record_type=_record_type_arg(args),
            granularity=args.granularity or "",
        )
    finally:
        hub.close()

    fmt = (args.format or "csv").lower()
    out = args.out or f"out/costhub.{fmt}"
    if fmt == "jsonl":
        body = "\n".join(
            json.dumps(expense_to_ledger_row(e), ensure_ascii=False, default=str)
            for e in items
        )
        _write(out, body + ("\n" if body else ""), csv_mode=False)
    else:
        import csv
        import io

        buf = io.StringIO()
        writer = csv.DictWriter(
            buf, fieldnames=BUSINESS_LEDGER_FIELDS, extrasaction="ignore"
        )
        writer.writeheader()
        for row in ledger_rows(items):
            writer.writerow(row)
        _write(out, buf.getvalue(), csv_mode=True)
    _p(f"已导出 {len(items)} 条到 {out}")
    return 0


def _write(path: str, content: str, csv_mode: bool = False) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    encoding = "utf-8-sig" if csv_mode else "utf-8"
    with open(path, "w", encoding=encoding, newline="" if csv_mode else None) as f:
        f.write(content)


# --------------------------------------------------------------------------- #
# push（第四层）
# --------------------------------------------------------------------------- #
def _parse_overrides(pairs: Optional[List[str]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for item in pairs or []:
        if "=" not in item:
            raise ValueError(f"--option 需要 k=v 形式，收到: {item}")
        k, v = item.split("=", 1)
        k = k.strip()
        v = v.strip()
        if v.lower() in ("true", "false"):
            out[k] = v.lower() == "true"
        elif v.isdigit():
            out[k] = int(v)
        else:
            try:
                out[k] = float(v)
            except ValueError:
                out[k] = v
    return out


def cmd_push(args: argparse.Namespace, cfg: Config) -> int:
    from .core.errors import IntegrationError
    from .hub import ExpenseHub
    from .integrations import create_integration

    target_id = getattr(args, "target", None)
    if target_id:
        from .jobs import run_push_target

        try:
            result = run_push_target(
                cfg,
                target_id,
                start=args.start or "",
                end=args.end or "",
                dry_run=bool(getattr(args, "dry_run", False)),
                force=bool(getattr(args, "force", False)),
            )
        except Exception as e:  # noqa: BLE001 - 统一脱敏后返回非零
            _err(f"推送失败: {redact_text(str(e))}")
            return 1
        _p(_json_dump(result))
        return 0 if result.get("ok") else 1

    if not args.integration:
        _err("请指定 --target <目标id> 或 --integration <业务出口名>")
        return 1

    name = args.integration
    spec = dict((cfg.integrations or {}).get(name) or {})
    try:
        overrides = _parse_overrides(args.option)
    except ValueError as e:
        _err(str(e))
        return 1
    spec.update(overrides)

    hub = ExpenseHub(db_path=cfg.db_path, config=cfg.data)
    try:
        items = hub.records(
            start=args.start or "",
            end=args.end or "",
            source=args.source or "",
            vendor=args.vendor or "",
            account=args.account or "",
            record_type=_record_type_arg(args),
            granularity=args.granularity or "",
        )
    finally:
        hub.close()

    if not items:
        _p("没有符合条件的记录，未推送。")
        return 0

    try:
        integration = create_integration(name, spec)
        result = integration.deliver(
            items,
            context={
                "generated_at": _now(),
                "start": args.start or "",
                "end": args.end or "",
                "account": args.account or "",
                "base_currency": cfg.normalization.get("base_currency", "CNY"),
            },
        )
    except IntegrationError as e:
        _err(f"推送失败: {redact_text(str(e))}")
        return 1
    except Exception as e:  # noqa: BLE001
        _err(f"推送失败: {redact_text(str(e))}")
        return 1

    _p(_json_dump(result))
    return 0 if result.get("ok", True) else 1


# --------------------------------------------------------------------------- #
# migrate（老库 cost_records -> expenses）
# --------------------------------------------------------------------------- #
def cmd_migrate(args: argparse.Namespace, cfg: Config) -> int:
    from .hub import ExpenseHub, has_legacy_table, migrate_legacy

    hub = ExpenseHub(db_path=cfg.db_path, config=cfg.data)
    try:
        if not has_legacy_table(hub.conn):
            _p("没有发现老表 cost_records，不需要迁移。")
            return 0
        base_currency = cfg.normalization.get("base_currency", "CNY")
        fx_rates = (cfg.normalization.get("fx") or {}).get("rates") or None
        stat = migrate_legacy(hub.conn, base_currency=base_currency, fx_rates=fx_rates)
        _p(f"基准币: {base_currency}")
    finally:
        hub.close()
    _p(f"迁移完成: {stat}")
    return 0


# --------------------------------------------------------------------------- #
# serve
# --------------------------------------------------------------------------- #
def cmd_serve(args: argparse.Namespace, cfg: Config) -> int:
    try:
        import uvicorn
    except ImportError:  # pragma: no cover
        _err("缺少 uvicorn，请执行: pip install uvicorn fastapi")
        return 1
    server = cfg.get("server", {}) or {}
    host = args.host or server.get("host", "127.0.0.1")
    port = int(args.port or server.get("port", 8000))
    _p(f"看板地址: http://{host}:{port}/   数据库: {cfg.db_path}")
    uvicorn.run("costhub.api.app:app", host=host, port=port, reload=args.reload)
    return 0


# --------------------------------------------------------------------------- #
# 解析器
# --------------------------------------------------------------------------- #
def _add_filters(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--start", help="开始日期 YYYY-MM-DD")
    sp.add_argument("--end", help="结束日期 YYYY-MM-DD")
    sp.add_argument("--source", help="数据来源（连接器名）")
    sp.add_argument("--vendor", help="统一供应商")
    sp.add_argument("--account", help="账号名")
    sp.add_argument("--fee-type", help="费用类型")
    sp.add_argument("--category", help="费用分类")
    sp.add_argument(
        "--record-type",
        default="detail",
        choices=["all", "detail", "total"],
        help="记录类型：detail 明细（默认）/ total 厂商合计行 / all 全部",
    )


def _add_granularity_filter(sp: argparse.ArgumentParser) -> None:
    """明细类命令的粒度**硬过滤**。

    和 ``summary`` 的 ``--granularity`` 是两套语义：

    * ``summary --granularity`` 是「想要」的粒度——没有就自动回退
      （DAY 库看 MONTH 会把日明细上卷，MONTH 库看 DAY 就用月数据）。
    * 这里的是「只要这一套」——留空表示 DAY / MONTH 都给，
      给了就严格只给那个粒度。

    所以这个 helper 只能挂在 ``records`` / ``export`` / ``push`` 上，
    **不能**放进 :func:`_add_filters`——``summary`` 已经自己注册了同名参数，
    放进去会触发 argparse 的 conflicting option string。
    """
    sp.add_argument(
        "--granularity",
        default="",
        choices=["", "DAY", "MONTH"],
        help="粒度过滤：DAY / MONTH；留空表示两套都返回（DAY 和 MONTH 是独立数据，别自己加）",
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="costhub",
        description="CostHub：多数据源费用归集（四层架构）",
    )
    p.add_argument("--config", help="配置文件路径，默认 ./config.json")
    sub = p.add_subparsers(dest="command", required=True)

    # init
    sp = sub.add_parser("init", help="生成 config.json / accounts.json 模板")
    sp.add_argument("--force", action="store_true", help="覆盖已存在的文件")
    sp.add_argument("--config", action="store_true", help="只生成 config.json")
    sp.add_argument("--accounts", action="store_true", help="只生成 accounts.json")

    # connectors
    sp = sub.add_parser("connectors", help="列出第一层的数据源连接器")
    sp.add_argument("--json", action="store_true")

    # integrations
    sp = sub.add_parser("integrations", help="列出第四层业务出口")
    sp.add_argument("--json", action="store_true")

    # plugins
    sp = sub.add_parser("plugins", help="插件管理（列表 / 启停 / 自检）")
    psub = sp.add_subparsers(dest="plugins_action", required=True)
    sp_list = psub.add_parser("list", help="列出内置与外部插件")
    sp_list.add_argument("--json", action="store_true")
    for action, help_text in (
        ("enable", "启用外部插件"),
        ("disable", "禁用外部插件"),
        ("check", "运行静态审计与自检"),
    ):
        sp_action = psub.add_parser(action, help=help_text)
        sp_action.add_argument("plugin_id", help="插件 id")

    # accounts
    sp = sub.add_parser("accounts", help="列出账号与凭证状态")
    sp.add_argument("--json", action="store_true")

    # collect
    sp = sub.add_parser("collect", help="采集账单入库（第一层 -> 第三层）")
    sp.add_argument("--connector", help="连接器名，默认取 accounts.json 里的 connector")
    sp.add_argument("--account", help="只采集指定账号")
    sp.add_argument("--all-accounts", action="store_true", help="采集所有账号")
    sp.add_argument("--start", help="开始日期 YYYY-MM-DD")
    sp.add_argument("--end", help="结束日期 YYYY-MM-DD")
    sp.add_argument("--granularity", default="", choices=["", "DAY", "MONTH"])
    sp.add_argument("--dimensions", nargs="*", help="要采集的维度，默认取 config")

    # summary
    sp = sub.add_parser("summary", help="查看汇总")
    sp.add_argument("--granularity", default="DAY", choices=["DAY", "MONTH"])
    _add_filters(sp)
    sp.add_argument("--json", action="store_true")

    # records
    sp = sub.add_parser("records", help="查看明细")
    _add_filters(sp)
    _add_granularity_filter(sp)
    sp.add_argument("--limit", type=int, default=50)
    sp.add_argument("--offset", type=int, default=0)
    sp.add_argument("--include-total", action="store_true", help="显示合计行（默认隐藏）")
    sp.add_argument("--include-zero", action="store_true", help="显示金额为 0 的记录（默认隐藏）")
    sp.add_argument("--json", action="store_true")

    # reconcile
    sp = sub.add_parser("reconcile", help="查看对账结果")
    sp.add_argument("--limit", type=int, default=100)
    sp.add_argument("--json", action="store_true")

    # anomalies
    sp = sub.add_parser("anomalies", help="查看异常检测结果")
    sp.add_argument("--limit", type=int, default=100)
    sp.add_argument("--kind", help="异常类型，如 spike / missing_total")
    sp.add_argument("--json", action="store_true")

    # archives
    sp = sub.add_parser("archives", help="查看账单归档")
    sp.add_argument("--limit", type=int, default=100)
    sp.add_argument("--json", action="store_true")

    # export
    sp = sub.add_parser("export", help="导出 CSV / JSONL")
    sp.add_argument("--format", default="csv", choices=["csv", "jsonl"])
    sp.add_argument("--out", help="输出路径")
    _add_filters(sp)
    _add_granularity_filter(sp)

    # push
    sp = sub.add_parser("push", help="推送到第四层业务出口")
    sp.add_argument("--integration", help="业务出口名（见 integrations 列表，兼容旧用法）")
    sp.add_argument("--target", help="财务目标 id（targets.json 里的多实例目标）")
    sp.add_argument("--dry-run", action="store_true", help="只演练不实际投递")
    sp.add_argument("--force", action="store_true", help="忽略已投递账本强制重发")
    sp.add_argument("--option", action="append", help="覆盖配置，形如 --option url=https://...")
    _add_filters(sp)
    _add_granularity_filter(sp)

    # migrate
    sub.add_parser("migrate", help="把老库 cost_records 迁移到 expenses")

    # serve
    sp = sub.add_parser("serve", help="启动看板")
    sp.add_argument("--host")
    sp.add_argument("--port", type=int)
    sp.add_argument("--reload", action="store_true")

    return p


HANDLERS = {
    "init": cmd_init,
    "connectors": cmd_connectors,
    "integrations": cmd_integrations,
    "plugins": cmd_plugins,
    "accounts": cmd_accounts,
    "collect": cmd_collect,
    "summary": cmd_summary,
    "records": cmd_records,
    "reconcile": cmd_reconcile,
    "anomalies": cmd_anomalies,
    "archives": cmd_archives,
    "export": cmd_export,
    "push": cmd_push,
    "migrate": cmd_migrate,
    "serve": cmd_serve,
}


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = Config.load(args.config)
    except ValueError as e:
        _err(str(e))
        return 1

    # 启动时幂等加载社区插件（单插件故障已在管理器内部隔离）
    try:
        from .plugins import load_plugins

        load_plugins(cfg)
    except Exception as e:  # noqa: BLE001 - 插件加载失败不阻断主命令
        _err(f"插件加载失败（已忽略）: {redact_text(str(e))}")

    handler = HANDLERS.get(args.command)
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
