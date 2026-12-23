# LLM: 轻量只读合同，仅供 cli status 和 IM /status 读维护写下的 unsupervised_active_runs；
#   不得引入 subagents.services.persistence，保持冷启动和只读契约。
# 模块用途: 统一 owner 容量残留（unsupervised_active_runs）的库名、目录与只读查询，消除两处漂移。
from __future__ import annotations

from pathlib import Path

OWNER_CAPACITY_DATABASE_NAME = "capacity.sqlite3"
OWNER_CAPACITY_V2_DATABASE_NAME = "capacity.v2.sqlite3"
UNSUPERVISED_ACTIVE_RUNS_ISSUE = "unsupervised_active_runs"
UNSUPERVISED_LISTED_IDS = 8


# LLM: 唯一路径公式：owner 容量投影固定放在 owner 工作区下 .my-agent/subagent_capacity，不扫其它目录。
# 函数用途: 返回该 owner 容量投影目录。
def owner_capacity_directory(owner_workspace_dir: str | Path) -> Path:
    return Path(owner_workspace_dir) / ".my-agent" / "subagent_capacity"


# LLM: 只在已持只读事务的 SQLite 连接上查 projects 与 occupancy；按 cap_prefixed 切统一运行库/v2 库或旧库表名。
# 函数用途: 统计被标为 unsupervised_active_runs 的项目数、仍占名额的活跃运行数和最多 8 条运行编号。
def read_unsupervised_residual(db, *, cap_prefixed: bool = False) -> dict:
    projects_table = "cap_projects" if cap_prefixed else "projects"
    occupancy_table = "cap_occupancy" if cap_prefixed else "occupancy"
    row = db.execute(
        f"SELECT COUNT(DISTINCT p.path), COUNT(o.run_id) "
        f"FROM {projects_table} p JOIN {occupancy_table} o ON o.project=p.path AND o.active=1 "
        f"WHERE p.issue=?",
        (UNSUPERVISED_ACTIVE_RUNS_ISSUE,),
    ).fetchone()
    ids = db.execute(
        f"SELECT o.run_id FROM {projects_table} p JOIN {occupancy_table} o "
        f"ON o.project=p.path AND o.active=1 WHERE p.issue=? "
        f"ORDER BY o.updated_at ASC, o.run_id ASC LIMIT ?",
        (UNSUPERVISED_ACTIVE_RUNS_ISSUE, UNSUPERVISED_LISTED_IDS),
    ).fetchall()
    return {
        "projects": int(row[0] or 0) if row is not None else 0,
        "active_runs": int(row[1] or 0) if row is not None else 0,
        "run_ids": [str(item[0]) for item in ids],
    }


# LLM: 统一只读入口：owner 路径优先读统一运行库 runtime.db 的 cap_* 表（已激活 owner_capacity_index 时），
#   否则按 capacity.v2.sqlite3 -> capacity.sqlite3 顺序只读检查，不创建库、不加载子代理持久层。
# 函数用途: 读取该 owner 无人监管的活跃容量残留；库未建时返回 None。
def read_owner_unsupervised_residual(
    owner_workspace_dir: str | Path,
    *,
    blocking: bool = False,
    deadline: float | None = None,
    source_out: list[Path] | None = None,
) -> dict | None:
    import os
    import stat
    import time

    from ..io.readonly_sqlite import readonly_sqlite_connection
    from ..user_space import kept_files
    from ..user_space.kept_file_families import extract_user_owner_root

    directory = owner_capacity_directory(owner_workspace_dir)
    extracted = extract_user_owner_root(Path(os.path.abspath(directory)).parts)
    if extracted is not None:
        runtime_db = kept_files.db_path_for_root(extracted[0], "user")
        try:
            mode = runtime_db.stat().st_mode
        except FileNotFoundError:  # absent: 该 owner 尚未创建统一运行库文件。
            mode = None
        if mode is not None and stat.S_ISREG(mode):
            if source_out is not None:
                source_out.append(runtime_db)
            with readonly_sqlite_connection(
                runtime_db, blocking=blocking, deadline=deadline, stable_wal_snapshot=True,
            ) as connection:
                if deadline is not None:
                    connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                try:
                    connection.execute("BEGIN")
                    has_families = connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families'",
                    ).fetchone() is not None
                    if has_families:
                        fam = connection.execute(
                            "SELECT enabled FROM kept_families WHERE family='owner_capacity_index'",
                        ).fetchone()
                        if fam is not None and int(fam[0]) == 1:
                            return read_unsupervised_residual(connection, cap_prefixed=True)
                finally:
                    if deadline is not None:
                        connection.set_progress_handler(None, 0)
                    connection.rollback()

    for path, cap_prefixed in (
        (directory / OWNER_CAPACITY_V2_DATABASE_NAME, True),
        (directory / OWNER_CAPACITY_DATABASE_NAME, False),
    ):
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:  # absent: 该独立容量库文件尚未创建或未迁移。
            continue
        if not stat.S_ISREG(mode):
            continue
        if source_out is not None:
            source_out.append(path)
        with readonly_sqlite_connection(
            path, blocking=blocking, deadline=deadline, stable_wal_snapshot=True,
        ) as connection:
            if deadline is not None:
                connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            try:
                connection.execute("BEGIN")
                return read_unsupervised_residual(connection, cap_prefixed=cap_prefixed)
            finally:
                if deadline is not None:
                    connection.set_progress_handler(None, 0)
                connection.rollback()
    return None
