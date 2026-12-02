#!/usr/bin/env python3
"""为已停写的离线 owner 副本执行 tool_result_blob.v1 降级预览或受控还原（源码入口薄包装）。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_py_agent.cli.prepare_runtime_db_rollback import (
    build_parser,
    main,
    prepare_runtime_db_rollback,
)

__all__ = ["build_parser", "main", "prepare_runtime_db_rollback"]

if __name__ == "__main__":
    raise SystemExit(main())
