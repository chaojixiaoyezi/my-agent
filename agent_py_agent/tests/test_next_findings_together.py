"""两个子代理同时交结果，共用账本里谁的都不能少。"""
from __future__ import annotations

import json
import threading

from agent_py_agent.agent.memory_archive import shared_workspace


def test_results_handed_in_together_are_all_kept(tmp_path, monkeypatch):
    path = tmp_path / "shared/findings.jsonl"
    shared_workspace._merge_jsonl_by_id(path, [{"id": "first", "text": "先有的"}])
    read, both_started = shared_workspace.read_jsonl_objects, threading.Barrier(2, timeout=1)

    def reading(target):
        rows = read(target)
        try:  # 没有锁时两边都读到旧账本，再先后写回；有锁时另一边进不来，等不到就继续
            both_started.wait()
        except threading.BrokenBarrierError:
            pass
        return rows

    monkeypatch.setattr(shared_workspace, "read_jsonl_objects", reading)
    workers = [threading.Thread(target=shared_workspace._merge_jsonl_by_id, args=(path, [{"id": name, "text": name}]))
               for name in ("one", "two")]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(30)
    kept = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert {row["id"] for row in kept} == {"first", "one", "two"}


def test_a_result_handed_in_again_replaces_the_former_one(tmp_path):
    path = tmp_path / "findings.jsonl"
    for text in ("旧", "新"):
        rows = shared_workspace._merge_jsonl_by_id(path, [{"id": "same", "text": text}, {"text": "没有编号"}])
    assert [row["text"] for row in rows] == ["新", "没有编号", "没有编号"]
    assert shared_workspace._merge_jsonl_by_id(path, []) == rows
