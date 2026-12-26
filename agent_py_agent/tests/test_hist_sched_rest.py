"""账本里攒了很多旧监控（大多已删除）时，没有到点的人也要歇得下来，歇下以后有事照样马上醒。"""
from __future__ import annotations

import json
import os
import time

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.tests.test_m1_post_storm_quiet import BOTH, _drain, _owner
from agent_py_agent.tests.test_scheduler_service import _create

# 比一片（256 条）少、比一片多、正文超过 4 MiB 三档。
SIZES = pytest.mark.parametrize("old", (200, 483, 3000))


def _long_ledger(tmp_path, kind, old):
    """一个还没到点的监控，加上 old 条已删除的旧监控。旧记录照真实删除留下的样子逐条复制。"""
    agent, repo, service, thread_id = _owner(tmp_path, kind)
    gone = _create(repo, thread_id, name="gone")
    repo.delete_job(gone["job_id"], expected_version=gone["version"], now=901)
    live = _create(repo, thread_id, name="live")
    store = json.loads(repo.store_path.read_bytes())
    row = store["jobs"].pop(gone["job_id"])
    assert row["status"] == "deleted"
    store["jobs"][live["job_id"]]["next_run_at"] = 5000.0
    keep = store["jobs"].pop(live["job_id"])
    for number in range(old):
        key = f"{gone['job_id'][:-4]}{number:04d}"
        store["jobs"][key] = {**row, "job_id": key, "prompt": "旧监控的说明" * 60}
    store["jobs"][live["job_id"]] = keep
    draft = repo.store_path.with_suffix(".draft")
    draft.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
    os.replace(draft, repo.store_path)
    return agent, repo, service, thread_id, live


@BOTH
@SIZES
def test_long_ledger_comes_to_rest(tmp_path, kind, old, monkeypatch):
    _, repo, service, _, _ = _long_ledger(tmp_path, kind, old)
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: True)
    _drain(service)
    assert service.tick_slice_idle(now=1011)
    reads = []
    original = repo._load_store_from_bytes_unlocked
    monkeypatch.setattr(repo, "_load_store_from_bytes_unlocked", lambda raw: reads.append(len(raw)) or original(raw))
    for step in range(50):
        assert service.tick_slice_idle(now=1012 + step)
    assert not reads


@BOTH
@SIZES
def test_resting_owner_wakes_for_due_and_for_foreign_change(tmp_path, kind, old, monkeypatch):
    _, repo, service, _, live = _long_ledger(tmp_path, kind, old)
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: True)
    _drain(service)
    assert service.tick_slice_idle(now=4999)
    # 到点：同一份账本不再算空拍，这一轮照常预留。
    assert not service.tick_slice_idle(now=5000)
    for _ in range(64):
        service.prepare_tick_slice(now=5000, deadline=time.monotonic() + 1, limit=16, direct_history=True)
        runs = [run for run in json.loads(repo.store_path.read_bytes())["runs"].values()]
        if runs:
            break
    assert [run["job_id"] for run in runs] == [live["job_id"]]


@BOTH
def test_change_between_two_pages_is_not_certified(tmp_path, kind, monkeypatch):
    _, repo, service, _, live = _long_ledger(tmp_path, kind, 483)
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda ns: True)
    for _ in range(16):
        service.prepare_tick_slice(now=1010, deadline=time.monotonic() + 1, limit=16, direct_history=True)
        progress, future = service._tick_progress, service.round_supervision.future
        if progress.after.get("attention") is not None:
            break
        if future is not None:
            future.result(timeout=10)
    assert progress.after.get("attention") is not None and progress._attention_start_generation is not None
    # 另一个进程在两片之间改了账本：这一遍看的是旧的一代，不能拿来证明新的一代没事。
    store = json.loads(repo.store_path.read_bytes())
    store["jobs"][live["job_id"]]["next_run_at"] = 1005.0
    draft = repo.store_path.with_suffix(".draft")
    draft.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
    os.replace(draft, repo.store_path)
    assert not service.tick_slice_idle(now=1010)
    for _ in range(64):
        service.prepare_tick_slice(now=1010, deadline=time.monotonic() + 1, limit=16, direct_history=True)
        if json.loads(repo.store_path.read_bytes())["runs"]:
            return
    pytest.fail("the changed monitor was never reserved")
