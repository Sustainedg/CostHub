# -*- coding: utf-8 -*-
"""按顺序运行全部 10 个演示脚本（每个脚本独立进程）。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main() -> int:
    demos = sorted(
        p for p in HERE.glob("demo[0-9][0-9]_*.py") if p.name != "run_all.py"
    )
    failed = []
    for demo in demos:
        print(f"\n>>> {demo.name}")
        code = subprocess.call([sys.executable, str(demo)], cwd=str(HERE.parent))
        if code != 0:
            failed.append((demo.name, code))
    print("\n" + "=" * 70)
    if failed:
        print("失败:", failed)
        return 1
    print(f"全部 {len(demos)} 个演示通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
