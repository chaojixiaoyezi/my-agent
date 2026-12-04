#!/usr/bin/env python3
"""从生产数据生成本地隔离的历史压测夹具。"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

if __package__:
    from .prod_scale_fixture.build import build
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from scripts.prod_scale_fixture.build import build


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path.home() / ".my-agent",
                        help="原始 home 或已隔离的静止生产快照")
    parser.add_argument("--destination", type=Path, required=True, help="全新隔离目录")
    parser.add_argument("--scale", type=int, choices=(1, 2, 5, 10), required=True,
                        help="1 用于生成供兼容性检查的隔离副本，2/5/10 放大")
    parser.add_argument("--allow-portable-copy", action="store_true", help="显式允许非 APFS 的普通复制")
    parser.add_argument("--allow-partial", action="store_true", help="诊断缺失的数据族，产物不满足全库压测")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        report = build(
            args.source, args.destination, args.scale,
            portable=args.allow_portable_copy, allow_partial=args.allow_partial,
            log=lambda note: print(note, file=sys.stderr, flush=True),
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"FIXTURE_BUILD_FAILED {type(exc).__name__} {exc}。目标目录未发布。", file=sys.stderr)
        return 1
    print(f"{args.destination}/prod-scale-manifest.json，放大倍数 {report['scale']}，"
          f"未覆盖数据族 {report['missing_families']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
