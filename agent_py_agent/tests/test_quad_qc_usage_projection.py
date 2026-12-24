"""QC：投影候选库按增量回收建出（Q-19）。

注：原 Q-07（.owner-usage-index.sqlite3 中 archives.sha256 列）对应的独立属主用量小库已在 d2f4bc2c7 退役，
账本单表迁移、封存段摘要核对与退回 1208 现由 test_fc_g121_usage.py 覆盖。
"""
from __future__ import annotations

import sqlite3
from contextlib import closing

from agent_py_agent.agent.io import sqlite_recovery


# 函数用途: 可重建投影的候选库按增量回收建出（auto_vacuum=2，不再永久 auto_vacuum=0）。
def test_q19_projection_candidate_keeps_incremental_auto_vacuum_after_schema_install(tmp_path):
    candidate = tmp_path / "candidate.db"
    sqlite_recovery._build_projection_candidate(candidate)
    with closing(sqlite3.connect(candidate)) as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone() == (2,)
