# LLM: 唤醒发现回归使用隔离owner和真实runtime库，不读写生产home；孤儿投影不得冒充未完成工作。
# 模块用途: 验证磁盘事实发现、分页、缓存和陈旧子代理投影过滤。
"""磁盘级 owner 唤醒发现(§1 睡死叫不醒):扫描判定、身份构造、登记表种入。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event

import pytest

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.io import sqlite_probe
from agent_py_agent.agent.local_storage import owner_read_index
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry
from agent_py_agent.agent.owner_wake_discovery import (
    discover_owner_home_page,
    discover_wake_pending_owner_page,
    discover_wake_pending_owners,
    seed_registry_from_disk,
    seed_registry_page_from_disk,
)
from agent_py_agent.agent.runtime_db import input_lifecycle
from agent_py_agent.agent.runtime_db import schema as runtime_schema
from agent_py_agent.tests.support.slice_clock import slice_clock


# LLM: 每个 owner 的判定只有 75 毫秒一片，到期就是“未知”，留给下一拍；本文件只问磁盘上的事实该得出什么结论。
# 函数用途: 让一片不随机器快慢到期，要试到期的用例自己换钟。
@pytest.fixture(autouse=True)
def discovery_clock(monkeypatch):
    return slice_clock(monkeypatch, owner_wake_discovery, json_io, sqlite_probe, owner_read_index, input_lifecycle, runtime_schema)


def _store_root(owners: Path, provider: str, bucket: str, owner_id: str, layout: str) -> Path:
    layouts = {
        "runtime": "workspace/runtime/workspaces/slug-x/conversations",
        "plain": "conversations",
        "data": "data/conversations",
    }
    root = owners / "providers" / provider / bucket / owner_id / layouts[layout]
    root.mkdir(parents=True, exist_ok=True)
    return root


def _write_policy(store_root: Path, name: str, *, enabled: bool) -> None:
    policies = store_root / "progress_policies"
    policies.mkdir(parents=True, exist_ok=True)
    (policies / f"{name}.json").write_text(json.dumps({"enabled": enabled}), encoding="utf-8")


def _write_wake_signal(store_root: Path, kind: str, name: str) -> None:
    queue = store_root / "wake_queue" / kind
    queue.mkdir(parents=True, exist_ok=True)
    (queue / f"{name}.json").write_text(json.dumps({"status": "pending"}), encoding="utf-8")


def _write_scheduler_store(owner_home: Path, *, next_run_at: float, with_run: bool = False) -> None:
    root = owner_home / "data" / "scheduler"
    root.mkdir(parents=True, exist_ok=True)
    (root / "store.json").write_text(
        json.dumps(
            {
                "schema_version": "scheduler_store.v1",
                "jobs": {
                    "job-1": {"status": "active", "next_run_at": next_run_at},
                },
                "runs": (
                    {"run-1": {"status": "queued"}}
                    if with_run
                    else {}
                ),
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize("kind", ["outside", "wrong-task", "wrong-owner", "symlink"])
def test_link_fast_path_checks_real_task_owner_and_directory_boundary(tmp_path, kind):
    from agent_py_agent.agent.owner_wake_discovery import _task_root_for_link

    home = tmp_path / "owner"
    root = (tmp_path / "outside") if kind == "outside" else (home / "tasks" / "day" / "candidate")
    state = root / "work" / "state.json"
    state.parent.mkdir(parents=True)
    home.mkdir(exist_ok=True)
    state.write_text(json.dumps({"task_id": "other" if kind == "wrong-task" else "wanted",
                                 "owner_id": "local/other" if kind == "wrong-owner" else "local/main"}))
    if kind == "symlink":
        target = home / "linked"
        target.symlink_to(root, target_is_directory=True)
    else:
        target = root
    result = _task_root_for_link(home, {"task_path": str(target)}, "wanted")
    assert result is None or result != target


def test_link_without_path_does_not_glob_history(tmp_path, monkeypatch):
    from agent_py_agent.agent.owner_wake_discovery import _task_root_for_link

    home = tmp_path / "owner"
    root = home / "tasks" / "day" / "old-task"
    (root / "work").mkdir(parents=True)
    (root / "work" / "state.json").write_text(json.dumps({"task_id": "wanted"}))
    original = Path.glob

    def no_full_glob(path, pattern, *args, **kwargs):
        assert pattern != "*/*/work/state.json", "旧 link 不允许全库 glob"
        return original(path, pattern, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", no_full_glob)
    assert _task_root_for_link(home, {}, "wanted") == root


def test_deferred_task_lookup_does_not_publish_a_terminal_link(tmp_path):
    from agent_py_agent.agent.owner_wake_discovery import _project_task_ledger_terminal_locked

    home = tmp_path / "owner"
    for index in range(150):
        state = home / "tasks" / "day" / str(index) / "work" / "state.json"
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({"task_id": f"other-{index}"}))
    link = home / "conversations" / "tasks" / "wanted.json"
    link.parent.mkdir(parents=True)
    link.write_text(json.dumps({"task_id": "wanted", "status": "active"}))
    before = link.read_bytes()
    assert not _project_task_ledger_terminal_locked(home, None, "wanted", {}, link)
    assert link.read_bytes() == before, "partial 查找不能先把 link 标成 cancelled"


def test_discovers_owner_with_enabled_policy_in_runtime_layout(tmp_path) -> None:
    owners = tmp_path / "owners"
    _write_policy(_store_root(owners, "feishu", "users", "u1", "runtime"), "policy-a", enabled=True)

    found = discover_wake_pending_owners(owners)

    assert [(o.provider, o.owner_kind, o.owner_id) for o in found] == [("feishu", "user", "u1")]


def test_disabled_policy_alone_is_not_discovered(tmp_path) -> None:
    owners = tmp_path / "owners"
    _write_policy(_store_root(owners, "feishu", "users", "u1", "runtime"), "policy-a", enabled=False)

    assert discover_wake_pending_owners(owners) == []


def test_pending_wake_signal_discovered_in_alternate_layouts(tmp_path) -> None:
    owners = tmp_path / "owners"
    _write_wake_signal(_store_root(owners, "feishu", "users", "u2", "data"), "normal", "ws-1")
    _write_wake_signal(_store_root(owners, "wechat", "users", "u3", "plain"), "urgent", "ws-2")

    found = {(o.provider, o.owner_id) for o in discover_wake_pending_owners(owners)}

    assert found == {("feishu", "u2"), ("wechat", "u3")}


def test_group_bucket_yields_group_identity(tmp_path) -> None:
    owners = tmp_path / "owners"
    _write_policy(_store_root(owners, "feishu", "groups", "g1", "runtime"), "policy-g", enabled=True)

    found = discover_wake_pending_owners(owners)

    assert [(o.owner_kind, o.owner_id) for o in found] == [("group", "g1")]


def test_limit_caps_discovered_owners(tmp_path) -> None:
    owners = tmp_path / "owners"
    for index in range(5):
        _write_policy(_store_root(owners, "feishu", "users", f"u{index}", "runtime"), "p", enabled=True)

    assert len(discover_wake_pending_owners(owners, limit=3)) == 3


def test_paged_discovery_reaches_owners_after_the_cache_limit(tmp_path) -> None:
    owners = tmp_path / "owners"
    expected = {f"u{index:03d}" for index in range(70)}
    for owner_id in expected:
        _write_policy(_store_root(owners, "feishu", "users", owner_id, "runtime"), "p", enabled=True)

    seen: set[str] = set()
    cursor = None
    page_count = 0
    while True:
        page = discover_wake_pending_owner_page(owners, limit=16, after_cursor=cursor)
        seen.update(owner.owner_id for owner in page.owners)
        page_count += 1
        cursor = page.next_cursor
        if cursor is None:
            break

    assert page_count == 5
    assert seen == expected


def test_paged_discovery_bounds_scanned_quiet_owners(tmp_path) -> None:
    owners = tmp_path / "owners"
    for index in range(10):
        _owner_home(owners, "feishu", "users", f"u{index:03d}")
    _write_policy(_store_root(owners, "feishu", "users", "z-pending", "runtime"), "p", enabled=True)

    seen: set[str] = set()
    cursor = None
    pages = []
    while True:
        page = discover_wake_pending_owner_page(owners, limit=3, after_cursor=cursor)
        pages.append(page)
        seen.update(owner.owner_id for owner in page.owners)
        cursor = page.next_cursor
        if cursor is None:
            break

    assert pages[0].owners == ()
    assert all(page.scanned <= 3 for page in pages)
    assert sum(page.scanned for page in pages) == 11
    assert seen == {"z-pending"}


def test_paged_registry_seed_rotates_a_bounded_registry(tmp_path) -> None:
    owners = tmp_path / "owners"
    expected = {f"u{index:03d}" for index in range(9)}
    for owner_id in expected:
        _write_policy(_store_root(owners, "feishu", "users", owner_id, "runtime"), "p", enabled=True)
    registry = ActiveOwnerRegistry(max_owners=4)

    seen: set[str] = set()
    cursor = None
    while True:
        page = seed_registry_page_from_disk(registry, owners, limit=4, after_cursor=cursor)
        seen.update(owner.owner_id for owner in registry.snapshot())
        cursor = page.next_cursor
        if cursor is None:
            break

    assert seen == expected
    assert len(registry.snapshot()) == 4


def test_owner_without_facts_or_missing_dirs_ignored(tmp_path) -> None:
    owners = tmp_path / "owners"
    _store_root(owners, "feishu", "users", "u-empty", "runtime")  # 有存储无事实
    (owners / "providers" / "feishu" / "users" / "u-bare").mkdir(parents=True)  # 裸 owner 目录

    assert discover_wake_pending_owners(owners) == []


def test_retired_watch_and_audit_directories_do_not_wake_owner(tmp_path):
    owners = tmp_path / "owners"
    home = _owner_home(owners, "feishu", "users", "u-retired")
    watch = home / "watch_state" / "ws-old.json"
    watch.parent.mkdir()
    # 旧版会把尚在采集窗口内的记录认作待执行工作。
    body = json.dumps({
        "schema_version": "watch-stream-state.v1",
        "watch_id": "ws-old",
        "opened_at": time.time() - 10,
        "watch_window_seconds": 3600,
        "closed": False,
    }).encode()
    watch.write_bytes(body)
    audit = home / "audits" / "old-audit" / "output" / "report.md"
    audit.parent.mkdir(parents=True)
    report = "历史报告".encode()
    audit.write_bytes(report)

    assert discover_wake_pending_owners(owners) == []
    registry = ActiveOwnerRegistry(max_owners=4)
    page = seed_registry_page_from_disk(registry, owners)
    assert page.scanned == 1 and page.seeded == 0
    assert not registry.snapshot()
    assert watch.read_bytes() == body
    assert audit.read_bytes() == report


def test_due_or_queued_scheduler_fact_restores_owner_after_restart(tmp_path) -> None:
    owners = tmp_path / "owners"
    due = _owner_home(owners, "feishu", "users", "u-due")
    queued = _owner_home(owners, "feishu", "users", "u-queued")
    future = _owner_home(owners, "feishu", "users", "u-future")
    _write_scheduler_store(due, next_run_at=1)
    _write_scheduler_store(queued, next_run_at=9e18, with_run=True)
    _write_scheduler_store(future, next_run_at=9e18)

    found = {owner.owner_id for owner in discover_wake_pending_owners(owners)}

    assert found == {"u-due", "u-queued"}


def test_pending_or_leased_memory_curator_restores_scoped_owner_after_restart(
    tmp_path,
) -> None:
    owners = tmp_path / "owners"
    pending = _owner_home(owners, "feishu", "users", "u-curator-pending")
    leased = _owner_home(owners, "feishu", "users", "u-curator-lease")
    for owner_home, pending_reasons, active_lease in (
        (pending, ["session_close"], {}),
        (
            leased,
            [],
            {
                "lease_id": "lease-1",
                "run_id": "run-1",
                "reason": "interval",
                "acquired_at": "2026-08-04T00:00:00+00:00",
                "expires_at": "2026-08-04T00:10:00+00:00",
            },
        ),
    ):
        state_path = owner_home / "memory" / "curator" / "state.json"
        state_path.parent.mkdir(parents=True)
        state_path.write_text(
            json.dumps(
                {
                    "schema_version": "my-agent.memory-curator-state.v1",
                    "last_processed_message_id": "",
                    "last_processed_audit_event_id": "",
                    "per_thread_cursors": {},
                    "last_run_at": "",
                    "last_success_at": "",
                    "last_failure_at": "",
                    "last_failure_code": "",
                    "active_lease": active_lease,
                    "processed_count": 0,
                    "candidate_count": 0,
                    "daily_event_count": 0,
                    "config_revision": "",
                    "pending_reasons": pending_reasons,
                    "pending_requested_at": "2026-08-04T00:00:00+00:00",
                    "last_daily_finalize_date": "",
                }
            ),
            encoding="utf-8",
        )

    found = {owner.owner_id for owner in discover_wake_pending_owners(owners)}

    assert found == {"u-curator-pending", "u-curator-lease"}


def test_unprocessed_conversation_input_restores_owner_without_curator_state(tmp_path) -> None:
    owners = tmp_path / "owners"
    store = _store_root(owners, "feishu", "users", "u-curator-input", "runtime")
    messages = store / "messages"
    messages.mkdir(parents=True)
    (messages / "thread-1.jsonl").write_text('{"message_id":"msg-1"}\n', encoding="utf-8")

    found = discover_wake_pending_owners(owners)

    assert [owner.owner_id for owner in found] == ["u-curator-input"]


def test_corrupt_policy_json_treated_as_no_fact(tmp_path) -> None:
    owners = tmp_path / "owners"
    store = _store_root(owners, "feishu", "users", "u-bad", "runtime")
    policies = store / "progress_policies"
    policies.mkdir(parents=True, exist_ok=True)
    (policies / "policy-x.json").write_text("{bad-json", encoding="utf-8")

    assert discover_wake_pending_owners(owners) == []


def test_seed_registry_records_discovered_owners(tmp_path) -> None:
    owners = tmp_path / "owners"
    _write_policy(_store_root(owners, "feishu", "users", "u1", "runtime"), "p", enabled=True)
    _write_wake_signal(_store_root(owners, "feishu", "users", "u2", "runtime"), "urgent", "ws")
    registry = ActiveOwnerRegistry()

    seeded = seed_registry_from_disk(registry, owners)

    assert seeded == 2
    assert {o.owner_id for o in registry.snapshot()} == {"u1", "u2"}


def test_seed_registry_survives_missing_owners_dir(tmp_path) -> None:
    registry = ActiveOwnerRegistry()

    assert seed_registry_from_disk(registry, tmp_path / "owners") == 0
    assert registry.snapshot() == []


# ---------------------------------------------------------------------------
# P2 宿主级重启补口径:在册未完成子代理 run / 未盯完 watch 路,也算待唤醒事实。
# 真机实锤:重启后重新派发的子代理卡 PENDING 12 分钟不恢复——PENDING run 不发 wake
# 信号、盯守 policy 又已退休,旧口径(policy/信号二取一)对这种 owner 完全隐形。
# ---------------------------------------------------------------------------


def _owner_home(owners: Path, provider: str, bucket: str, owner_id: str) -> Path:
    home = owners / "providers" / provider / bucket / owner_id
    home.mkdir(parents=True, exist_ok=True)
    return home


def _write_run(owner_home: Path, run_id: str, status: str) -> None:
    run_dir = owner_home / "agents" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "state.json").write_text(
        json.dumps(
            {
                "schema_version": "owner-agent-projection.v1",
                "agent_id": run_id,
                "run_id": run_id,
                "status": status,
            }
        ),
        encoding="utf-8",
    )


def test_manager_task_file_without_owner_projection_is_not_a_discovery_contract(tmp_path) -> None:
    owners = tmp_path / "owners"
    home = _owner_home(owners, "feishu", "users", "u-task-only")
    run_dir = home / "agents" / "subagent-1-aaa"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "task.json").write_text(json.dumps({"status": "RUNNING"}), encoding="utf-8")

    assert discover_wake_pending_owners(owners) == []


def test_owner_with_only_pending_run_is_discovered(tmp_path) -> None:
    owners = tmp_path / "owners"
    home = _owner_home(owners, "feishu", "users", "u-pend")
    _write_run(home, "subagent-1-aaa", "DONE")
    _write_run(home, "subagent-2-bbb", "PENDING")

    found = discover_wake_pending_owners(owners)

    assert [(o.provider, o.owner_id) for o in found] == [("feishu", "u-pend")]


def test_owner_with_only_terminal_runs_not_discovered(tmp_path) -> None:
    owners = tmp_path / "owners"
    home = _owner_home(owners, "feishu", "users", "u-done")
    for index, status in enumerate(["DONE", "CANCELLED", "FAILED", "PAUSED"]):
        _write_run(home, f"subagent-{index}-x", status)

    assert discover_wake_pending_owners(owners) == []


def _write_task(
    owner_home: Path, day: str, name: str, status: str, task_id: str | None = None
) -> None:
    """写账本投影(tasks/<date>/<name>/work/state.json)。task_id 默认=目录名,
    真实世界账本 task_id 与 link 一致(bind 同源),需要匹配 link 时显式传。"""
    work_dir = owner_home / "tasks" / day / name / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "state.json").write_text(
        json.dumps({"task_id": task_id or name, "status": status}),
        encoding="utf-8",
    )


def _write_link(
    owner_home: Path, task_id: str, status: str, workspace: str = "ws-1"
) -> None:
    """写 conversation task link(生命周期权威):workspace 下 conversations/tasks/<id>.json。"""
    link_dir = (
        owner_home
        / "workspace"
        / "runtime"
        / "workspaces"
        / workspace
        / "conversations"
        / "tasks"
    )
    link_dir.mkdir(parents=True, exist_ok=True)
    (link_dir / f"{task_id}.json").write_text(
        json.dumps({"task_id": task_id, "status": status}),
        encoding="utf-8",
    )


def test_owner_with_running_solo_task_is_discovered(tmp_path) -> None:
    """H 批:任务 link active(非子代理投影)也是待驱动硬事实——否则重启/逐出后
    owner 永不进池,任务停摆(真机 celery 复刻 RUNNING 6h 无人驱动)。"""
    owners = tmp_path / "owners"
    home = _owner_home(owners, "unknown", "users", "u-celery")
    _write_link(home, "req-celery-1", "active")
    _write_task(
        home, "2026-08-08", "继续把-celery-用-go-语言复刻完", "RUNNING", task_id="req-celery-1"
    )

    page = discover_wake_pending_owner_page(owners, limit=16)

    assert [o.owner_id for o in page.owners] == ["u-celery"]
    assert [o.owner_id for o in page.hard_owners] == ["u-celery"]
    assert page.soft_owners == ()


def test_owner_with_only_terminal_tasks_not_discovered(tmp_path) -> None:
    owners = tmp_path / "owners"
    home = _owner_home(owners, "unknown", "users", "u-tdone")
    for status in ["completed", "done", "cancelled", "failed", "abandoned", "taken_over"]:
        _write_link(home, f"req-{status}", status)
        _write_task(home, "2026-08-08", f"task-{status}", "RUNNING")  # 账本投影残留 RUNNING

    assert discover_wake_pending_owners(owners) == []


def test_ledger_running_but_link_done_not_discovered(tmp_path) -> None:
    """#54 生命周期权威=link:账本 RUNNING 只是投影残留(子代理 DONE 后账本不投影终态,
    真机 7 月旧任务 932h 无终态),link 已终态就不再需要驱动。"""
    owners = tmp_path / "owners"
    home = _owner_home(owners, "unknown", "users", "u-stale")
    _write_link(home, "subagent-1780468980-688e0b85", "done")
    _write_task(home, "2026-07-03", "派出的子代理有新进展把你唤醒了", "RUNNING")

    assert discover_wake_pending_owners(owners) == []


def test_shadow_task_without_link_not_discovered(tmp_path) -> None:
    """#56 任务分身:task-path: 指纹账本没有 conversation task link(续跑按 task_path
    寻址写账本,却从不 bind link)——link 缺失 = 生命周期未在册,不算未完成,owner 不再
    永久硬活;真实任务(link+账本齐)照常驱动。"""
    owners = tmp_path / "owners"
    home = _owner_home(owners, "unknown", "users", "u-shadow")
    _write_link(home, "req-real-1", "active")
    _write_task(
        home, "2026-08-08", "真实任务", "RUNNING", task_id="req-real-1"
    )
    _write_task(home, "2026-08-08", "this-is-a-continuation-turn-for", "RUNNING")

    found = discover_wake_pending_owners(owners)

    assert [(o.provider, o.owner_id) for o in found] == [("unknown", "u-shadow")]


def test_task_ledger_bad_json_skipped(tmp_path) -> None:
    owners = tmp_path / "owners"
    home = _owner_home(owners, "unknown", "users", "u-bad")
    _write_link(home, "req-ok", "active")
    _write_task(home, "2026-08-08", "ok-task", "RUNNING", task_id="req-ok")
    link_dir = (
        home
        / "workspace"
        / "runtime"
        / "workspaces"
        / "ws-1"
        / "conversations"
        / "tasks"
    )
    (link_dir / "req-broken.json").write_text("{not json", encoding="utf-8")

    found = discover_wake_pending_owners(owners)

    assert [(o.provider, o.owner_id) for o in found] == [("unknown", "u-bad")]


def test_unfinished_task_ids_cross_workspace_and_dedupe(tmp_path) -> None:
    from agent_py_agent.agent.owner_wake_discovery import unfinished_task_ids

    owners = tmp_path / "owners"
    home = _owner_home(owners, "unknown", "users", "u-multi")
    _write_link(home, "req-a", "active", workspace="ws-1")
    _write_link(home, "req-b", "active", workspace="ws-2")
    _write_link(home, "req-a", "active", workspace="ws-2")  # 跨 workspace 重复 task_id
    _write_link(home, "req-c", "done", workspace="ws-1")
    _write_link(home, "req-d", "cancelled", workspace="ws-2")
    _write_task(home, "2026-08-08", "a-task", "RUNNING", task_id="req-a")
    _write_task(home, "2026-08-08", "b-task", "RUNNING", task_id="req-b")
    _write_task(home, "2026-08-08", "c-task", "RUNNING", task_id="req-c")  # 账本在跑但 link 终态

    found = unfinished_task_ids(home)

    assert sorted(found) == ["req-a", "req-b"]


def _write_curator_state(
    owner_home: Path,
    *,
    pending_reasons: list[str] | None = None,
    active_lease: dict | None = None,
    last_success_at: str = "",
    last_failure_at: str = "",
    last_failure_code: str = "",
    last_daily_finalize_date: str = "",
    raw: str | None = None,
    candidate_scan_cursor: dict | None = None,
) -> None:
    state_path = owner_home / "memory" / "curator" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    if raw is not None:
        state_path.write_text(raw, encoding="utf-8")
        return
    state_path.write_text(
        json.dumps(
            {
                "schema_version": "my-agent.memory-curator-state.v1",
                "last_processed_message_id": "",
                "last_processed_audit_event_id": "",
                "per_thread_cursors": {},
                "last_run_at": "",
                "last_success_at": last_success_at,
                "last_failure_at": last_failure_at,
                "last_failure_code": last_failure_code,
                "active_lease": active_lease or {},
                "processed_count": 0,
                "candidate_count": 0,
                "daily_event_count": 0,
                "config_revision": "",
                "pending_reasons": pending_reasons or [],
                "pending_requested_at": "",
                "last_daily_finalize_date": last_daily_finalize_date,
                "candidate_scan_cursor": candidate_scan_cursor or {},
            }
        ),
        encoding="utf-8",
    )


# LLM: 仅这四个UTC资格场景使用同一instant，time与实际datetime同源；显式传原timezone参数，不依赖或修改宿主TZ。
# 函数用途: 冻结策展发现时钟，并将原UTC测试场景运输给新增的时间配置入口。
def _freeze_curator_utc(monkeypatch, discovery, iso_ts):
    instant = datetime.fromisoformat(iso_ts)
    monkeypatch.setattr(discovery.time, "time", instant.timestamp)
    pending = discovery._has_pending_memory_curator_work

    # LLM: 只替测试中策展predicate的timezone输入，其余参数与完整原函数保持，不模拟资格结果或吞异常。
    # 函数用途: 明确这四条原测试使用UTC场景，而非真实宿主时区。
    def utc_pending(home, **kwargs):
        return pending(home, **{**kwargs, "timezone_name": "UTC"})
    monkeypatch.setattr(discovery, "_has_pending_memory_curator_work", utc_pending)


def test_curator_daily_finalize_missing_does_not_hang_before_hour(monkeypatch, tmp_path) -> None:
    """旧实现「last_daily_finalize_date != 今天 → 每天必挂」;真到期语义:白天不该挂。"""
    from agent_py_agent.agent import owner_wake_discovery

    # 冻结时刻必须与 state 的「昨天」同源(真实今天派生):写死日期会让
    # 昨天==冻结日,判定因「日期相同」而非「白天」而不挂,测试静默失效。
    today = datetime.now(timezone.utc).date().isoformat()
    owners = tmp_path / "owners"
    home = owners / "providers" / "feishu" / "users" / "u-daily"
    _write_curator_state(
        home,
        last_daily_finalize_date=(datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat(),
    )
    _freeze_curator_utc(monkeypatch, owner_wake_discovery, f"{today}T14:00:00+00:00")

    assert discover_wake_pending_owners(owners) == []


def test_curator_daily_finalize_due_after_hour(monkeypatch, tmp_path) -> None:
    from agent_py_agent.agent import owner_wake_discovery

    today = datetime.now(timezone.utc).date().isoformat()
    owners = tmp_path / "owners"
    home = owners / "providers" / "feishu" / "users" / "u-daily"
    _write_curator_state(
        home,
        last_daily_finalize_date=(datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat(),
    )
    _freeze_curator_utc(monkeypatch, owner_wake_discovery, f"{today}T23:30:00+00:00")

    found = discover_wake_pending_owners(owners)
    assert [o.owner_id for o in found] == ["u-daily"]


def test_corrupt_curator_state_not_discovered(tmp_path) -> None:
    """坏 state 不能证明有活:发现层不据此占工位(CuratorService 运行时才报结构化错误)。"""
    owners = tmp_path / "owners"
    home = owners / "providers" / "feishu" / "users" / "u-bad-state"
    _write_curator_state(home, raw="{not-json")

    assert discover_wake_pending_owners(owners) == []


def test_curator_pending_review_candidate_discovered(monkeypatch, tmp_path) -> None:
    """保留原node义务：候选only不是新可执行工作，不唤醒owner或改写候选/state。"""
    from agent_py_agent.agent import owner_wake_discovery

    _freeze_curator_utc(monkeypatch, owner_wake_discovery, "2026-08-08T14:00:00+00:00")
    owners = tmp_path / "owners"
    home = owners / "providers" / "feishu" / "users" / "u-cand"
    # 已完成R9首次积压扫描；仅候选保留不应再次触发提取或无限重排。
    _write_curator_state(home, last_success_at=datetime.now(timezone.utc).isoformat(),
        candidate_scan_cursor={'active': False, 'pending': [], 'scan': {}})
    (home / "memory" / "candidates.jsonl").write_text(
        json.dumps(
            {"candidate_id": "c-1", "status": "pending_review", "origin": "user_explicit"}
        )
        + "\n",
        encoding="utf-8",
    )

    state_before = (home / "memory" / "curator" / "state.json").read_bytes()
    candidate_before = (home / "memory" / "candidates.jsonl").read_bytes()
    found = discover_wake_pending_owners(owners)
    assert [o.owner_id for o in found] == []
    assert (home / "memory" / "curator" / "state.json").read_bytes() == state_before
    assert (home / "memory" / "candidates.jsonl").read_bytes() == candidate_before


def test_candidate_review_status_ignored(monkeypatch, tmp_path) -> None:
    """非 pending_review(如 user_rejected)不算策展活;model_inferred 来源不算(发现层只认结构化)。"""
    from agent_py_agent.agent import owner_wake_discovery

    _freeze_curator_utc(monkeypatch, owner_wake_discovery, "2026-08-08T14:00:00+00:00")
    owners = tmp_path / "owners"
    home = owners / "providers" / "feishu" / "users" / "u-cand-skip"
    # 已完成R9首次积压扫描；仅候选保留不应再次触发提取或无限重排。
    _write_curator_state(home, last_success_at=datetime.now(timezone.utc).isoformat(),
        candidate_scan_cursor={'active': False, 'pending': [], 'scan': {}})
    (home / "memory" / "candidates.jsonl").write_text(
        json.dumps({"candidate_id": "c-1", "status": "user_rejected", "origin": "user_explicit"})
        + "\n"
        + json.dumps({"candidate_id": "c-2", "status": "pending_review", "origin": "model_inferred"})
        + "\n",
        encoding="utf-8",
    )

    assert discover_wake_pending_owners(owners) == []


def test_policy_enabled_but_not_due_not_discovered(tmp_path) -> None:
    """只看 enabled 不看 next_due_at 的旧实现会把未到期 policy 当有活;真到期:未来不挂。"""
    owners = tmp_path / "owners"
    store = _store_root(owners, "feishu", "users", "u-future", "runtime")
    policies = store / "progress_policies"
    policies.mkdir(parents=True, exist_ok=True)
    (policies / "policy-x.json").write_text(
        json.dumps({"enabled": True, "next_due_at": time.time() + 3600}),
        encoding="utf-8",
    )

    assert discover_wake_pending_owners(owners) == []


def test_policy_due_discovered(tmp_path) -> None:
    owners = tmp_path / "owners"
    store = _store_root(owners, "feishu", "users", "u-due", "runtime")
    policies = store / "progress_policies"
    policies.mkdir(parents=True, exist_ok=True)
    (policies / "policy-x.json").write_text(
        json.dumps({"enabled": True, "next_due_at": time.time() - 1}),
        encoding="utf-8",
    )

    found = discover_wake_pending_owners(owners)
    assert [o.owner_id for o in found] == ["u-due"]


# ---------------------------------------------------------------------------
# F 批:父任务聚合收口 —— 准入机制(发现层退避 + 硬/软事实分层 + seed 硬先软后)。
# 真机实锤:215 个 feishu 测试号的 curator 软活(pending_reasons)每轮分页被种回登记表,
# 占满 64 容量池,真活 user-a 的 wake 硬事实按字母序最后被 LRU 逐出 → 唤醒永不消费 → 父任务不收口。
# ---------------------------------------------------------------------------


def test_curator_pending_within_failure_backoff_not_discovered(tmp_path) -> None:
    """失败退避窗口(300s)内,pending 的 curator 软活不判活——不再每轮分页占工位。"""
    owners = tmp_path / "owners"
    _write_curator_state(
        _owner_home(owners, "feishu", "users", "u-backoff"),
        pending_reasons=["turn_threshold"],
        last_failure_at=(datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat(),
        last_failure_code="CURATOR_MODEL_TIMEOUT",
    )

    assert discover_wake_pending_owners(owners) == []


def test_curator_pending_after_backoff_elapsed_discovered_as_soft(tmp_path) -> None:
    """退避窗口(300s)过后,pending 的 curator 软活恢复判活,但归为 soft(可被硬 owner 逐出)。"""
    owners = tmp_path / "owners"
    _write_curator_state(
        _owner_home(owners, "feishu", "users", "u-backoff"),
        pending_reasons=["turn_threshold"],
        last_failure_at=(datetime.now(timezone.utc) - timedelta(seconds=400)).isoformat(),
        last_failure_code="CURATOR_MODEL_TIMEOUT",
    )

    page = discover_wake_pending_owner_page(owners, limit=16)
    assert [o.owner_id for o in page.owners] == ["u-backoff"]
    assert [o.owner_id for o in page.soft_owners] == ["u-backoff"]
    assert page.hard_owners == ()


def test_curator_pending_without_failure_is_soft(tmp_path) -> None:
    """无失败记录的 pending curator 活 → soft(可被硬 owner 逐出),不再与硬事实平权。"""
    owners = tmp_path / "owners"
    _write_curator_state(_owner_home(owners, "feishu", "users", "u-soft"), pending_reasons=["turn_threshold"])

    page = discover_wake_pending_owner_page(owners, limit=16)
    assert [o.owner_id for o in page.owners] == ["u-soft"]
    assert [o.owner_id for o in page.soft_owners] == ["u-soft"]
    assert page.hard_owners == ()


def test_hard_fact_ignores_curator_failure_backoff(tmp_path) -> None:
    """curator 刚失败不掩盖硬事实:同一 owner 有待消费 wake 信号仍判 hard,必进池。"""
    owners = tmp_path / "owners"
    home = _owner_home(owners, "feishu", "users", "u-mixed")
    _write_curator_state(
        home,
        pending_reasons=["turn_threshold"],
        last_failure_at=(datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat(),
        last_failure_code="CURATOR_MODEL_TIMEOUT",
    )
    _write_wake_signal(_store_root(owners, "feishu", "users", "u-mixed", "runtime"), "urgent", "ws-1")

    page = discover_wake_pending_owner_page(owners, limit=16)
    assert [o.owner_id for o in page.owners] == ["u-mixed"]
    assert [o.owner_id for o in page.hard_owners] == ["u-mixed"]
    assert page.soft_owners == ()


def test_seed_registry_hard_owners_evict_soft_when_full(tmp_path) -> None:
    """登记表满时,分页种入硬 owner 必成功、软 owner 被拒——软活可以等,硬活不能饿死。"""
    from agent_py_agent.agent.owner_wake_discovery import (
        discover_wake_pending_owner_page,
    )

    owners = tmp_path / "owners"
    # 软(curator pending)owner 字母序在前,硬(policy 到期)owner 在后 → 同一页内先扫到软。
    _write_curator_state(_owner_home(owners, "feishu", "users", "u-a-soft1"), pending_reasons=["turn_threshold"])
    _write_curator_state(_owner_home(owners, "feishu", "users", "u-a-soft2"), pending_reasons=["turn_threshold"])
    for name in ("u-z-hard1", "u-z-hard2"):
        _write_policy(_store_root(owners, "feishu", "users", name, "runtime"), "p", enabled=True)
    registry = ActiveOwnerRegistry(max_owners=2)

    page = discover_wake_pending_owner_page(owners, limit=16)
    # owners = hard + soft(硬先软后);软 owner 虽字母序在前,分页内仍排在硬 owner 之后
    assert [o.owner_id for o in page.owners] == ["u-z-hard1", "u-z-hard2", "u-a-soft1", "u-a-soft2"]
    assert [o.owner_id for o in page.hard_owners] == ["u-z-hard1", "u-z-hard2"]
    assert [o.owner_id for o in page.soft_owners] == ["u-a-soft1", "u-a-soft2"]
    seeded = 0
    for owner in page.hard_owners:
        if registry.record(owner, hard=True):
            seeded += 1
    for owner in page.soft_owners:
        if registry.record(owner, hard=False):
            seeded += 1

    assert seeded == 2  # 只有硬 owner 种入,软 owner 全被拒
    ids = {o.owner_id for o in registry.snapshot()}
    assert ids == {"u-z-hard1", "u-z-hard2"}


def test_seed_registry_preserves_hard_owners_when_soft_evicted(tmp_path) -> None:
    """已入表软 owner 被新硬 owner 逐出(而非反过来);用 seed_registry_page_from_disk 全流程。"""
    owners = tmp_path / "owners"
    _write_curator_state(_owner_home(owners, "feishu", "users", "u-a-soft1"), pending_reasons=["turn_threshold"])
    _write_curator_state(_owner_home(owners, "feishu", "users", "u-a-soft2"), pending_reasons=["turn_threshold"])
    _write_policy(_store_root(owners, "feishu", "users", "u-z-hard1", "runtime"), "p", enabled=True)
    _write_policy(_store_root(owners, "feishu", "users", "u-z-hard2", "runtime"), "p", enabled=True)
    registry = ActiveOwnerRegistry(max_owners=2)

    seed_registry_page_from_disk(registry, owners, limit=16)

    assert {o.owner_id for o in registry.snapshot()} == {"u-z-hard1", "u-z-hard2"}
    assert registry.hard_snapshot() != []
    assert registry.soft_snapshot() == []


# ---------------------------------------------------------------------------
# 分页目录快照:一次枚举 + 整体排序供相邻页复用(owner 数 > 页大小时,网关的唤醒种入/
# orphan 发现会在相邻 tick 连跑相邻页,旧实现每页都重扫全部 owner home)。
# 快照只是查询投影:结构签名或 TTL 一变就重新枚举,owner 事实仍然逐页读盘裁决。
# ---------------------------------------------------------------------------


@pytest.fixture
def snapshots():
    """分页快照是模块级缓存:用例前后都清空,避免跨用例复用影响枚举计数与失效断言。"""
    from agent_py_agent.agent import owner_wake_discovery as module

    module._OWNER_HOME_SNAPSHOTS.clear()
    yield module
    module._OWNER_HOME_SNAPSHOTS.clear()


def _count_enumerations(module, monkeypatch) -> dict[str, int]:
    """统计 _candidate_owner_homes 被完整消费的次数(全量枚举的直接证据)。"""
    counter = {"calls": 0}
    original = module._candidate_owner_homes

    def counting(providers_root):
        counter["calls"] += 1
        yield from original(providers_root)

    monkeypatch.setattr(module, "_candidate_owner_homes", counting)
    return counter


def _paged_targets(
    module,
    owners: Path,
    *,
    limit: int,
    after_cursor=None,
    max_pages: int = 50,
) -> list[list[tuple[str, str, str]]]:
    """按游标链翻到终点,返回每页的 (provider, kind, owner_id) 列表。

    有界循环:游标不前进属于回归,必须显式失败而不是把测试挂死。
    """
    pages: list[list[tuple[str, str, str]]] = []
    cursor = after_cursor
    for _ in range(max_pages):
        page = module.discover_owner_home_page(owners, limit=limit, after_cursor=cursor)
        pages.append(
            [
                (target.identity.provider, target.identity.owner_kind, target.identity.owner_id)
                for target in page.targets
            ]
        )
        cursor = page.next_cursor
        if cursor is None:
            return pages
    raise AssertionError("pagination did not terminate")


def test_paged_sweep_enumerates_all_owner_homes_only_once(snapshots, monkeypatch, tmp_path) -> None:
    """冷建按128项推进；一个准备页后7个数据页，整轮只消费一次目录。"""
    owners = tmp_path / "owners"
    expected = {f"u{index:03d}" for index in range(200)}
    for owner_id in expected:
        _write_policy(_store_root(owners, "feishu", "users", owner_id, "runtime"), "p", enabled=True)
    counter = _count_enumerations(snapshots, monkeypatch)

    seen: list[str] = []
    pages = 0
    cursor = None
    while True:
        page = discover_wake_pending_owner_page(owners, limit=32, after_cursor=cursor)
        seen.extend(owner.owner_id for owner in page.owners)
        pages += 1
        cursor = page.next_cursor
        if cursor is None:
            break

    assert pages == 8  # 一个有续扫游标的冷建页，加ceil(200 / 32)个数据页。
    assert counter["calls"] == 1
    assert len(seen) == 200 == len(set(seen))
    assert set(seen) == expected

    # 紧接着再扫一轮(快照未过期、目录未变)复用同一份枚举:稳态下每轮只枚举一次。
    assert discover_wake_pending_owner_page(owners, limit=32).owners
    assert counter["calls"] == 1


def test_snapshot_reused_across_pages_keeps_same_page_boundaries(snapshots, tmp_path) -> None:
    """复用快照不改变分页边界:页大小/游标链产生的页切分与逐页枚举一致。"""
    owners = tmp_path / "owners"
    for index in range(5):
        _owner_home(owners, "feishu", "users", f"u{index}")

    pages = _paged_targets(snapshots, owners, limit=2)

    assert [[owner_id for _, _, owner_id in page] for page in pages] == [
        ["u0", "u1"],
        ["u2", "u3"],
        ["u4"],
    ]


def test_snapshot_invalidated_when_owner_added_mid_sweep(snapshots, monkeypatch, tmp_path) -> None:
    """分页途中新增 owner:签名变化 → 重新枚举,新 owner 在游标键之后被正常取到。"""
    owners = tmp_path / "owners"
    for index in range(6):
        _owner_home(owners, "feishu", "users", f"u{index}")
    counter = _count_enumerations(snapshots, monkeypatch)

    first = discover_owner_home_page(owners, limit=2)
    assert [target.identity.owner_id for target in first.targets] == ["u0", "u1"]
    bucket_dir = owners / "providers" / "feishu" / "users"
    signature_before = snapshots._owner_home_quick_signature(owners / "providers")

    _owner_home(owners, "feishu", "users", "u9")  # 键排在游标之后,仍应被本轮发现
    assert snapshots._owner_home_quick_signature(owners / "providers") != signature_before
    assert bucket_dir.is_dir()

    rest = _paged_targets(snapshots, owners, limit=2, after_cursor=first.next_cursor)
    ids = [owner_id for page in rest for _, _, owner_id in page]

    assert ids == ["u2", "u3", "u4", "u5", "u9"]
    assert len(ids) == len(set(ids))
    assert counter["calls"] == 2  # 页 1 一次 + 目录变化后重新枚举一次


def test_snapshot_invalidated_when_owner_removed_mid_sweep(snapshots, monkeypatch, tmp_path) -> None:
    """分页途中删除 owner:签名变化 → 重新枚举,已删 owner 不会作为幽灵项返回。"""
    owners = tmp_path / "owners"
    for index in range(6):
        _owner_home(owners, "feishu", "users", f"u{index}")
    counter = _count_enumerations(snapshots, monkeypatch)

    first = discover_owner_home_page(owners, limit=2)
    assert [target.identity.owner_id for target in first.targets] == ["u0", "u1"]

    shutil.rmtree(owners / "providers" / "feishu" / "users" / "u3")
    rest = _paged_targets(snapshots, owners, limit=2, after_cursor=first.next_cursor)
    ids = [owner_id for page in rest for _, _, owner_id in page]

    assert ids == ["u2", "u4", "u5"]
    assert "u3" not in ids
    assert counter["calls"] == 2


def test_snapshot_ttl_bound_forces_reenumeration(snapshots, monkeypatch, tmp_path) -> None:
    """TTL 上界:即使签名不变也不能无限期复用(负 TTL = 立即过期,逐页都必须重新枚举)。"""
    monkeypatch.setattr(snapshots, "_SNAPSHOT_TTL_SECONDS", -1.0)
    owners = tmp_path / "owners"
    for index in range(6):
        _owner_home(owners, "feishu", "users", f"u{index}")
    counter = _count_enumerations(snapshots, monkeypatch)

    pages = _paged_targets(snapshots, owners, limit=2)

    assert [owner_id for page in pages for _, _, owner_id in page] == [
        "u0",
        "u1",
        "u2",
        "u3",
        "u4",
        "u5",
    ]
    assert counter["calls"] == 3  # 3 页 = 3 次全量枚举:过期即失效


def test_owner_home_snapshot_cache_is_bounded(snapshots, tmp_path) -> None:
    """条目数上界:多套 providers 根也不会让快照缓存无限增长。"""
    for index in range(snapshots._SNAPSHOT_MAX_ENTRY_COUNT + 2):
        root = tmp_path / f"owners-{index}"
        _owner_home(root, "feishu", "users", "u0")
        discover_owner_home_page(root, limit=8)

    assert len(snapshots._OWNER_HOME_SNAPSHOTS) <= snapshots._SNAPSHOT_MAX_ENTRY_COUNT


def test_single_page_matches_full_enumeration_order(snapshots, monkeypatch, tmp_path) -> None:
    """owner 数 ≤ 页大小:结果与「直接全量枚举 + 整体排序」逐字一致(零行为变化)。"""
    owners = tmp_path / "owners"
    _owner_home(owners, "feishu", "groups", "g1")
    _owner_home(owners, "feishu", "users", "u1")
    _owner_home(owners, "wechat", "users", "u2")
    counter = _count_enumerations(snapshots, monkeypatch)
    expected = [
        (provider, owner_kind, owner_home.name)
        for provider, owner_kind, owner_home in sorted(
            snapshots._candidate_owner_homes(owners / "providers"),
            key=lambda item: (item[0], item[1], item[2].name),
        )
    ]
    assert expected == [
        ("feishu", "group", "g1"),
        ("feishu", "user", "u1"),
        ("wechat", "user", "u2"),
    ]

    first = discover_owner_home_page(owners, limit=64)
    again = discover_owner_home_page(owners, limit=64)

    for page in (first, again):
        assert [
            (target.identity.provider, target.identity.owner_kind, target.identity.owner_id)
            for target in page.targets
        ] == expected
        assert page.next_cursor is None
        assert page.scanned == 3
    assert counter["calls"] == 2  # 对照用的一次全量枚举 + 首页冷启动枚举(再次调用走快照)


def test_owner_facts_are_read_live_not_cached(snapshots, tmp_path) -> None:
    """快照只投影目录结构:同一份快照的后续页仍然逐页读盘判事实,不当第二套权威状态。"""
    owners = tmp_path / "owners"
    for index in range(4):
        _owner_home(owners, "feishu", "users", f"u{index}")

    first = discover_wake_pending_owner_page(owners, limit=2)
    assert first.owners == ()

    _write_policy(_store_root(owners, "feishu", "users", "u2", "runtime"), "p", enabled=True)
    second = discover_wake_pending_owner_page(owners, limit=2, after_cursor=first.next_cursor)

    assert [owner.owner_id for owner in second.owners] == ["u2"]


def test_concurrent_pagination_reads_consistent_pages(snapshots, tmp_path) -> None:
    """三个调用方在不同线程翻页(网关实况):共享快照不产生异常或缺失项。"""
    owners = tmp_path / "owners"
    expected = {f"u{index:03d}" for index in range(60)}
    for owner_id in expected:
        _write_policy(_store_root(owners, "feishu", "users", owner_id, "runtime"), "p", enabled=True)

    def sweep() -> set[str]:
        found: set[str] = set()
        cursor = None
        while True:
            page = discover_wake_pending_owner_page(owners, limit=16, after_cursor=cursor)
            found.update(owner.owner_id for owner in page.owners)
            cursor = page.next_cursor
            if cursor is None:
                return found

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: sweep(), range(8)))

    assert results == [expected] * 8


# LLM: 终态 run + 未完成收口事实必须仍被判定为硬事实：否则 Gateway 的 reconcile 车道
# 不会来推进待重试收口，恢复链永不执行（run/task 已终态、也没有 wake 信号）。
# 函数用途: 验证 runtime_closeout_pending 投影能让 owner 重新进入硬事实车道。
def test_owner_with_pending_runtime_closeout_is_a_hard_fact(tmp_path) -> None:
    owners = tmp_path / "owners"
    home = _owner_home(owners, "unknown", "users", "u-closeout")
    # 终态 run（无未完成状态）+ 待重试收口事实。
    run_dir = home / "agents" / "subagent-1"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "state.json").write_text(
        json.dumps(
            {
                "schema_version": "owner-agent-projection.v1",
                "agent_id": "subagent-1",
                "run_id": "subagent-1",
                "status": "FAILED",
                "runtime_closeout_pending": True,
            }
        ),
        encoding="utf-8",
    )

    found = discover_wake_pending_owners(owners)

    assert [(o.provider, o.owner_id) for o in found] == [("unknown", "u-closeout")]


# LLM: 反向用例——终态且没有待重试收口事实的 run 不得被当成硬事实，
# 否则每次 reconcile 都会无意义地扫全量 owner（软活不能伪装成硬活）。
# 函数用途: 验证终态 run 不会仅因存在就被判为硬事实。
def test_terminal_run_without_closeout_is_not_a_hard_fact(tmp_path) -> None:
    owners = tmp_path / "owners"
    home = _owner_home(owners, "unknown", "users", "u-quiet")
    _write_run(home, "subagent-1", "FAILED")

    found = discover_wake_pending_owners(owners)

    assert found == []


# LLM: 使用真实磁盘账本，只将终态 mtime 调旧；不模拟状态或发现结果。
# 函数用途: 创建大目录性能测试的历史终态和单个活跃账本。
def _settled_history(home, root_name="runs", count=100):
    day = home / root_name / "2026-10-20"
    old_ns = time.time_ns() - 120_000_000_000
    settled = set()
    for index in range(count + 1):
        path = day / f"run-{index:05d}" / "work" / "state.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"task_id": f"task-{index}", "status": "DONE" if index < count else "RUNNING"}))
        if index < count:
            os.utime(path, ns=(old_ns, old_ns))
            settled.add(path)
    _write_link(home, f"task-{count}", "active")
    return settled, path


# LLM: 在真正的 Path.stat/os.scandir 边界计数；调用者仅在测试体内持有 monkeypatch。
# 函数用途: 记录历史 state 文件 stat 与日期目录重枚举，防止只换扫描 API 而未降本。
def _count_history_io(monkeypatch, settled, day):
    calls = {"settled_stat": 0, "date_scan": 0}
    real_stat, real_scan = Path.stat, os.scandir

    # LLM: 只观察指定旧文件，其余参数、返回值和异常原样传递。
    # 函数用途: 记录每次旧终态文件的元数据读取。
    def stat(path, *args, **kwargs):
        if path in settled:
            calls["settled_stat"] += 1
        return real_stat(path, *args, **kwargs)

    # LLM: 只观察指定日期目录；不替换枚举结果。
    # 函数用途: 记录每次日期目录的子运行名枚举。
    def scandir(path):
        if Path(path) == day:
            calls["date_scan"] += 1
        return real_scan(path)

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(os, "scandir", scandir)
    return calls


# LLM: 两个账本布局共享同一合同；终态100条不应在稳态重新stat，RUNNING仍必须即刻检测。
# 函数用途: 验证发现和摘要共用历史缓存、活跃收口、日期枚举复用。
@pytest.mark.parametrize("root_name", ["runs", "tasks"])
def test_settled_history_skips_stats_and_detects_active_settlement(tmp_path, monkeypatch, root_name):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path / "home"
    settled, active = _settled_history(home, root_name)
    assert discovery.unfinished_task_ids(home) == ["task-100"]
    assert any(discovery._has_unfinished_task_ledger(home) for _ in range(8))
    with monkeypatch.context() as patch:
        calls = _count_history_io(patch, settled, active.parents[2])
        for _ in range(3):
            assert discovery.unfinished_task_ids(home) == ["task-100"]
            assert discovery._has_unfinished_task_ledger(home)
        assert calls == {"settled_stat": 0, "date_scan": 0}
        active.write_text(json.dumps({"task_id": "task-100", "status": "DONE"}))
        assert discovery.unfinished_task_ids(home) == []
        assert discovery._has_unfinished_task_ledger(home) is not True
        assert calls["settled_stat"] == 0


# LLM: 大链接目录混入lock sidecar，原子替换旧终态关联必须在下一次调用生效。
# 函数用途: 验证链接扫描和签名不重复stat旧终态，且目录变化立即失效。
def test_settled_links_reuse_metadata_and_atomic_replacement_invalidates(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path / "home"
    _, active = _settled_history(home)
    for index in range(100):
        _write_link(home, f"old-{index}", "completed")
    folder = home / "workspace/runtime/workspaces/ws-1/conversations/tasks"
    old_ns = time.time_ns() - 120_000_000_000
    settled = set(folder.glob("old-*.json"))
    for path in settled:
        os.utime(path, ns=(old_ns, old_ns))
        path.with_suffix(".lock").touch()
    assert discovery.unfinished_task_ids(home) == ["task-100"]
    assert any(discovery._has_unfinished_task_ledger(home) for _ in range(8))
    with monkeypatch.context() as patch:
        calls = _count_history_io(patch, settled, folder)
        assert discovery.unfinished_task_ids(home) == ["task-100"]
        assert discovery._has_unfinished_task_ledger(home)
        assert calls == {"settled_stat": 0, "date_scan": 0}
    replacement = folder / "replacement.tmp"
    replacement.write_text(json.dumps({"task_id": "task-100", "status": "completed"}))
    replacement.replace(folder / "task-100.json")
    assert discovery.unfinished_task_ids(home) == []
    assert discovery._has_unfinished_task_ledger(home) is not True
    assert active.exists()


# LLM: 大消息目录使用最近活跃集合；静态旧消息不应每轮stat，原地追加仍改变摘要。
# 函数用途: 验证单层签名缓存的稳态成本和最近消息追加失效。
def test_large_message_signature_reuses_history_and_detects_append(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    folder = tmp_path / "messages"
    folder.mkdir()
    old_ns = time.time_ns() - 120_000_000_000
    old = []
    for index in range(100):
        path = folder / f"thread-{index:03d}.jsonl"
        path.write_text("{}\n")
        os.utime(path, ns=(old_ns + index, old_ns + index))
        old.append(path)
    active = folder / "active.jsonl"
    active.write_text("{}\n")
    before = discovery._dir_entries_signature(folder, "*.jsonl")
    with monkeypatch.context() as patch:
        calls = _count_history_io(patch, set(old[:60]), folder)
        assert discovery._dir_entries_signature(folder, "*.jsonl") == before
        assert calls == {"settled_stat": 0, "date_scan": 0}
        with active.open("a") as stream:
            stream.write('{"new":true}\n')
        assert discovery._dir_entries_signature(folder, "*.jsonl") != before


# LLM: 元数据读取同时拦截Path与DirEntry，避免改换API后重复stat被漏计。
# 函数用途: 验证策展输入每个匹配文件最多读取一次元数据，不读取lock。
def test_curator_input_stats_each_jsonl_once(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    folder = tmp_path / "audit"
    folder.mkdir()
    for name in ("a.jsonl", "b.jsonl", "c.lock"):
        (folder / name).write_text("{}\n")
    calls = []
    path_stat, entry_stat = Path.stat, os.DirEntry.stat

    # LLM: 原样执行stat，只记录被测audit目录下的文件读取。
    # 函数用途: 为两种扫描API提供相同的元数据计数器。
    def stat(path, *args, **kwargs):
        if Path(path.path if isinstance(path, os.DirEntry) else path).parent == folder:
            calls.append(path.name)
        return (entry_stat if isinstance(path, os.DirEntry) else path_stat)(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", stat)
        patch.setattr(os.DirEntry, "stat", stat)
        assert not discovery._curator_input_newer_than(tmp_path, time.time() + 3600)
    assert sorted(calls) == ["a.jsonl", "b.jsonl"]


# LLM: 配置位置不可见只能阻止无关联补关，不能掩盖默认位置已在跑的任务。
# 函数用途: 验证额外存储异常时默认任务发现仍按原合同工作。
def test_missing_extra_link_directory_keeps_default_active_tasks(tmp_path):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path / "home"
    _settled_history(home, count=1)
    assert discovery.unfinished_task_ids(home, conversation_tasks_dir=tmp_path / "missing") == ["task-1"]


# LLM: 原地修改旧终态不改变日期目录；用monotonic推进兜底复核，不依赖sleep。
# 函数用途: 验证历史缓存到期后从磁盘重读，且新增运行立即被发现。
def test_history_rechecks_external_terminal_edit_and_new_run(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path / "home"
    settled, active = _settled_history(home)
    assert discovery.unfinished_task_ids(home) == ["task-100"]
    assert any(discovery._has_unfinished_task_ledger(home) for _ in range(8))
    old = min(settled)
    old.write_text(json.dumps({"task_id": "reopened", "status": "RUNNING"}))
    _write_link(home, "reopened", "active")
    clock = time.monotonic()
    monkeypatch.setattr(discovery.time, "monotonic", lambda: clock + 61)
    assert set(discovery.unfinished_task_ids(home)) == {"task-100", "reopened"}
    assert discovery._has_unfinished_task_ledger(home)
    new = active.parents[2] / "new-run" / "work" / "state.json"
    new.parent.mkdir(parents=True)
    new.write_text(json.dumps({"task_id": "new", "status": "RUNNING"}))
    _write_link(home, "new", "active")
    assert set(discovery.unfinished_task_ids(home)) == {"task-100", "reopened", "new"}


# LLM: 固定真实DirEntry的顺序，悬空项不能让后续有效输入被跳过。
# 函数用途: 回归独立审查发现的单项消失掩盖同目录输入问题。
def test_curator_dangling_entry_does_not_hide_newer_input(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from agent_py_agent.agent import owner_wake_discovery as discovery

    folder = tmp_path / "audit"
    folder.mkdir()
    (folder / "a.jsonl").symlink_to(folder / "missing")
    (folder / "b.jsonl").write_text("{}\n")
    real_scan = os.scandir

    # LLM: 只排序真实目录条目；不伪造文件或stat结果。
    # 函数用途: 稳定复现先遇悬空项、后遇有效输入的顺序。
    @contextmanager
    def ordered_scan(root):
        with real_scan(root) as entries:
            yield iter(sorted(entries, key=lambda entry: entry.name))

    monkeypatch.setattr(os, "scandir", ordered_scan)
    assert discovery._curator_input_newer_than(tmp_path, 0)


# LLM: 将状态LRU预算缩小模拟单日期超过预算；目录名投影仍必须复用。
# 函数用途: 防止大日期目录完整构建后自淘汰，造成每轮冷扫描。
def test_directory_projection_outlives_status_lru_budget(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path / "home"
    settled, active = _settled_history(home, count=40)
    monkeypatch.setattr(discovery, "_TASK_STATUS_CACHE_MAX_ENTRIES_COUNT", 32)
    assert discovery.unfinished_task_ids(home) == ["task-40"]
    with monkeypatch.context() as patch:
        calls = _count_history_io(patch, settled, active.parents[2])
        assert discovery.unfinished_task_ids(home) == ["task-40"]
        assert calls == {"settled_stat": 0, "date_scan": 0}


# LLM: 确定性模拟一次耗时超过TTL的真实元数据扫描，不模拟文件状态或摘要结果。
# 函数用途: 防止大消息目录扫描结束时TTL已过，导致永远无法命中缓存。
def test_slow_flat_scan_starts_ttl_after_completion(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    folder = tmp_path / "messages"
    folder.mkdir()
    old_ns = time.time_ns() - 120_000_000_000
    for index in range(100):
        path = folder / f"{index}.jsonl"
        path.write_text("{}\n")
        os.utime(path, ns=(old_ns, old_ns))
    clock, reads = [1000.0], []
    original = discovery._directory_record

    # LLM: 真实读取后仅推进受控时钟，每条20ms使冷扫描超过1秒TTL。
    # 函数用途: 记录扫描量并重现生产慢盘上的缓存自过期。
    def slow_read(path, mode):
        result = original(path, mode)
        reads.append(path)
        clock[0] += 0.02
        return result

    monkeypatch.setattr(discovery.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(discovery, "_directory_record", slow_read)
    first = discovery._dir_entries_signature(folder, "*.jsonl")
    reads.clear()
    assert discovery._dir_entries_signature(folder, "*.jsonl") == first
    assert len(reads) == 32


# LLM: 未知账本状态不得被当成已沉淀终态跳过重检；修复为RUNNING后下一轮必须立即发现。
# 函数用途: 保证仅合法终态进入历史复用，未知状态保持每轮实时复核。
def test_unknown_ledger_status_remains_live_until_settled(tmp_path):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path / "home"
    _settled, active = _settled_history(home, count=40)
    old_ns = time.time_ns() - 120_000_000_000
    active.write_text(json.dumps({"task_id": "task-40", "status": "UNKNOWN_STATE"}))
    os.utime(active, ns=(old_ns, old_ns))
    assert discovery.unfinished_task_ids(home) == []
    active.write_text(json.dumps({"task_id": "task-40", "status": "RUNNING"}))
    assert discovery.unfinished_task_ids(home) == ["task-40"]


# LLM: PAUSED不唤醒但可恢复，旧mtime和未变日期目录不能令它落入60秒历史复核。
# 函数用途: 验证40条历史终态旁的暂停运行在原地恢复后下一次调用立即被发现。
def test_scaling_d_paused_run_resumes_without_date_directory_change(tmp_path):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path / "home"
    _settled, active = _settled_history(home, count=40)
    active.write_text(json.dumps({"task_id": "task-40", "status": "PAUSED"}))
    old_ns = time.time_ns() - 120_000_000_000
    os.utime(active, ns=(old_ns, old_ns))
    day = active.parents[2]
    before = day.stat().st_mtime_ns
    assert discovery.unfinished_task_ids(home) == []
    active.write_text(json.dumps({"task_id": "task-40", "status": "RUNNING"}))
    assert day.stat().st_mtime_ns == before
    assert discovery.unfinished_task_ids(home) == ["task-40"]


# LLM: 用真实投影及runtime登记覆盖孤儿误唤醒；closeout始终优先于缺失工作区和权威终态。
# 函数用途: 证明孤儿跳过不会吞掉真正活跃运行或待重试收口。
@pytest.mark.parametrize("runtime_status,closeout,expected", [
    (None, False, False), ("running", False, True), ("done", False, False),
    ("failed", False, False), ("cancelled", False, False), ("done", True, True),
])
def test_e905_dangling_projection_uses_runtime_authority(tmp_path, runtime_status, closeout, expected):
    from agent_py_agent.agent import owner_wake_discovery as discovery
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    home = tmp_path / "home"
    _write_run(home, "orphan", "PLANNING")
    run = home / "agents/orphan"
    (run / "workspace_locator.json").write_text(json.dumps({"workspace_root": str(tmp_path / "deleted")}))
    state = json.loads((run / "state.json").read_text())
    state["runtime_closeout_pending"] = closeout
    (run / "state.json").write_text(json.dumps(state))
    if runtime_status:
        repo = RuntimeRepository(home / "runtime.db")
        created = repo.record_run_creation(owner_id="local/main", goal="g", run_id="orphan")
        if runtime_status != "running":
            repo.settle_agent_run(agent_run_id=created["agent_run_id"], status=runtime_status,
                                  attempt_id=created["attempt_id"])
    assert discovery._has_unfinished_subagent_run(home) is expected


# LLM: 没有locator也不能用旧RUNNING覆盖runtime明确终态。
# 函数用途: 验证非孤儿陈旧状态也会受runtime终态过滤。
def test_e905_existing_workspace_terminal_runtime_is_skipped(tmp_path):
    from agent_py_agent.agent import owner_wake_discovery as discovery
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    home = tmp_path / "home"
    _write_run(home, "settled", "RUNNING")
    repo = RuntimeRepository(home / "runtime.db")
    created = repo.record_run_creation(owner_id="local/main", goal="g", run_id="settled")
    repo.settle_agent_run(agent_run_id=created["agent_run_id"], status="done", attempt_id=created["attempt_id"])
    assert not discovery._has_unfinished_subagent_run(home)


# LLM: 每轮预算有限但游标必须前进；不允许全量glob或永久饿死预算外运行。
# 函数用途: 验证有界扫描最终看见所有运行目录。
def test_e905_subagent_scan_is_bounded_and_eventually_visits_all(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path / "home"
    for index in range(9):
        _write_run(home, f"run-{index}", "DONE")
    monkeypatch.setattr(discovery, "_SUBAGENT_SCAN_MAX_DIRS", 2, raising=False)
    real_read = discovery.read_private_text
    reads = []
    # LLM: 只计数被测owner的state读取，不替代实际文件内容。
    # 函数用途: 检查一次调用没有读取超预算状态文件。
    def read(path, *args, **kwargs):
        if path.name == "state.json" and home in path.parents:
            reads.append(path)
        return real_read(path, *args, **kwargs)
    monkeypatch.setattr(discovery, "read_private_text", read)
    visited, outcomes = set(), []
    for _ in range(6):
        reads.clear()
        outcomes.append(discovery._has_unfinished_subagent_run(home))
        assert len(reads) <= 2
        visited.update(reads)
    assert len(visited) == 9
    assert outcomes[:5] == [True, True, True, True, False]


# LLM: 三个真实目录分两页，前页正事实必须覆盖尾页；测试不替换分页器或状态读取。
# 函数用途: 复现活跃或待收口运行被后续终态页覆盖成无工作的回归。
@pytest.mark.parametrize("closeout", [False, True])
def test_r1_positive_subagent_page_survives_tail_and_cache(tmp_path, monkeypatch, closeout):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path / "home"
    for name in ("first", "second", "third"):
        _write_run(home, name, "DONE")
    with os.scandir(home / "agents") as entries:
        first = Path(next(entries).path) / "state.json"
    first.write_text(json.dumps({"status": "DONE" if closeout else "RUNNING", "runtime_closeout_pending": closeout}))
    monkeypatch.setattr(discovery, "_SUBAGENT_SCAN_MAX_DIRS", 2)
    assert [discovery._has_unfinished_subagent_run(home) for _ in range(4)] == [True] * 4


# LLM: 缓存成本阈值置零只固定慢路径，不伪造签名、状态或hard谓词；不能将二次probe的尾页缓存为none。
# 函数用途: 经真实owner缓存入口复现分页与重复判定的组合错误。
def test_r1_owner_fact_cache_does_not_cache_tail_as_none(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path / "home"
    for name in ("first", "second", "third"):
        _write_run(home, name, "DONE")
    with os.scandir(home / "agents") as entries:
        (Path(next(entries).path) / "state.json").write_text('{"status":"RUNNING"}')
    monkeypatch.setattr(discovery, "_SUBAGENT_SCAN_MAX_DIRS", 2)
    monkeypatch.setattr(discovery, "_FACT_MIN_CACHED_SECONDS", 0)
    monkeypatch.setattr(discovery, "_owner_has_soft_facts", lambda *a, **k: False)
    assert [discovery._owner_fact_kind(home) for _ in range(3)] == ["hard"] * 3


# LLM: 直接核外层签名的实际stat预算，叶谓词有界不能代替整条路径预算。
# 函数用途: 禁止agents签名再全量glob，并限制单次签名最多读取一页状态元数据。
def test_r1_agents_signature_is_bounded(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path / "home"
    for index in range(7):
        _write_run(home, str(index), "DONE")
    monkeypatch.setattr(discovery, "_SUBAGENT_SCAN_MAX_DIRS", 2)
    real_glob, real_stat, visits = Path.glob, Path.stat, []
    # LLM: 仅拒绝目标agents的全量模式，其余目录仍执行真实查询。
    # 函数用途: 将外层无界枚举变为明确失败。
    def glob(path, pattern):
        assert not (path == home / "agents" and pattern == "*/state.json"), "agents签名不得全量glob"
        return real_glob(path, pattern)
    # LLM: 不替代stat结果，仅记录被测状态文件的实际探测。
    # 函数用途: 统计签名对状态叶的元数据读取数。
    def observe(path, *args, **kwargs):
        if path.name == "state.json" and path.parent.parent == home / "agents":
            visits.append(path)
        return real_stat(path, *args, **kwargs)
    monkeypatch.setattr(Path, "glob", glob)
    monkeypatch.setattr(Path, "stat", observe)
    discovery._owner_fact_signature(home)
    assert len(visits) <= 2


# LLM: 使用真实目录枚举确定首页位置，默认预算不改生产常量；只在临时owner中写入RUNNING或closeout事实。
# 函数用途: 构造恰好超过一页且正事实在首页的投影，返回其真实状态文件。
def _r2_positive_scan_home(tmp_path, budget, closeout):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path / "busy"
    for index in range((budget or discovery._SUBAGENT_SCAN_MAX_DIRS) + 1):
        _write_run(home, f"run-{index}", "DONE")
    with os.scandir(home / "agents") as entries:
        state = Path(next(entries).path) / "state.json"
    state.write_text(json.dumps({"status": "DONE" if closeout else "RUNNING",
                                 "runtime_closeout_pending": closeout}))
    return home, state


# LLM: 不替代分页器、谓词或磁盘状态；32个已穷尽安静owner不能淘汰忙owner尚未读完的正事实。
# 函数用途: 覆盖缩小及真实默认预算下RUNNING和closeout的跨owner尾页回归。
@pytest.mark.parametrize("budget", [2, None], ids=["small", "default"])
@pytest.mark.parametrize("closeout", [False, True], ids=["running", "closeout"])
def test_r2_positive_scan_survives_32_quiet_owners(tmp_path, monkeypatch, budget, closeout):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    if budget is not None:
        monkeypatch.setattr(discovery, "_SUBAGENT_SCAN_MAX_DIRS", budget)
    home, state = _r2_positive_scan_home(tmp_path, budget, closeout)
    original = state.read_bytes()
    assert discovery._has_unfinished_subagent_run(home) is True
    for index in range(32):
        quiet = tmp_path / f"quiet-{index}"
        _write_run(quiet, "settled", "DONE")
        assert discovery._has_unfinished_subagent_run(quiet) is False
    assert state.read_bytes() == original
    assert discovery._has_unfinished_subagent_run(home) is True
    # 扫描结束后的下一轮不应永久黏住旧正事实。
    state.write_text('{"status":"DONE"}')
    assert discovery._has_unfinished_subagent_run(home) is True  # 尚未穷尽，保守未知。
    assert discovery._has_unfinished_subagent_run(home) is False


# LLM: 只固定缓存准入成本阈值并隔离软事实，快路径与真实二次探测都必须保住同一次分页的正事实。
# 函数用途: 从真实owner外层入口验证32个安静owner交错后的两条成本分支。
@pytest.mark.parametrize("threshold", [float("inf"), 0], ids=["cheap", "reprobe"])
@pytest.mark.parametrize("closeout", [False, True], ids=["running", "closeout"])
def test_r2_outer_fact_survives_quiet_owner_interleaving(tmp_path, monkeypatch, threshold, closeout):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    monkeypatch.setattr(discovery, "_SUBAGENT_SCAN_MAX_DIRS", 2)
    monkeypatch.setattr(discovery, "_FACT_MIN_CACHED_SECONDS", threshold)
    monkeypatch.setattr(discovery, "_owner_has_soft_facts", lambda *a, **k: False)
    home, _state = _r2_positive_scan_home(tmp_path, 2, closeout)
    assert discovery._has_unfinished_subagent_run(home)
    for index in range(32):
        quiet = tmp_path / f"quiet-{index}"
        _write_run(quiet, "settled", "DONE")
        assert not discovery._has_unfinished_subagent_run(quiet)
    assert discovery._owner_fact_kind(home) == "hard"


# LLM: 阈值零确保真实none缓存已准入；不改签名/叶谓词/状态读取，locator或所选工作区恢复必须立即变hard。
# 函数用途: 复现R2-F1及locator不变、仅原路径恢复存在的同源变体。
@pytest.mark.parametrize("change", ["locator", "workspace", "payload_workspace"])
def test_r2_workspace_readset_invalidates_none_cache(tmp_path, monkeypatch, change):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    monkeypatch.setattr(discovery, "_FACT_MIN_CACHED_SECONDS", 0)
    monkeypatch.setattr(discovery, "_owner_has_soft_facts", lambda *a, **k: False)
    home = tmp_path / "home"
    _write_run(home, "orphan", "RUNNING")
    run = home / "agents/orphan"
    workspace = tmp_path / "missing-workspace"
    locator = run / "workspace_locator.json"
    if change == "payload_workspace":
        state = json.loads((run / "state.json").read_text())
        state["task_root"] = str(workspace)
        (run / "state.json").write_text(json.dumps(state))
    else:
        locator.write_text(json.dumps({"workspace_root": str(workspace)}))
    state_before = (run / "state.json").read_bytes()
    assert discovery._owner_fact_kind(home) == "none"
    assert discovery._cached_owner_fact_kind(str(home)).kind == "none"
    if change == "locator":
        workspace = tmp_path / "existing-workspace"
        workspace.mkdir()
        locator.write_text(json.dumps({"workspace_root": str(workspace)}))
    else:
        workspace.mkdir()
    assert (run / "state.json").read_bytes() == state_before
    assert discovery._owner_fact_kind(home) == "hard"
    assert discovery._has_unfinished_subagent_run(home) is True


# LLM: 孤儿过滤同时读canonical和存量data库，任一真实新登记都必须使否定缓存失效；不模拟SQLite结果。
# 函数用途: 核对新增runtime读源的签名覆盖，防止只修locator后仍漏唤醒。
@pytest.mark.parametrize("relative", ["runtime.db", "data/runtime.db"])
def test_r2_runtime_readset_invalidates_none_cache(tmp_path, monkeypatch, relative):
    from agent_py_agent.agent import owner_wake_discovery as discovery
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    monkeypatch.setattr(discovery, "_FACT_MIN_CACHED_SECONDS", 0)
    monkeypatch.setattr(discovery, "_owner_has_soft_facts", lambda *a, **k: False)
    home = tmp_path / "home"
    _write_run(home, "orphan", "RUNNING")
    (home / "agents/orphan/workspace_locator.json").write_text(
        json.dumps({"workspace_root": str(tmp_path / "deleted")}))
    assert discovery._owner_fact_kind(home) == "none"
    assert discovery._cached_owner_fact_kind(str(home)).kind == "none"
    path = home / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    repo = RuntimeRepository(path)
    repo.record_run_creation(owner_id="local/main", goal="g", run_id="orphan")
    assert discovery._owner_fact_kind(home) == "hard"


# LLM: 缺失转为NotADirectory必须绕过旧none缓存；只变更owner外的临时父路径，不模拟stat或清缓存。
# 函数用途: 验证签名与业务对工作区不可判读错误保持相同保守语义。
def test_r2_workspace_error_cannot_reuse_missing_cache(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    monkeypatch.setattr(discovery, "_FACT_MIN_CACHED_SECONDS", 0)
    monkeypatch.setattr(discovery, "_owner_has_soft_facts", lambda *a, **k: False)
    home = tmp_path / "home"
    _write_run(home, "orphan", "RUNNING")
    parent = tmp_path / "workspace-parent"
    parent.mkdir()
    locator = home / "agents/orphan/workspace_locator.json"
    locator.write_text(json.dumps({"workspace_root": str(parent / "workspace")}))
    before = locator.read_bytes()
    assert discovery._owner_fact_kind(home) == "none"
    assert discovery._cached_owner_fact_kind(str(home)).kind == "none"
    parent.rmdir()
    parent.write_text("not-a-directory")
    assert locator.read_bytes() == before
    assert discovery._has_unfinished_subagent_run(home) is True
    assert discovery._owner_fact_kind(home) == "hard"


def test_directory_projection_reads_state_outside_global_lock(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    root = tmp_path / "runs" / "2026-12-04"
    state = root / "run-1" / "work" / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"task_id": "task-1", "status": "RUNNING"}))
    read_record = discovery._directory_record

    def assert_unlocked(path, mode):
        assert not discovery._DIRECTORY_SCAN_LOCK._is_owned()
        return read_record(path, mode)

    monkeypatch.setattr(discovery, "_directory_record", assert_unlocked)
    assert discovery._directory_scan(root, "ledger").active_rows[0][0] == "task-1"


# 函数用途: 把旧目录的定位写进关联，保留跨页历史和任意旧目录名。
def _linked_history(home, family="runs"):
    settled, active = _settled_history(home, family)
    folder = home / "workspace/runtime/workspaces/ws-1/conversations/tasks"
    for path in (*settled, active):
        task_id = json.loads(path.read_text())["task_id"]
        (folder / f"{task_id}.json").write_text(json.dumps({
            "task_id": task_id, "status": "active" if path == active else "completed",
            "task_path": str(path.parents[1].relative_to(home)),
        }))
    return active


@pytest.mark.parametrize("owner_parts", [("local", "main"), ("providers", "feishu", "users", "resolved-owner")])
def test_unfinished_task_scan_resumes_after_deadline(tmp_path, monkeypatch, owner_parts):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path.joinpath(*owner_parts)
    _linked_history(home, "tasks")
    now = [0.0]
    read_record = discovery._unfinished_task_record
    read_paths = []

    # 函数用途: 一次点读就用完本片时间，核对下一片从原位置继续。
    def slow_record(root, path, mode, task_id):
        read_paths.append(path)
        now[0] += 1
        return read_record(root, path, mode, task_id)

    monkeypatch.setattr(discovery.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(discovery, "_unfinished_task_record", slow_record)
    cursor = None
    for turn in range(256):
        scan = discovery.unfinished_task_ids_slice(
            home, cursor=cursor, entry_limit=8, time_budget=0.5,
        )
        if scan.complete:
            break
        assert scan.cursor is not None
        assert scan.task_ids == ()
        cursor = scan.cursor
    assert turn > 1
    assert scan.complete
    assert scan.task_ids == ("task-100",)
    assert len(read_paths) == len(set(read_paths))


def test_directory_projection_does_not_replace_newer_nested_state(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    _, state = _settled_history(tmp_path)
    day = state.parents[2]
    assert discovery._directory_scan(day, "ledger").active_rows
    dates_stamp = discovery._directory_fp(day)
    older_read = Event()
    release_older = Event()
    refresh = discovery._refresh_directory_projection

    def pause_older(*args):
        result = refresh(*args)
        if result.active_rows:
            older_read.set()
            assert release_older.wait(5)
        return result

    monkeypatch.setattr(discovery, "_refresh_directory_projection", pause_older)
    with ThreadPoolExecutor(max_workers=1) as pool:
        older = pool.submit(discovery._directory_scan, day, "ledger")
        try:
            assert older_read.wait(5)
            state.write_text(json.dumps({"task_id": "task-100", "status": "DONE"}))
            assert discovery._directory_fp(day) == dates_stamp
            newer = discovery._directory_scan(day, "ledger")
            assert newer.active_rows == ()
        finally:
            release_older.set()
        assert older.result(timeout=5) is newer
    assert discovery._directory_scan(day, "ledger").active_rows == ()


@pytest.mark.parametrize("owner_parts", [("local", "main"), ("providers", "feishu", "users", "resolved-owner")])
def test_unfinished_task_scan_read_error_discards_coverage(tmp_path, monkeypatch, owner_parts):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path.joinpath(*owner_parts)
    active = _linked_history(home, "tasks")
    read = discovery.read_bytes_beneath

    # 函数用途: 拒绝目标账本所在日期的读取，不依赖整目录枚举。
    def deny_date(root, parts, *, max_bytes=None):
        if root.joinpath(*parts).is_relative_to(active.parents[2]):
            raise PermissionError("test: date directory temporarily unavailable")
        return read(root, parts, max_bytes=max_bytes)

    with monkeypatch.context() as patch:
        patch.setattr(discovery, "read_bytes_beneath", deny_date)
        scan = discovery.unfinished_task_ids_slice(home, entry_limit=1024, time_budget=5)
    assert scan.stop_reason == "source_unreadable"
    assert not scan.complete and scan.cursor is None and scan.task_ids == ()
    recovered = discovery.unfinished_task_ids_slice(home, entry_limit=1024, time_budget=5)
    assert recovered.complete and recovered.task_ids == ("task-100",)


def test_unfinished_task_scan_detects_nested_generation_change(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    active = _linked_history(tmp_path)
    day = active.parents[2]
    dates_stamp = discovery._directory_fp(day)
    read_record = discovery._unfinished_task_record

    # 函数用途: 读完账本后立即原子换代，保留原有竞态窗口。
    def replace_after_read(root, path, mode, task_id):
        result = read_record(root, path, mode, task_id)
        if path == active:
            replacement = active.with_suffix(".tmp")
            replacement.write_text(json.dumps({"task_id": "task-100", "status": "DONE"}))
            replacement.replace(active)
            assert discovery._directory_fp(day) == dates_stamp
        return result

    with monkeypatch.context() as patch:
        patch.setattr(discovery, "_unfinished_task_record", replace_after_read)
        scan = discovery.unfinished_task_ids_slice(tmp_path, entry_limit=1024, time_budget=5)
    assert scan.stop_reason == "source_changed"
    assert not scan.complete and scan.cursor is None and scan.task_ids == ()
    recovered = discovery.unfinished_task_ids_slice(tmp_path, entry_limit=1024, time_budget=5)
    assert recovered.complete and recovered.task_ids == ()


@pytest.mark.parametrize("existing_workspace", [False, True])
def test_unfinished_task_closeout_guards_new_link_directory(tmp_path, monkeypatch, existing_workspace):
    from agent_py_agent.agent import owner_wake_discovery as discovery
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    repo = RuntimeRepository(tmp_path / "runtime.db")
    task_id = "gwreq-new-link-directory"
    created = repo.record_run_creation(
        owner_id="local/main", goal="g", conversation_task_id=task_id, run_id=task_id, role="main",
    )
    repo.settle_agent_run(agent_run_id=created["agent_run_id"], status="done", attempt_id=created["attempt_id"])
    workspaces = tmp_path / "workspace" / "runtime" / "workspaces"
    workspaces.mkdir(parents=True)
    conversations = workspaces / "ws-new" / "conversations"
    if existing_workspace:
        conversations.mkdir(parents=True)

    settle = RuntimeRepository.settle_task_run_if_agent_tree_terminal
    committed = []

    def create_link_before_closeout(current, **kwargs):
        task_dir = conversations / "tasks"
        task_dir.mkdir(parents=True)
        (task_dir / f"{task_id}.json").write_text(json.dumps({"task_id": task_id, "status": "active"}))
        result = settle(current, **kwargs)
        committed.append(result["settled"])
        return result

    monkeypatch.setattr(RuntimeRepository, "settle_task_run_if_agent_tree_terminal", create_link_before_closeout)
    scan = discovery.unfinished_task_ids_slice(tmp_path, entry_limit=512, time_budget=5)
    assert committed == [False]
    assert scan.stop_reason == "source_changed"
    assert not scan.complete and scan.cursor is None
    with repo._runtime_connection() as conn:
        closed_at = conn.execute(
            "SELECT closed_at FROM task_runs WHERE task_run_id = ?", (created["task_run_id"],),
        ).fetchone()[0]
    assert closed_at == 0


@pytest.mark.parametrize("owner_parts", [("local", "main"), ("providers", "feishu", "users", "resolved-owner")])
def test_unfinished_task_scan_keeps_independent_positive_with_bad_legacy_leaf(tmp_path, owner_parts):
    from agent_py_agent.agent import owner_wake_discovery as discovery
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    home = tmp_path.joinpath(*owner_parts)
    _linked_history(home)
    broken = home / "tasks" / "2026-09-01" / "old-run" / "work" / "state.json"
    broken.parent.mkdir(parents=True)
    broken.write_text('{"task_id": "other-task", ')
    repo = RuntimeRepository(home / "runtime.db")
    orphan = repo.record_run_creation(
        owner_id="/".join(owner_parts), goal="g", conversation_task_id="gwreq-terminal",
        run_id="gwreq-terminal", role="main",
    )
    repo.settle_agent_run(agent_run_id=orphan["agent_run_id"], status="done", attempt_id=orphan["attempt_id"])

    cursor = None
    for turn in range(256):
        scan = discovery.unfinished_task_ids_slice(
            home, cursor=cursor, entry_limit=8, time_budget=5,
        )
        if scan.cursor is None:
            break
        assert not scan.complete and scan.task_ids == ()
        cursor = scan.cursor
    assert turn > 1
    # 没有关联指向这份损坏的旧账本，既不读它，也不影响其它任务补关。
    assert scan.complete and scan.stop_reason == "complete"
    assert scan.task_ids == ("task-100",)
    with repo._runtime_connection() as conn:
        closed_at = conn.execute(
            "SELECT closed_at FROM task_runs WHERE task_run_id = ?", (orphan["task_run_id"],),
        ).fetchone()[0]
    assert closed_at > 0


def _seed_disabled_policy_page(owner_home: Path, count: int) -> tuple[Path, set[Path]]:
    store = owner_home / "workspace" / "runtime" / "workspaces" / "main" / "conversations"
    policy_dir = store / "progress_policies"
    policy_dir.mkdir(parents=True)
    paths = {policy_dir / f"policy-{index:03}.json" for index in range(count)}
    for path in sorted(paths):
        path.write_text('{"enabled": false}', encoding="utf-8")
    return store, paths


def _record_policy_page_reads(discovery, monkeypatch) -> list[Path]:
    reads: list[Path] = []
    check = discovery._policy_due

    def record(path, *args, **kwargs):
        reads.append(path)
        return check(path, *args, **kwargs)

    monkeypatch.setattr(discovery, "_policy_due", record)
    return reads


def test_recovery_policy_pages_resume_across_257_interleaved_owners(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    # 此用例固定按条数切页，避免繁忙磁盘让墙钟提前截断这一页。
    monkeypatch.setattr(discovery, "STORAGE_LANE_SLICE_MS", 10_000)
    reads = _record_policy_page_reads(discovery, monkeypatch)
    homes_and_stores = []
    for index in range(257):
        home = (
            tmp_path / "local" / "main" if index == 0
            else tmp_path / "providers" / "feishu" / "users" / f"user-{index:03}"
        )
        store, paths = _seed_disabled_policy_page(home, 65)
        reads.clear()
        assert not discovery._has_enabled_progress_policy(store, owner_home=home)
        assert len(reads) == 64
        [tail] = paths.difference(reads)
        tail.write_text('{"enabled": true}', encoding="utf-8")
        homes_and_stores.append((home, store, tail))

    for home, store, tail in homes_and_stores:
        reads.clear()
        assert discovery._has_enabled_progress_policy(store, owner_home=home) is True
        assert reads == [tail]


def test_recovery_policy_exact_page_then_empty_eof_does_not_restart(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    reads = _record_policy_page_reads(discovery, monkeypatch)
    store, paths = _seed_disabled_policy_page(tmp_path, 64)
    partial_deadlines: list[float] = []
    assert not discovery._has_enabled_progress_policy(store, owner_home=tmp_path, deadline_out=partial_deadlines)
    assert partial_deadlines
    assert len(reads) == 64 and set(reads) == paths

    reads.clear()
    eof_deadlines: list[float] = []
    assert discovery._has_enabled_progress_policy(store, owner_home=tmp_path, deadline_out=eof_deadlines) is False
    assert reads == []
    assert eof_deadlines == []


def test_recovery_policy_match_retains_unconsumed_page_tail(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    reads = _record_policy_page_reads(discovery, monkeypatch)
    store, paths = _seed_disabled_policy_page(tmp_path, 65)
    assert not discovery._has_enabled_progress_policy(store, owner_home=tmp_path)
    assert len(reads) == 64
    first, second = reads[:2]
    assert discovery._has_enabled_progress_policy(store, owner_home=tmp_path) is False
    assert len(reads) == 65 and set(reads) == paths

    first.write_text('{"enabled": true}', encoding="utf-8")
    second.write_text('{"enabled": true}', encoding="utf-8")
    reads.clear()
    assert discovery._has_enabled_progress_policy(store, owner_home=tmp_path) is True
    assert reads == [first]
    first.write_text('{"enabled": false}', encoding="utf-8")

    reads.clear()
    assert discovery._has_enabled_progress_policy(store, owner_home=tmp_path) is True
    assert reads == [second]


def test_recovery_policy_page_survives_process_restart(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path / "providers" / "feishu" / "users" / "restart-owner"
    reads = _record_policy_page_reads(discovery, monkeypatch)
    store, paths = _seed_disabled_policy_page(home, 65)
    assert not discovery._has_enabled_progress_policy(store, owner_home=home)
    assert len(reads) == 64
    [tail] = paths.difference(reads)
    tail.write_text('{"enabled": true}', encoding="utf-8")

    script = (
        "from pathlib import Path\n"
        "from sys import argv\n"
        "from agent_py_agent.agent.owner_wake_discovery import _has_enabled_progress_policy\n"
        "assert _has_enabled_progress_policy(Path(argv[1]), owner_home=Path(argv[2])) is True\n"
    )
    checked = subprocess.run(
        [sys.executable, "-c", script, str(store), str(home)],
        cwd=Path(discovery.__file__).resolve().parents[2], capture_output=True, text=True, timeout=15, check=False,
    )
    assert checked.returncode == 0, checked.stderr


def test_recovery_policy_page_restarts_on_source_generation_change(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    reads = _record_policy_page_reads(discovery, monkeypatch)
    store, paths = _seed_disabled_policy_page(tmp_path, 65)
    assert not discovery._has_enabled_progress_policy(store, owner_home=tmp_path)
    assert len(reads) == 64
    first = reads[0]
    for path in paths:
        if path != first:
            path.unlink()
    first.write_text('{"enabled": true}', encoding="utf-8")

    reads.clear()
    assert discovery._has_enabled_progress_policy(store, owner_home=tmp_path) is True
    assert reads == [first]


def test_recovery_wake_match_retains_unconsumed_page_tail(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as discovery

    home = tmp_path / "local" / "main"
    store = home / "workspace" / "runtime" / "workspaces" / "main" / "conversations"
    urgent = store / "wake_queue" / "urgent"
    urgent.mkdir(parents=True)
    for index in range(65):
        (urgent / f"wake-{index:03}.json").write_text('{"blocked": true}', encoding="utf-8")
    reads = []
    record_matches = discovery._wake_record_matches

    def track(owner_home, path):
        reads.append(path)
        return record_matches(owner_home, path)

    monkeypatch.setattr(discovery, "_wake_record_matches", track)
    monkeypatch.setattr(discovery, "_source_recovery_blocked", lambda _home, payload: payload.get("blocked", False))
    assert not discovery._has_pending_wake_signal(store, owner_home=home)
    assert len(reads) == 64
    first, second = reads[:2]
    assert discovery._has_pending_wake_signal(store, owner_home=home) is False
    assert len(reads) == 65

    first.write_text('{"status": "pending"}', encoding="utf-8")
    second.write_text('{"status": "pending"}', encoding="utf-8")
    reads.clear()
    assert discovery._has_pending_wake_signal(store, owner_home=home) is True
    assert reads == [first]
    first.write_text('{"blocked": true}', encoding="utf-8")

    reads.clear()
    assert discovery._has_pending_wake_signal(store, owner_home=home) is True
    assert reads == [second]


@pytest.mark.parametrize("owner_parts", [("local", "main"), ("providers", "feishu", "users", "resolved-owner")])
def test_unfinished_task_scan_keeps_unchanged_positive_on_independent_generation_change(
    tmp_path, monkeypatch, owner_parts,
):
    from agent_py_agent.agent import owner_wake_discovery as discovery
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    home = tmp_path.joinpath(*owner_parts)
    _linked_history(home)
    changing = home / "tasks" / "2026-09-01" / "legacy-run" / "work" / "state.json"
    changing.parent.mkdir(parents=True)
    changing.write_text(json.dumps({"task_id": "changing-task", "status": "RUNNING"}))
    link = home / "workspace/runtime/workspaces/ws-1/conversations/tasks/changing-task.json"
    link.write_text(json.dumps({
        "task_id": "changing-task", "status": "active", "task_path": str(changing.parents[1]),
    }))
    repo = RuntimeRepository(home / "runtime.db")
    orphan = repo.record_run_creation(
        owner_id="/".join(owner_parts), goal="g", conversation_task_id="gwreq-terminal",
        run_id="gwreq-terminal", role="main",
    )
    repo.settle_agent_run(agent_run_id=orphan["agent_run_id"], status="done", attempt_id=orphan["attempt_id"])

    state_fp = discovery._unfinished_task_state_fp
    changing_read_count = 0
    read = discovery.read_bytes_beneath
    bytes_read = 0

    # 函数用途: 只记实际读回的字节，便于区分时间、条数和字节预算耗尽。
    def measure_read(root, parts, *, max_bytes=None):
        nonlocal bytes_read
        data = read(root, parts, max_bytes=max_bytes)
        if data is not None:
            bytes_read += len(data)
        return data

    def replace_before_verification(path, mode):
        nonlocal changing_read_count
        if path == changing:
            changing_read_count += 1
            if changing_read_count == 2:
                replacement = changing.with_suffix(".tmp")
                replacement.write_text(json.dumps({"task_id": "changing-task", "status": "DONE"}))
                replacement.replace(changing)
        return state_fp(path, mode)

    monkeypatch.setattr(discovery, "_unfinished_task_state_fp", replace_before_verification)
    monkeypatch.setattr(discovery, "read_bytes_beneath", measure_read)
    scan = discovery.unfinished_task_ids_slice(home, entry_limit=1024, time_budget=5)
    assert changing_read_count >= 2
    assert not scan.complete and scan.cursor is None, (
        f"{scan.stop_reason}，实读 {bytes_read}/{discovery.STORAGE_LANE_SLICE_BYTES} 字节，"
        f"剩余 {scan.cursor.remaining} 步、{scan.cursor.deadline - discovery.time.monotonic()} 秒"
        if scan.cursor is not None else scan
    )
    assert scan.stop_reason == "source_changed"
    assert scan.task_ids == ("task-100",)
    with repo._runtime_connection() as conn:
        closed_at = conn.execute(
            "SELECT closed_at FROM task_runs WHERE task_run_id = ?", (orphan["task_run_id"],),
        ).fetchone()[0]
    assert closed_at > 0


def test_slow_wake_directory_page_publishes_unconsumed_names(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent import owner_wake_discovery as discovery

    store, names = _seed_disabled_policy_page(tmp_path, 65)
    directory = store / "progress_policies"
    clock = [10.0]
    monkeypatch.setattr(discovery, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))

    def check_deadline(deadline):
        if clock[0] >= deadline:
            raise BlockingIOError("slice expired")

    monkeypatch.setattr(discovery, "check_io_deadline", check_deadline)
    observed = []

    def slow_record(path):
        observed.append(path)
        clock[0] += discovery.STORAGE_LANE_SLICE_MS / 1000 * 0.75
        return False

    for _ in range(len(names) + 1):
        matched, complete = discovery._recovery_source_page(tmp_path, directory, [], matches=slow_record, store_root=store)
        assert not matched
        if complete:
            break
    assert complete
    assert len(observed) == len(names) and set(observed) == names
