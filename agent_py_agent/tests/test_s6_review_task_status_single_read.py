"""T6-20：唤醒扫描读一条任务状态只查一次状态缓存；读期间文件变了的状态仍不能当稳定记录。"""
from __future__ import annotations

import json

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common.bounded_byte_cache import ShardedByteBudgetCache


# 函数用途: 换上一个独立的状态缓存并写好一份账本状态文件。
def _setup(tmp_path, monkeypatch, status):
    cache = ShardedByteBudgetCache("t620", shard_count=16, max_entries=lambda: 1024, max_bytes=lambda: 1 << 20,
                                   register_health=False)
    monkeypatch.setattr(discovery, "_TASK_STATUS_CACHE", cache)
    path = tmp_path / "run-1" / "work" / "state.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"task_id": "t-1", "status": status}), encoding="utf-8")
    return cache, path


# 函数用途: 返回文件的物理指纹（与扫描器同一算法）。
def _fp(path):
    st = path.stat()
    return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


# 函数用途: 活跃状态的冷读恰有 1 次未命中，热读恰有 1 次命中；核验过的 DONE 不入缓存。
def test_directory_record_touches_status_cache_once(tmp_path, monkeypatch):
    cache, path = _setup(tmp_path, monkeypatch, "RUNNING")
    assert discovery._directory_record(path, "ledger") == (_fp(path), ("t-1", "RUNNING"))
    assert (cache.stats()["hits"], cache.stats()["misses"]) == (0, 1)
    assert discovery._directory_record(path, "ledger") == (_fp(path), ("t-1", "RUNNING"))
    assert (cache.stats()["hits"], cache.stats()["misses"]) == (1, 1)


# 函数用途: 读的过程中文件被改写，返回的记录没有指纹（下一轮必须现读），也不进缓存。
def test_status_changed_during_read_is_not_stable(tmp_path, monkeypatch):
    cache, path = _setup(tmp_path, monkeypatch, "DONE")
    original = json.load

    # 函数用途: 读完旧内容后立即改写文件，模拟读期间的并发更新。
    def racing_read(source):
        payload = original(source)
        path.write_text(json.dumps({"task_id": "t-1", "status": "RUNNING", "note": "rewritten"}), encoding="utf-8")
        return payload

    monkeypatch.setattr(json, "load", racing_read)
    fp, fields = discovery._directory_record(path, "ledger")
    assert fp is None and fields == ("t-1", "DONE")
    assert len(cache) == 0
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "RUNNING"
