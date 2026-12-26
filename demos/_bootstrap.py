# -*- coding: utf-8 -*-
"""CostHub 演示脚本共用引导。

只做三件事：把仓库根目录加入 sys.path、为每个演示准备隔离的临时目录与
独立 SQLite 数据库、提供构造 RawRecord 与打印断言的小工具。

所有演示只读写 ``demos/out/<demo 名>/``（已被 ``.gitignore`` 的 ``out/``
规则忽略），不会触碰仓库根目录的真实 ``config.json`` / ``accounts.json``，
也不需要任何真实凭证。
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from costhub.core.models import (  # noqa: E402
    RECORD_TYPE_DETAIL,
    RECORD_TYPE_TOTAL,
    RawRecord,
)
from costhub.hub import ExpenseHub  # noqa: E402

OUT_ROOT = Path(__file__).resolve().parent / "out"


def fresh_dir(name: str) -> Path:
    """清空并创建 ``demos/out/<name>`` 目录，返回其路径。"""
    path = OUT_ROOT / name
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def make_hub(workdir: Path, **config_extra: Any) -> ExpenseHub:
    """在 ``workdir`` 下创建隔离的 Hub（独立数据库与归档目录）。"""
    config: Dict[str, Any] = {"archive_dir": str(workdir / "archive")}
    config.update(config_extra)
    return ExpenseHub(db_path=str(workdir / "costhub.db"), config=config)


def make_raw(**kwargs: Any) -> RawRecord:
    """构造一条演示用 RawRecord（默认 aliyun_bailian / demo-a / 2026-12-01 / CNY）。"""
    base: Dict[str, Any] = {
        "connector": "aliyun_bailian",
        "vendor": "aliyun_bailian",
        "account": "demo-a",
        "occurred_at": "2026-12-01",
        "amount": 10.0,
        "currency": "CNY",
        "granularity": "DAY",
        "record_type": RECORD_TYPE_DETAIL,
    }
    base.update(kwargs)
    if "source" in base:
        base["connector"] = base.pop("source")
    return RawRecord(**base)


def title(text: str) -> None:
    print("\n" + "=" * 70)
    print(text)
    print("=" * 70)


def step(text: str) -> None:
    print(f"\n─ {text}")


def expect(condition: bool, message: str) -> None:
    """校验演示结论；失败抛 AssertionError 让脚本以非零退出。"""
    if not condition:
        raise AssertionError(f"演示断言失败: {message}")
    print(f"  [OK] {message}")


__all__ = [
    "OUT_ROOT",
    "RECORD_TYPE_DETAIL",
    "RECORD_TYPE_TOTAL",
    "ROOT",
    "ExpenseHub",
    "RawRecord",
    "expect",
    "fresh_dir",
    "make_hub",
    "make_raw",
    "step",
    "title",
]
