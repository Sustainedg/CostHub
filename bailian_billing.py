#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""百炼（Model Studio）账单拉取工具 —— 用于自动记账。

数据来源：Model Studio OpenAPI (version 2026-02-10)
  - GET /modelstudio/billing/overview  -> GetBillingOverview（某月账单总览）
  - GET /modelstudio/billing/trend     -> GetBillingTrend（按天/月趋势）

准备：
  pip install -r requirements.txt
  export ALIBABA_CLOUD_ACCESS_KEY_ID=xxx
  export ALIBABA_CLOUD_ACCESS_KEY_SECRET=xxx
  # RAM 权限：AliyunBailianFullAccess 或自定义 modelstudio:GetBillingOverview /
  #            modelstudio:GetBillingTrend

示例：
  # 1) 某月总花费（按业务类型分组）
  python bailian_billing.py overview --month 2026-12 --group-by MAAS_TYPE

  # 2) 某月每天花费（自动记账）
  python bailian_billing.py trend --start 2026-12-01 --end 2026-12-19 \
      --granularity DAY --group-by MAAS_TYPE --ledger ledger.csv

  # 3) 每天按模型拆分，并写入账本
  python bailian_billing.py trend --start 2026-12-01 --end 2026-12-19 \
      --group-by BASE_MODEL --ledger ledger.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from typing import Any, Dict, List, Optional

try:
    from alibabacloud_tea_openapi import models as open_api_util_models
    from alibabacloud_modelstudio20260210 import models as ms_models
    from alibabacloud_modelstudio20260210.client import Client
except ImportError:  # pragma: no cover
    print(
        "缺少依赖，请先执行: pip install -r requirements.txt",
        file=sys.stderr,
    )
    sys.exit(1)

# 真正干活的代码已经下沉到 bailian_cost 包（看板与记账接口共用同一份实现），
# 这里只保留命令行的薄封装，保证两边口径完全一致。
try:
    from bailian_cost.collectors.modelstudio import (
        _filter,
        build_client,
        fetch_overview,
        fetch_trend,
    )
    from bailian_cost.models import LEDGER_FIELDS
except ImportError:  # pragma: no cover
    print(
        "缺少 bailian_cost 包，请把 bailian_cost 目录与 bailian_billing.py 放在同一目录下。",
        file=sys.stderr,
    )
    sys.exit(1)

try:
    import bailian_accounts as accounts_mod
except ImportError:  # pragma: no cover
    accounts_mod = None


