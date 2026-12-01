# LLM: 只用真实文件锁/线程锁入口和计时诊断快照，不改生产时钟；慢持锁阈值按模块常量缩小以免测试真等 1 s。
# 模块用途: 验证会话任务/认领/目标锁分列标签，以及每次取锁量时长、只对慢持锁按调用点归因且归因有界。
from __future__ import annotations

import json
import threading
import time

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.concurrency import lock_order


# 函数用途: 取当前计时快照里的慢持锁归因行。
def _slow_rows():
    return lock_order._lock_timing_snapshot()["slow_holds"]


# LLM: 期望值独立按合同拼出：模块末段:函数:行号，超长时只从左侧截模块字符，函数名与行号完整保留。
# 函数用途: 计算某函数第 offset 行的期望归因调用点。
def _expected_site(function, offset):
    suffix = f":{function.__code__.co_firstlineno + offset}"
    site = f"test_wave_b_p4_lock_hold_attribution:{function.__name__}"
    return site[-(lock_order._MAX_TIMING_LABEL_CHARS - len(suffix)):] + suffix


# LLM: 三类会话目录必须各有静态标签，且标签与计时行都不含文件名或动态 ID。
# 函数用途: 验证任务链接、认领和目标锁不再并成同一个 DOMAIN:CONV_TASK。
def test_conversation_task_claim_goal_locks_have_distinct_static_labels(tmp_path, monkeypatch):
    lock_order.reset_for_tests()
    monkeypatch.setattr(lock_order, "_TIMING_SAMPLE_STRIDE", 1)
    paths = {
        "DOMAIN:CONV_TASK": tmp_path / "conversations" / "tasks" / "task-secret-1.json",
        "DOMAIN:CONV_CLAIM": tmp_path / "conversations" / ".ledger_archive" / "claims" / "claim-secret-2.json",
        "DOMAIN:CONV_GOAL": tmp_path / "conversations" / "goals" / "goal-secret-3.json",
    }
    try:
        for label, path in paths.items():
            assert lock_order._classify_path_domain(path) == label
            path.parent.mkdir(parents=True, exist_ok=True)
            with json_io.locked_json_path(path):
                pass
        snapshot = lock_order._lock_timing_snapshot()
        levels = {row["level"] for row in snapshot["rows"]}
        assert set(paths) <= levels
        serialized = json.dumps(snapshot)
        for secret in ("task-secret-1", "claim-secret-2", "goal-secret-3"):
            assert secret not in serialized
    finally:
        lock_order.reset_for_tests()


# LLM: 被测持锁点固定在本函数的 with 行，归因必须精确落到这里，而不是 json_io/contextlib 封装。
# 函数用途: 在会话任务锁内停留超过阈值。
def _hold_task_link_lock(path, seconds):
    with json_io.locked_json_path(path):  # 慢持锁归因应指向这一行
        time.sleep(seconds)


# LLM: 首次取锁消耗抽样位，第二次慢持锁不在分布样本里也必须被归因；快持锁不得新增任何归因行。
# 函数用途: 验证每次取锁都判定持锁时长，只把慢持锁按调用点计数。
def test_slow_hold_is_attributed_to_caller_site_while_fast_holds_record_nothing(tmp_path, monkeypatch):
    lock_order.reset_for_tests()
    assert lock_order._SLOW_HOLD_NS in lock_order._TIMING_UPPER_NS
    assert lock_order._SLOW_HOLD_NS == 1_000_000_000
    monkeypatch.setattr(lock_order, "_SLOW_HOLD_NS", 30_000_000)
    path = tmp_path / "conversations" / "tasks" / "task-secret-9.json"
    path.parent.mkdir(parents=True)
    try:
        for _ in range(40):
            with json_io.locked_json_path(path):
                pass
        assert _slow_rows() == []
        _hold_task_link_lock(path, 0.06)
        rows = _slow_rows()
        expected_site = _expected_site(_hold_task_link_lock, 1)
        assert expected_site.endswith(f":_hold_task_link_lock:{_hold_task_link_lock.__code__.co_firstlineno + 1}")
        assert {(row["level"], row["kind"], row["site"], row["count"]) for row in rows} == {
            ("DOMAIN:CONV_TASK", "file", expected_site, 1),
            ("DOMAIN:CONV_TASK", "thread", expected_site, 1),
        }
        assert all(row["max_ns"] >= 30_000_000 and row["total_ns"] == row["max_ns"] for row in rows)
        snapshot = lock_order._lock_timing_snapshot()
        assert snapshot["slow_hold_threshold_ns"] == 30_000_000
        assert {"sample_stride", "bucket_upper_ns", "rows"} <= set(snapshot)
        assert "task-secret-9" not in json.dumps(snapshot)
        assert str(tmp_path) not in json.dumps(snapshot)
        assert lock_order.lockdep_snapshot()["timing"]["slow_holds"] == rows
    finally:
        lock_order.reset_for_tests()


# LLM: 显式线程锁走 ordered_lock，同样按调用点归因；不同线程各自在线程内取调用帧。
# 函数用途: 验证多线程慢持锁分别归因到各自调用点并在快照中合并计数。
def test_slow_thread_lock_holds_from_many_threads_merge_per_site(monkeypatch):
    lock_order.reset_for_tests()
    monkeypatch.setattr(lock_order, "_SLOW_HOLD_NS", 20_000_000)
    lock = threading.Lock()

    # 函数用途: 在显式线程锁内停留超过阈值。
    def hold():
        with lock_order.ordered_lock("CUSTOM_DOMAIN", lock):
            time.sleep(0.03)

    try:
        threads = [threading.Thread(target=hold) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        rows = _slow_rows()
        assert [(row["level"], row["kind"], row["site"], row["count"]) for row in rows] == [
            ("CUSTOM_DOMAIN", "thread", _expected_site(hold, 1), 4),
        ]
    finally:
        lock_order.reset_for_tests()


# LLM: 动态标签再多，归因行每片也不超过既有键数上限，溢出折叠到 OTHER。
# 函数用途: 验证慢持锁归因结构有界。
def test_slow_hold_attribution_respects_per_shard_key_bound():
    lock_order.reset_for_tests()
    try:
        long_ago = time.monotonic_ns() - 3 * lock_order._SLOW_HOLD_NS
        for index in range(lock_order._MAX_TIMING_KEYS_PER_SHARD_COUNT + 16):
            lock_order.record_lock_timing(f"DYN_{index}", "thread", long_ago, long_ago)
        rows = _slow_rows()
        assert len(rows) <= lock_order._MAX_TIMING_KEYS_PER_SHARD_COUNT + 1
        assert ("OTHER", "thread", "OTHER") in {(row["level"], row["kind"], row["site"]) for row in rows}
        assert sum(row["count"] for row in rows) == lock_order._MAX_TIMING_KEYS_PER_SHARD_COUNT + 16
        assert all(len(row["site"]) <= lock_order._MAX_TIMING_LABEL_CHARS for row in rows)
    finally:
        lock_order.reset_for_tests()
