#!/usr/bin/env python3
"""为已停写的离线 owner 副本执行 tool_result_blob.v1 降级预览或受控还原。"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path

from ..agent.runtime_db.rollback_tool_results import prepare_runtime_db_rollback
from .bootstrap import configure_stdio


def build_parser() -> argparse.ArgumentParser:
    """构造离线 runtime.db 回退准备命令的参数解析器。"""
    parser = argparse.ArgumentParser(
        description="离线预览或按主键分页还原 runtime.db 中的 tool_result_blob.v1 外置工具结果。",
    )
    parser.add_argument(
        "--owner-home",
        type=Path,
        required=True,
        help="已停写的离线 owner 副本目录路径（必须包含 runtime.db）",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="执行页级原子还原并在全表核对通过后恢复原 schema_generation（默认仅只读预览）",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="本次最多处理的页数（不指定则处理全部剩余页）",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=None,
        help="每页处理的主键条数（默认沿用 retention_scan_slice_entries）",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=None,
        help="本次处理的近似字节预算上限（可选）",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """解析参数、调用 prepare_runtime_db_rollback 并输出 JSON 回执。"""
    configure_stdio()
    args = build_parser().parse_args(argv)

    budget: dict[str, int] = {}
    if args.max_pages is not None:
        budget["max_pages"] = args.max_pages
    if args.page_size is not None:
        budget["page_size"] = args.page_size
    if args.max_bytes is not None:
        budget["max_bytes"] = args.max_bytes

    receipt = prepare_runtime_db_rollback(
        args.owner_home,
        budget=budget or None,
        apply=bool(args.apply),
    )
    print(json.dumps(receipt, ensure_ascii=False))
    return 2 if receipt.get("state") == "refused" else 0


__all__ = ["build_parser", "main", "prepare_runtime_db_rollback"]

if __name__ == "__main__":
    raise SystemExit(main())