# --------------------------------------------------------------------------- #
# 通用工具
# --------------------------------------------------------------------------- #
def _get(obj: Any, name: str, default: Any = None) -> Any:
    """兼容 SDK 对象（属性）与 dict 两种形态。"""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _f(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# 账本（CSV）：按 (日期, 维度, 分组) 幂等更新，避免重复记账
# --------------------------------------------------------------------------- #

def upsert_ledger(path: str, rows: List[Dict[str, Any]]) -> int:
    existing: Dict[tuple, Dict[str, str]] = {}
    if os.path.exists(path):
        with open(path, "r", newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                key = (
                    r.get("date", ""),
                    r.get("account", ""),
                    r.get("dimension", ""),
                    r.get("group_key", ""),
                )
                existing[key] = r
    for r in rows:
        key = (r["date"], r.get("account", ""), r["dimension"], r["group_key"])
        existing[key] = {k: ("" if r.get(k) is None else str(r.get(k))) for k in LEDGER_FIELDS}
    out = sorted(
        existing.values(),
        key=lambda r: (
            r.get("date", ""),
            r.get("account", ""),
            r.get("dimension", ""),
            r.get("group_key", ""),
        ),
    )
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=LEDGER_FIELDS)
        w.writeheader()
        for r in out:
            w.writerow({k: r.get(k, "") for k in LEDGER_FIELDS})
    return len(out)


def trend_to_ledger_rows(
    trend: Dict[str, Any], dimension: str, account: str = ""
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for period in trend["resultByTime"]:
        if not period.get("details"):
            # 没有分组明细时，用周期总额记一笔
            rows.append(
                {
                    "date": period["date"],
                    "account": account,
                    "granularity": trend["granularity"],
                    "dimension": dimension,
                    "group_key": "TOTAL",
                    "group_name": "合计",
                    "amount": period.get("amount"),
                    "pretax_amount": period.get("pretaxAmount"),
                    "tax_amount": period.get("taxAmount"),
                    "currency": period.get("currency"),
                }
            )
            continue
        for d in period["details"]:
            rows.append(
                {
                    "date": period["date"],
                    "account": account,
                    "granularity": trend["granularity"],
                    "dimension": dimension,
                    "group_key": d.get("key"),
                    "group_name": d.get("name"),
                    "amount": d.get("amount"),
                    "pretax_amount": d.get("pretaxAmount"),
                    "tax_amount": d.get("taxAmount"),
                    "currency": period.get("currency"),
                }
            )
    return rows


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def parse_filter(items: Optional[List[str]]) -> Optional[List[tuple]]:
    if not items:
        return None
    out = []
    for it in items:
        if "=" not in it:
            sys.exit(f"--filter 格式应为 CODE=v1,v2，收到: {it}")
        code, values = it.split("=", 1)
        out.append((code.strip(), [v.strip() for v in values.split(",") if v.strip()]))
    return out


def main() -> None:
    p = argparse.ArgumentParser(
        description="百炼（Model Studio）账单拉取 / 自动记账",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "mode",
        choices=["overview", "trend", "accounts"],
        help="overview=某月总览, trend=时间范围趋势, accounts=列出已配置的账号",
    )
    p.add_argument("--month", help="账期 YYYY-MM（overview 必填）")
    p.add_argument("--start", help="开始日期 YYYY-MM-DD（trend 必填）")
    p.add_argument("--end", help="结束日期 YYYY-MM-DD（trend 必填）")
    p.add_argument("--granularity", default="DAY", choices=["DAY", "MONTH"], help="trend 粒度，默认 DAY")
    p.add_argument(
        "--group-by",
        default="MAAS_TYPE",
        help="分组维度: MAAS_TYPE|BASE_MODEL|API_KEY_ID|WORKSPACE_ID|FEE_TYPE|CHARGE_TYPE|BUSINESS_REGION|SERVICE_SITE|ARTICLE_CODE",
    )
    p.add_argument("--filter", action="append", help="过滤条件 CODE=v1,v2，可重复")
    p.add_argument("--top-num", type=int, default=20, help="返回分组数 1~20，默认 20")
    p.add_argument("--region", default=None, help="地域，默认 cn-beijing（账号配置里可单独指定）")
    p.add_argument("--endpoint", default=None, help="自定义接入点")
    p.add_argument("--locale", default="zh-CN", choices=["zh-CN", "en-US"])
    p.add_argument("--include-history", action="store_true", help="同时查询历史区间（2026-04-01 之前）")
    p.add_argument("--ledger", help="把 trend 结果写入/更新该 CSV 账本")
    p.add_argument("--json", action="store_true", help="输出原始 JSON")

    g = p.add_argument_group("账号")
    g.add_argument(
        "--accounts-file",
        default=accounts_mod.DEFAULT_ACCOUNTS_FILE if accounts_mod else "accounts.json",
        help="账号配置文件路径，默认 ./accounts.json",
    )
    g.add_argument("--account", help="使用指定账号（accounts.json 里的账号名）")
    g.add_argument("--all-accounts", action="store_true", help="遍历 accounts.json 里的所有账号")
    g.add_argument("--init-accounts", action="store_true", help="生成 accounts.json 模板后退出")
    args = p.parse_args()

    if accounts_mod is None:  # pragma: no cover
        sys.exit("缺少 bailian_accounts.py，请与 bailian_billing.py 放在同一目录")

    # ---------------- 账号模式 ---------------- #
    if args.mode == "accounts":
        if args.init_accounts:
            try:
                path = accounts_mod.write_template(args.accounts_file)
            except accounts_mod.AccountError as e:
                sys.exit(str(e))
            print(f"已生成账号配置模板: {path}（请填写后编辑）")
            return
        try:
            cfg = accounts_mod.load_accounts_file(args.accounts_file)
        except accounts_mod.AccountError as e:
            sys.exit(str(e))
        accounts_mod.print_accounts(cfg, args.accounts_file)
        return

    # ---------------- 账号解析 ---------------- #
    try:
        cfg = accounts_mod.load_accounts_file(args.accounts_file)
    except accounts_mod.AccountError as e:
        sys.exit(str(e))

    targets: List[Dict[str, Any]] = []
    if args.all_accounts:
        if not cfg:
            sys.exit(f"--all-accounts 需要账号配置文件 {args.accounts_file}")
        for name in accounts_mod.account_names(cfg):
            spec = accounts_mod.get_account_spec(cfg, name)
            targets.append({"name": name, "spec": spec})
    elif args.account:
        if not cfg:
            sys.exit(
                f"未找到账号配置文件 {args.accounts_file}，无法使用 --account {args.account}。\n"
                f"先执行: python bailian_billing.py accounts --init"
            )
        spec = accounts_mod.get_account_spec(cfg, args.account)
        targets.append({"name": args.account, "spec": spec})
    else:
        default_name = accounts_mod.default_account_name(cfg)
        if default_name:
            spec = accounts_mod.get_account_spec(cfg, default_name)
            targets.append({"name": default_name, "spec": spec})
        else:
            # 没有账号配置：走官方默认凭证链（环境变量 / aliyun CLI profile / ECS RAM Role ...）
            targets.append({"name": "default", "spec": {}})

    dims = parse_filter(args.filter)
    results = []
    failed = 0

    for t in targets:
        name = t["name"]
        spec = t["spec"]
        region = args.region or spec.get("region") or "cn-beijing"
        endpoint = args.endpoint or spec.get("endpoint")
        try:
            cred = accounts_mod.resolve_credentials(spec, name) if spec else None
        except accounts_mod.AccountError as e:
            print(f"[{name}] 凭证不可用: {e}", file=sys.stderr)
            failed += 1
            continue

        client = build_client(region=region, endpoint=endpoint, cred=cred)

        if args.mode == "overview":
            if not args.month:
                sys.exit("overview 模式需要 --month YYYY-MM")
            data = fetch_overview(
                client,
                month=args.month,
                group_by=args.group_by,
                top_num=args.top_num,
                locale=args.locale,
                region_id=region,
                dimensions=dims,
            )
        else:
            if not (args.start and args.end):
                sys.exit("trend 模式需要 --start / --end YYYY-MM-DD")
            data = fetch_trend(
                client,
                start=args.start,
                end=args.end,
                granularity=args.granularity,
                group_by=args.group_by,
                top_num=args.top_num,
                locale=args.locale,
                region_id=region,
                dimensions=dims,
                include_history=args.include_history,
            )
            if args.ledger:
                rows = trend_to_ledger_rows(data, args.group_by, name)
                total = upsert_ledger(args.ledger, rows)
                print(f"[{name}] 账本已更新: {args.ledger}（共 {total} 行）", file=sys.stderr)

        results.append({"account": name, "region": region, "data": data})

    if failed:
        sys.exit(f"{failed} 个账号失败")

    if args.json:
        print(json.dumps(results[0]["data"] if len(results) == 1 else results, ensure_ascii=False, indent=2))
        return

    for item in results:
        data = item["data"]
        if args.mode == "overview":
            cur = data.get("currency")
            print(f"[{item['account']}] 账期 {data['billMonth']}  分组维度 {data['groupBy']}  币种 {cur}")
            print(
                f"  总消费金额: {data.get('totalAmount')}  "
                f"(不含税 {data.get('pretaxAmount')} / 税 {data.get('taxAmount')})"
            )
            for g in data["groups"]:
                print(f"  - {g['key']} ({g['name']}): {g['amount']}  {g.get('percentage')}")
        else:
            t = data["costTotals"]
            print(
                f"[{item['account']}] {data['timePeriod']['start']} ~ {data['timePeriod']['end']}  "
                f"粒度 {data['granularity']}  合计 {t.get('amount')} {t.get('currency')}  "
                f"(不含税 {t.get('pretaxAmount')})"
            )
            for r in data["resultByTime"]:
                print(f"  {r['date']}: {r['amount']} {r.get('currency') or ''}")
                for d in r["details"]:
                    print(f"      {d['key']} ({d['name']}): {d['amount']}")


if __name__ == "__main__":
    main()
