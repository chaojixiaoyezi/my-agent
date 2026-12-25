# LLM: 老版本在构造 Agent 时给每个人都建过子代理和协作的库，多数人从没用过。这里只回答“里面有没有东西”，不建、不改、不删。
#   读不了的一律当有东西，由照旧打开它的地方报出原来的错误；这种回答不记，下次再看。
# 模块用途: 认出老版本留下的空库，让它和从没建过一样，不必每次都打开。
"""老版本留下的空库，和从没建过一样。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from ..common import step_looks
from ..common.settled_files import settled_answer
from .readonly_sqlite import ProjectionReadUnavailableError, readonly_sqlite_connection


# 函数用途: 库里除了 bookkeeping 那几张记账用的表，是不是一行都没有；库不在也算。文件没变过就用上次的回答，不再打开。
def holds_nothing(path: Path, *, bookkeeping: frozenset[str]) -> bool:
    info = step_looks.entry(path)
    if info is None:
        return True

    def look() -> bool:
        # 老版本建的文件夹有的是 0755；这里只看有没有行，不因此当作读不了。
        with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True, require_private_directory=False) as db:
            names = [name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            # 一张表都没有的是建到一半停下的，不算“没用过”：照旧打开，把它建全。
            return bool(names) and all(db.execute(f'SELECT 1 FROM "{name}" LIMIT 1').fetchone() is None
                                       for name in names if name not in bookkeeping)

    try:
        return settled_answer(f"holds only {sorted(bookkeeping)} {path}", (path, f"{path}-wal"), look, first=info)
    except (OSError, sqlite3.Error, ProjectionReadUnavailableError):  # keep: 读不了就说不准，照旧打开，由那里报出原来的错误
        return False
