#!/usr/bin/env python3
"""从生产数据生成本地隔离的历史压测夹具。"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

if __package__:
    from .prod_scale_fixture.build import build, capture_sealed_shards
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from scripts.prod_scale_fixture.build import build, capture_sealed_shards


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path.home() / ".my-agent",
                        help="原始 home 或已隔离的静止生产快照")
    parser.add_argument("--destination", type=Path, required=True, help="全新隔离目录")
    parser.add_argument("--scale", type=int, choices=(1, 2, 5, 10), required=True,
                        help="1 保留已捕获的原始状态，2/5/10 生成去活动化放大夹具")
    parser.add_argument("--allow-portable-copy", action="store_true", help="显式允许非 APFS 的普通复制")
    parser.add_argument("--max-tree-entries", type=int, default=499_999, help="隔离扫描条目限额，耗尽时拒绝发表")
    parser.add_argument("--sealed-shard-plan", type=Path,
                        help="使用显式封存分片计划分轮捕获 1×；重跑相同命令继续")
    parser.add_argument("--shards-per-pass", type=int, default=1, help="封存模式每轮最多提交的分片")
    parser.add_argument("--allow-partial", action="store_true", help="诊断缺失的数据族，产物不满足全库压测")
    parser.add_argument("--sanitized-execution", action="store_true", help="生成去活动化的 1× 执行夹具")
    parser.add_argument("--owner", action="append", default=[], help="仅选择源下受信 owner 相对路径，可重复")
    parser.add_argument("--require-owner", action="append", default=[], help="验证指定的源 owner，可重复")
    args = parser.parse_args()
    if args.sealed_shard_plan and (args.scale != 1 or args.sanitized_execution or args.require_owner):
        parser.error("--sealed-shard-plan 只接受原始 1× 捕获；用 --owner 声明封存范围")
    os.umask(0o077)
    try:
        if args.sealed_shard_plan:
            report = capture_sealed_shards(
                args.source, args.destination, args.sealed_shard_plan, owners=args.owner,
                portable=args.allow_portable_copy, allow_partial=args.allow_partial,
                max_tree_entries=args.max_tree_entries, shards_per_pass=args.shards_per_pass,
                log=lambda note: print(note, file=sys.stderr, flush=True),
            )
            if report["status"] == "in_progress":
                print(json.dumps(report, sort_keys=True))
                return 0
            print(f"{args.destination}/prod-scale-manifest.json，封存 1×")
            return 0
        report = build(
            args.source, args.destination, args.scale,
            portable=args.allow_portable_copy, allow_partial=args.allow_partial,
            owners=args.owner, required_owners=args.require_owner,
            max_tree_entries=args.max_tree_entries, sanitized_execution=args.sanitized_execution,
            log=lambda note: print(note, file=sys.stderr, flush=True),
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"FIXTURE_BUILD_FAILED {type(exc).__name__} {exc}。目标目录未发布。", file=sys.stderr)
        return 1
    print(f"{args.destination}/prod-scale-manifest.json，放大倍数 {report['scale']}，"
          f"证据等级 {report['acceptance']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
