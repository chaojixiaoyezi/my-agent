"""任务 002 子代理 3 红测试（提交 6bb9d9d70 P1）：
turn_file_pack.py:255 与 :588 伪标 # absent:，把磁盘上实际存在的损坏 JSON 原件与正被占用的孤儿锁当作“不存在”静默吞掉，
原件/锁留在磁盘上但回执 kept/locks_kept 为 0 且无任何带类型的原因码。
"""
from __future__ import annotations

import os
import time

from agent_py_agent.agent.user_space import turn_file_pack
from agent_py_agent.tests.test_fr_pack_bundles_facts import GRACE, _env, _maintain, _turn


def test_corrupt_turn_fact_json_is_counted_with_typed_reason_not_treated_as_absent(tmp_path):
    env = _env(tmp_path, "local_main")
    bundle, markdown, facts = _turn(env, 0)
    bundle.unlink()
    markdown.unlink()
    fact = facts / "task.json"
    info = fact.stat()
    fact.write_bytes(b"{corrupt-json")
    os.utime(fact, ns=(info.st_atime_ns, info.st_mtime_ns))
    step = turn_file_pack.pack_turn_files_slice(env.home, {}, now=time.time() + GRACE + 60)
    assert fact.exists()
    kept_val = step.get("kept", 0)
    kept_count = sum(kept_val.values()) if isinstance(kept_val, dict) else kept_val
    has_typed_reason = (
        isinstance(kept_val, dict) and bool(kept_val)
        or bool(step.get("reason"))
        or bool(step.get("errors"))
    )
    assert kept_count >= 1 and has_typed_reason, f"损坏的 task.json 原件留盘却未计数也无带类型原因: {step}"


def test_busy_orphan_lock_is_counted_when_kept_not_treated_as_absent(tmp_path, monkeypatch):
    env = _env(tmp_path, "local_main")
    bundle, _, _ = _turn(env, 0)
    first = _maintain(env, time.time() + GRACE + 60)
    assert not bundle.exists() and first["packed"] >= 1
    orphan_lock = bundle.with_name(bundle.name + ".lock")
    orphan_lock.write_bytes(b"")
    original_retire = turn_file_pack._retire_leaf

    def busy_on_orphan(root, item, *, packed_stamp):
        if packed_stamp is None:
            raise BlockingIOError("orphan lock is currently held")
        return original_retire(root, item, packed_stamp=packed_stamp)

    monkeypatch.setattr(turn_file_pack, "_retire_leaf", busy_on_orphan)
    step = turn_file_pack.pack_turn_files_slice(env.home, {}, now=time.time() + 2 * GRACE + 120)
    assert orphan_lock.exists()
    kept_val = step.get("kept", 0)
    kept_count = sum(kept_val.values()) if isinstance(kept_val, dict) else kept_val
    assert step.get("locks_kept", 0) >= 1 or kept_count >= 1, f"锁忙未退的孤儿锁留盘却零计数: {step}"
