"""普通本户投影写连接：真正借用热连接或完整创建、归还冷连接。"""

import os

import pytest

from agent_py_agent.agent.gateway_parts import recovery_pending_index
from agent_py_agent.agent.io.sqlite_pool import sqlite_capacity_class


def assert_projection_write_admission_cost(db_path, monkeypatch):
    depth = len(db_path.parent.parts)
    assert depth >= 11
    counts = {"open": 0, "fstatat": 0}
    admission = []
    orig_open, orig_stat = os.open, os.stat
    checkout = recovery_pending_index.checkout_budgeted_writer

    def spy_open(path, flags, mode=0o777, *, dir_fd=None):
        counts["open"] += 1
        return orig_open(path, flags, mode, dir_fd=dir_fd)

    def spy_stat(path, *args, dir_fd=None, follow_symlinks=True, **kwargs):
        if dir_fd is not None and not isinstance(path, int):
            counts["fstatat"] += 1
        return orig_stat(path, *args, dir_fd=dir_fd, follow_symlinks=follow_symlinks, **kwargs)

    def observe_checkout(*args, **kwargs):
        admission.append(counts.copy())
        return checkout(*args, **kwargs)

    with monkeypatch.context() as counters:
        counters.setattr(os, "open", spy_open)
        counters.setattr(os, "stat", spy_stat)
        counters.setattr(recovery_pending_index, "checkout_budgeted_writer", observe_checkout)
        with recovery_pending_index.private_projection_connection(db_path) as conn:
            assert conn.execute("SELECT v FROM items").fetchone() == (9,)

    # CUT2 省的是初次复核和锁叶出生前的重复父链；冷租约的连接前后及退休复核照常执行。
    setup, = admission
    assert setup["fstatat"] <= depth + 2 and setup["open"] <= depth + 6, (
        f"expected initial verify() skip + parent_fd lock birth, got {setup} for depth={depth}"
    )


@pytest.mark.parametrize("lane", ["ordinary", "control"])
def test_projection_writer_admission_syscalls(tmp_path, monkeypatch, lane):
    db_path = tmp_path / "owner" / "workspace" / "runtime" / "proj" / "sub" / "state.sqlite3"
    # 控制车道按生产额度合同归还即关闭；不改池或权限，不依赖同一批其它用例填满缓存。
    with sqlite_capacity_class(lane):
        with recovery_pending_index.private_projection_connection(db_path) as conn:
            conn.execute("CREATE TABLE items(v INTEGER)")
            conn.execute("INSERT INTO items VALUES (9)")
        assert_projection_write_admission_cost(db_path, monkeypatch)
