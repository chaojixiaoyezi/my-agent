"""调度器只重读仍欠通知的后台命令，换目录、进程重启和到期清理仍走原记录。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass

import pytest

from agent_py_agent.agent.conversation import process_events
from agent_py_agent.agent.conversation.runtime import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.tooling import process_session_store as sessions
from agent_py_agent.agent.tooling.process_registry import capture_process_birth_token
from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_ENTRIES
from agent_py_agent.tests.support.slice_clock import slice_clock
from agent_py_agent.tests.test_asset_usage_store import _owners
from agent_py_agent.tests.test_background_tick_cheap_checks import _age_path, _running


@dataclass(eq=False)
class _Owner:
    home_paths: object
    conversation_store: ConversationStore


# 函数用途: 用独立的会话库和调度器模拟同一个人重新上线。
def _scheduler(home):
    store = ConversationStore(home.owner_home_dir / "conversations")
    runtime = BackgroundMainAgentRuntime(agent=_Owner(home, store), store=store)
    return BackgroundMainAgentScheduler({"runtime": runtime, "store": store})


# 函数用途: 在两次清理之间放入仍需保留的终态记录和一个确实存活的宿主。
def _history(tmp_path, kind, count):
    home = _owners(tmp_path)[kind]
    owner = home.owner_home_dir
    scheduler = _scheduler(home)
    store = scheduler.store
    thread = store.threads.get_or_create({
        "channel": "tui" if kind == "local" else "feishu", "channel_conversation_id": "chat",
        "channel_user_id": "person", "canonical_user_id": "person", "owner_id": home.owner_id,
        "owner_home": str(owner),
    })
    authority = sessions.ProcessSessionStore(sessions.process_session_store_root(owner, owner))
    assert process_events._completion_prune_due(store)
    live = authority.write(_running(
        "bg-live", pid=os.getpid(), pid_birth_token=capture_process_birth_token(os.getpid()),
        access_scope={"owner_home": str(owner), "owner_id": home.owner_id, "conversation_id": thread.thread_id},
        execution_scope={"owner_home": str(owner), "thread_id": thread.thread_id, "root_task_id": "task",
                         "run_id": "run", "attempt_id": "attempt"},
        completion_target={"store_root": str(store.storage.root), "thread_id": thread.thread_id,
                           "task_id": "task", "run_id": "run"},
    ))
    finished = dict(live, status="exited", finished_at=time.time(), exit_code=0,
                    completion_notice_id="explicit_stop", stop_requested=True, retain_until_consumed=True)
    for number in range(count):
        record = dict(finished, session_id=f"bg-old-{number}")
        authority.record_path(record["session_id"]).write_text(json.dumps(record), encoding="utf-8")
    _age_path(authority.root)
    return scheduler, authority, live


# 函数用途: 按正式目录分页大小推进一整轮，防止只检查第一页或把中断当成完成。
def _sweep(scheduler, count):
    for _ in range(count // STORAGE_LANE_SLICE_ENTRIES + 3):
        scheduler._reconcile_process_completions_step(deadline=float("inf"))
        if scheduler.runtime.agent._process_completion_sweep is None:
            return
    pytest.fail("后台命令目录分页未收敛")


# 函数用途: 记录实际读到的命令文件和从根目录逐层解析路径的系统调用。
def _measure(monkeypatch, scheduler, count):
    reads, stats = [], []
    read, lstat = sessions.read_bytes_beneath, os.lstat

    # 函数用途: 在解码前计入每一次读取，坏记录也计数。
    def observed(root, parts, *, max_bytes):
        if parts[-1].startswith("bg-"):
            reads.append(parts[-1])
        return read(root, parts, max_bytes=max_bytes)

    # 函数用途: 保留原文件系统行为，统计路径解析实际使用的 lstat。
    def checked(path, *, dir_fd=None):
        stats.append(os.fspath(path))
        return lstat(path, dir_fd=dir_fd)

    with monkeypatch.context() as watch:
        watch.setattr(sessions, "read_bytes_beneath", observed)
        watch.setattr(os, "lstat", checked)
        _sweep(scheduler, count)
    return reads, stats


@pytest.mark.parametrize("kind", ["local", "feishu"])
@pytest.mark.parametrize("count", [200, 2000])
# 函数用途: 首轮确实读完所有历史，未到期时只核对目录，且不再逐层解析已核实的路径。
def test_only_unsettled_commands_are_opened(tmp_path, monkeypatch, kind, count):
    scheduler, authority, _ = _history(tmp_path, kind, count)
    slice_clock(monkeypatch, process_events)
    first, _ = _measure(monkeypatch, scheduler, count)
    assert sorted(first) == sorted(["bg-live.json", *(f"bg-old-{i}.json" for i in range(count))])
    for _ in range(3):
        reads, stats = _measure(monkeypatch, scheduler, count)
        assert reads == []
        if os.name == "posix":
            assert len(stats) <= 5, (count, len(stats), stats)
    assert not scheduler.store.wakes.pending()
    assert authority.record_path("bg-old-0").is_file()


# 函数用途: 让独立进程走原会话写入协议，读方收不到任何进程内提示。
def _publish(root, record):
    code = ("import json, sys; from agent_py_agent.agent.tooling.process_session_store import ProcessSessionStore; "
            "ProcessSessionStore(sys.argv[1]).write(json.load(sys.stdin))")
    subprocess.run([sys.executable, "-B", "-c", code, str(root)], input=json.dumps(record), text=True, check=True)


@pytest.mark.parametrize("kind", ["local", "feishu"])
@pytest.mark.parametrize("count", [200, 2000])
# 函数用途: 失败的读取在原目录重试，晚退出和新增命令由另一进程写入，重启后仍只投递一次。
def test_finished_new_and_unreadable_commands(tmp_path, monkeypatch, kind, count):
    scheduler, authority, live = _history(tmp_path, kind, count)
    slice_clock(monkeypatch, process_events)
    finished = dict(live, status="exited", exit_code=0, finished_at=time.time())
    damaged = authority.record_path("bg-damaged")
    damaged.write_text("{", encoding="utf-8")
    _age_path(authority.root)
    _sweep(scheduler, count)
    reads, _ = _measure(monkeypatch, scheduler, count)
    assert reads == ["bg-damaged.json"]
    stamp = authority.root.stat().st_mtime_ns
    damaged.write_text(json.dumps(dict(finished, session_id="bg-damaged")), encoding="utf-8")
    assert authority.root.stat().st_mtime_ns == stamp
    _sweep(scheduler, count)
    assert len(scheduler.store.wakes.pending()) == 1
    _publish(authority.root, finished)
    _sweep(scheduler, count)
    assert len(scheduler.store.wakes.pending()) == 2
    _age_path(authority.root)
    _sweep(scheduler, count)
    assert _measure(monkeypatch, scheduler, count)[0] == []
    _publish(authority.root, dict(finished, session_id="bg-new", revision=0))
    _sweep(scheduler, count)
    restart = _scheduler(scheduler.runtime.agent.home_paths)
    _sweep(restart, count)
    signals = restart.store.wakes.pending(limit=0)
    assert sorted(s.metadata["process_completion"]["session_id"] for s in signals) == ["bg-damaged", "bg-live", "bg-new"]
    for signal in signals:
        record = authority.load(signal.metadata["process_completion"]["session_id"]).record
        assert record["completion_notice_id"] == signal.wake_signal_id


@pytest.mark.parametrize("kind", ["local", "feishu"])
@pytest.mark.parametrize("count", [200, 2000])
# 函数用途: 清理前一秒仍用已核结论，正好五分钟时重新核对并删除过期记录。
def test_pruning_still_runs_at_300_seconds(tmp_path, monkeypatch, kind, count):
    clock = slice_clock(monkeypatch, process_events)
    scheduler, authority, live = _history(tmp_path, kind, count)
    expired = authority.record_path("bg-expired")
    expired.write_text(json.dumps(dict(live, session_id="bg-expired", status="exited", exit_code=0,
                                       completion_target={}, finished_at=time.time() - 90000)), encoding="utf-8")
    _age_path(authority.root)
    _sweep(scheduler, count)
    clock.now += 299
    assert _measure(monkeypatch, scheduler, count)[0] == ["bg-live.json"]
    assert expired.is_file()
    clock.now += 1
    _sweep(scheduler, count)
    assert not expired.exists()
    assert authority.record_path("bg-live").is_file() and authority.record_path("bg-old-0").is_file()


@pytest.mark.skipif(os.name != "posix", reason="需要目录符号链接")
@pytest.mark.parametrize("kind", ["local", "feishu"])
@pytest.mark.parametrize("count", [200, 2000])
# 函数用途: 复用存储对象时拒绝被替换为链接的目录，原目录恢复后继续收件。
def test_changed_folder_cannot_redirect_the_scheduler(tmp_path, monkeypatch, kind, count):
    scheduler, authority, live = _history(tmp_path, kind, count)
    _sweep(scheduler, count)
    root = authority.root
    other = tmp_path / "other"
    other.mkdir()
    (other / "bg-live.json").write_text(json.dumps(dict(live, status="exited", exit_code=0, finished_at=time.time())))
    saved = root.rename(root.with_name("saved"))
    root.symlink_to(other, target_is_directory=True)
    try:
        assert _measure(monkeypatch, scheduler, count)[0] == []
        assert not scheduler.store.wakes.pending()
    finally:
        root.unlink()
        saved.rename(root)
    authority.write(dict(live, status="exited", exit_code=0, finished_at=time.time()))
    _sweep(scheduler, count)
    assert len(scheduler.store.wakes.pending()) == 1
