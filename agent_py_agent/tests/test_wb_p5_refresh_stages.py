"""WB-P5 #7：RecoveryPendingIndex.refresh 的分段计时。

维护段守卫用 collect_segment_stages() 收集段内各阶段毫秒数；refresh 的快照读、目录页、新键查询、逐键 lstat、
只读复核与写事务各记一个阶段名，慢段日志据此区分目录页、lstat 与 SQLite 读写。计时不改刷新结果。
"""
from __future__ import annotations

import json

from agent_py_agent.agent.gateway_parts import recovery_pending_index as pending
from agent_py_agent.agent.gateway_parts.loop_health import collect_segment_stages
from agent_py_agent.agent.user_space import kept_files

_STAGES = {"refresh_snapshot", "refresh_dir_page", "refresh_fresh_lookup", "refresh_stamps", "refresh_recheck",
           "refresh_commit"}


def _receipt(directory, name):
    path = directory / f"{name}.json"
    path.write_text(json.dumps({"id": name}), encoding="utf-8")
    return path


# 函数用途: 在一个新根目录下准备两份回执（一份有写前登记），返回索引与目录。
def _prepared(root):
    directory = root / "input_receipts"
    directory.mkdir(parents=True)
    pending.record_canonical_change(directory / "one.json")
    _receipt(directory, "one")
    _receipt(directory, "two")
    return pending.RecoveryPendingIndex(root), directory


def test_refresh_records_sub_stage_timings_inside_a_segment(tmp_path):
    with kept_files.writable_process_scope(False):
        index, directory = _prepared(tmp_path / "timed")
        seen: list[set[str]] = []
        timed = []
        for _ in range(3):
            with collect_segment_stages() as stages:
                timed.append(index.refresh("receipt", directory))
            assert set(stages) <= _STAGES
            assert all(value >= 0.0 for value in stages.values())
            seen.append(set(stages))

        # 第一次：读快照、扫目录页、查新键、逐键 lstat、写事务登记新发现；之后走只读复核路径。
        assert {"refresh_snapshot", "refresh_dir_page", "refresh_fresh_lookup", "refresh_stamps",
                "refresh_commit"} <= seen[0]
        assert set().union(*seen) == _STAGES
        assert any("refresh_recheck" in stages for stages in seen[1:])

        # 收集作用域外同样的三次刷新：结果与计时时逐次一致（计时不改读写顺序与结果）。
        plain_index, plain_directory = _prepared(tmp_path / "plain")
        plain = [plain_index.refresh("receipt", plain_directory) for _ in range(3)]
        assert [[(key, pending_flag) for key, _version, pending_flag in rows] for rows in plain] == [
            [(key, pending_flag) for key, _version, pending_flag in rows] for rows in timed]
