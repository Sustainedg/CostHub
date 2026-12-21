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
import importlib.util
import json
import os
import sys
from typing import Any, Dict, List, Optional

# 只探测依赖是否可用，实际调用都委托给 bailian_cost.collectors.modelstudio。
# 用 find_spec 探测而不是 import：避免为了「检查存在」而引入未使用的模块名。
_REQUIRED_MODULES = ("alibabacloud_tea_openapi", "alibabacloud_modelstudio20260210")
_missing = [m for m in _REQUIRED_MODULES if importlib.util.find_spec(m) is None]
if _missing:  # pragma: no cover
    print(
        f"缺少依赖 {', '.join(_missing)}，请先执行: pip install -r requirements.txt",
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
    from bailian_cost.models import (
        GRANULARITY_NAMES,
        LEDGER_FIELDS,
        period_label,
    )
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
# 账本（CSV）：业务视角，按 (渠道, 账号, Key, 业务类型, 名称, 数据口径, 日期) 幂等更新
# 「数据口径 + 日期」进唯一键：月记录挂在当月 1 号，不带口径会和某一天的数据混淆。
# --------------------------------------------------------------------------- #
LEDGER_KEY = (
    "channel", "account", "api_key", "maas_type", "name",
    "granularity_name", "period_label",
)


def _ledger_key(r: Dict[str, Any]) -> tuple:
    return tuple(str(r.get(k, "") or "") for k in LEDGER_KEY)


def upsert_ledger(path: str, rows: List[Dict[str, Any]]) -> int:
    existing: Dict[tuple, Dict[str, str]] = {}
    if os.path.exists(path):
        with open(path, "r", newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                existing[_ledger_key(r)] = r
    for r in rows:
        existing[_ledger_key(r)] = {
            k: ("" if r.get(k) is None else str(r.get(k))) for k in LEDGER_FIELDS
        }
    out = sorted(existing.values(), key=_ledger_key)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=LEDGER_FIELDS)
        w.writeheader()
        for r in out:
            w.writerow({k: r.get(k, "") for k in LEDGER_FIELDS})
    return len(out)


def trend_to_ledger_rows(
    trend: Dict[str, Any], dimension: str, account: str = "", channel: str = "阿里云"
) -> List[Dict[str, Any]]:
    """把 trend 响应转成业务账本行。

    每行都带「数据口径 + 日期」：日数据就是当天，月数据是整月汇总
    （挂在当月 1 号，label 写明截止到月底），避免两种口径混在一起看不清。
    dimension 决定这一列填到哪个业务字段：API_KEY_ID -> Key，
    MAAS_TYPE -> 业务类型，其它维度 -> 名称。
    """
    granularity = (trend.get("granularity") or "DAY").upper()
    buckets: Dict[tuple, Dict[str, Any]] = {}

    def add(period: Dict[str, Any], detail: Dict[str, Any]) -> None:
        key = str(detail.get("key") or "")
        name = detail.get("name") or key
        row = {
            "channel": channel,
            "account": account,
            "api_key": "",
            "maas_type": "",
            "name": name,
            "granularity_name": GRANULARITY_NAMES.get(granularity, granularity),
            "period_label": period_label(period.get("date") or "", granularity),
            "amount": 0.0,
            "tax_amount": 0.0,
        }
        if dimension == "API_KEY_ID":
            row["api_key"] = key
        elif dimension == "MAAS_TYPE":
            row["maas_type"] = name
        bkey = _ledger_key(row)
        b = buckets.setdefault(bkey, row)
        b["amount"] += float(detail.get("amount") or 0)
        b["tax_amount"] += float(detail.get("taxAmount") or 0)

    for period in trend["resultByTime"]:
        if not period.get("details"):
            add(period, {"key": "TOTAL", "name": "合计",
                         "amount": period.get("amount"),
                         "taxAmount": period.get("taxAmount")})
            continue
        for d in period["details"]:
            add(period, d)
    return [buckets[k] for k in sorted(buckets)]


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
        if not cfg or not accounts_mod.account_names(cfg):
            sys.exit(
                f"没有可采集的账号：请先在 {args.accounts_file} 中添加，"
                f"或执行 python bailian_billing.py accounts --init-accounts 生成模板"
            )
        for name in accounts_mod.account_names(cfg):
            spec = accounts_mod.get_account_spec(cfg, name)
            targets.append({"name": name, "spec": spec})
    elif args.account:
        if not cfg:
            sys.exit(
                f"未找到账号配置文件 {args.accounts_file}，无法使用 --account {args.account}。\n"
                f"先执行: python bailian_billing.py accounts --init-accounts"
            )
        spec = accounts_mod.get_account_spec(cfg, args.account)
        targets.append({"name": args.account, "spec": spec})
    else:
        default_name = accounts_mod.default_account_name(cfg)
        if not default_name:
            sys.exit(
                f"没有可采集的账号：请先在 {args.accounts_file} 中添加，"
                f"或执行 python bailian_billing.py accounts --init-accounts 生成模板"
            )
        spec = accounts_mod.get_account_spec(cfg, default_name)
        targets.append({"name": default_name, "spec": spec})

    dims = parse_filter(args.filter)
    results = []
    failed = 0

    for t in targets:
        name = t["name"]
        spec = t["spec"]
        region = args.region or spec.get("region") or "cn-beijing"
        endpoint = args.endpoint or spec.get("endpoint")
        try:
            # 账号存在但没配凭证方式时直接报错，不静默走官方默认凭证链
            if not spec:
                raise accounts_mod.AccountError(
                    f"账号 '{name}' 未配置凭证：请在 {args.accounts_file} 里为该账号"
                    f"选择凭证方式（ak_env / access_key_id / profile / credentials_file）"
                )
            cred = accounts_mod.resolve_credentials(spec, name)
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
