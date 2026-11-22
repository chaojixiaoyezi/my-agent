"""owner 子代理容量投影里“无人监管残留占用”的只读合同，维护写方与 status 读方共用（RF-W8）。

只依赖标准库：status 不必为读这几行而加载子代理持久化栈。
"""

from __future__ import annotations

from pathlib import Path

# 容量投影库在 owner 工作区下的固定位置与文件名。
OWNER_CAPACITY_DATABASE_NAME = "capacity.sqlite3"
# 维护核实某项目仍有无人监管的活跃占用后写在 projects.issue 上的问题码。
UNSUPERVISED_ACTIVE_RUNS_ISSUE = "unsupervised_active_runs"
# 无人监管告警与 status 逐个列出的运行 ID 上限（个），其余只计数。
UNSUPERVISED_LISTED_IDS = 8


def owner_capacity_directory(owner_workspace_dir) -> Path:
    """返回 owner 容量投影目录（库存、预留账本与投影库所在处）。"""
    return Path(owner_workspace_dir) / "runtime" / "services" / "subagent_capacity"


# LLM: 只在调用方已开的只读事务里查询；列出的是被标记项目的全部活跃占用，按项目名/运行 ID 有界排序。
# 函数用途: 汇总被标记为无人监管的项目数、活跃占用数与前若干个“项目名/运行 ID”。
def read_unsupervised_residual(db) -> dict:
    joined = "FROM projects p JOIN occupancy o ON o.project=p.path AND o.active=1 WHERE p.issue=?"
    projects, runs = db.execute(
        f"SELECT count(DISTINCT p.path),count(*) {joined}", (UNSUPERVISED_ACTIVE_RUNS_ISSUE,),
    ).fetchone()
    listed = db.execute(f"SELECT p.path,o.run_id {joined} ORDER BY p.path,o.run_id LIMIT ?",
                        (UNSUPERVISED_ACTIVE_RUNS_ISSUE, UNSUPERVISED_LISTED_IDS)).fetchall()
    return {"projects": projects, "active_runs": runs,
            "run_ids": [f"{Path(path).parent.name}/{run_id}" for path, run_id in listed]}
