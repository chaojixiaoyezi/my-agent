"""唤醒责任定位库在 owner 车道内复用物理预算连接，保持每次登记与结案独立提交及隔离边界。"""
from __future__ import annotations

import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import (
    BackgroundMainAgentReport,
    BackgroundMainAgentScheduler,
    ConversationStore,
    FakeDeliveryService,
)
from agent_py_agent.agent.conversation.store_wake_publication import (
    _rebuild_task_index_locked,
    remove_task_locator,
    root_wake_pending,
    settled_monitor_roots_unreferenced,
)
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.sqlite_scope import sqlite_owner_lane
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
)
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.tests.support.sqlite_cache import (
    isolated_sqlite_cache as isolated_sqlite_cache,
)
from agent_py_agent.tests.support.sqlite_cache import (
    sqlite_cache_state,
)

pytestmark = pytest.mark.usefixtures("isolated_sqlite_cache")


def _owner_spec(owner_rel: str) -> tuple[str, str, str, str]:
    if owner_rel == "local/main":
        return "local", "main", "local/main", "local"
    return "feishu", "user", "ou_wake_locator", "feishu"


def _build_synthetic_owner(base: Path, owner_rel: str, job_count: int):
    provider, kind, owner_id, channel = _owner_spec(owner_rel)
    owner_home = base / owner_rel
    conv_root = owner_home / "workspace" / "runtime" / "workspaces" / "ws_locator" / "conversations"
    sched_root = owner_home / "data" / "scheduler"
    store = ConversationStore(conv_root)
    thread = store.threads.get_or_create(
        {
            "canonical_user_id": owner_id,
            "channel": channel,
            "channel_conversation_id": f"chat-{owner_id}",
            "channel_user_id": owner_id,
            "now": 900.0,
        }
    )
    repository = SchedulerRepository(
        sched_root,
        owner_provider=provider,
        owner_kind=kind,
        owner_id=owner_id,
    )
    for idx in range(job_count):
        repository.create_job(
            SchedulerJobCreateRequest(
                name=f"job-{idx:03d}",
                prompt=f"run synthetic job {idx}",
                thread_id=thread.thread_id,
                source_task_id="",
                schedule={
                    "kind": "every",
                    "every_seconds": 3600,
                    "anchor_at": 1_000,
                    "timezone": "UTC",
                },
                misfire_grace_seconds=120,
                skill_refs=[],
                source_request_id=f"req-{idx:03d}",
                now=900,
            )
        )
    service = SchedulerService(
        repository,
        conversation_store=store,
        monitor_jitter_window_seconds=0,
    )
    executed_tasks: list[str] = []

    class _SyntheticRuntime:
        def __init__(self) -> None:
            self.store = store
            self.channels = FakeDeliveryService()
            self.agent = SimpleNamespace(
                config=SimpleNamespace(
                    background_claim_ttl_seconds=60,
                    technical_cutoff_continuation_enabled=False,
                    orphan_supervision_interval_seconds=0,
                ),
                conversation_store=store,
                scheduler_repository=repository,
                scheduler_service=service,
                collaboration_store=None,
                subagents=None,
            )

        def run_once(self, kwargs: dict) -> BackgroundMainAgentReport:
            # 模型调用或脚本执行期间不得持有任何未结束的 SQLite 事务。
            assert not sqlite_pool.thread_holds_sqlite_transaction()
            task_id = str(kwargs["task_id"])
            now_ts = float(kwargs["now"])
            updated = store.tasks.update_status(
                {
                    "task_id": task_id,
                    "status": "completed",
                    "expected_status": "active",
                    "now": now_ts,
                }
            )
            assert updated is not None
            executed_tasks.append(task_id)
            return BackgroundMainAgentReport(
                thread_id=str(kwargs["thread_id"]),
                task_id=task_id,
                reason=str(kwargs["reason"]),
                response="ok",
                route_channel=str(kwargs["route_channel"]),
                route_target=str(kwargs["route_target"]),
                created_at=now_ts,
                delivery_status="sent",
                delivery_reason="delivered",
                task_status="completed",
                wake_handled=True,
            )

    runtime = _SyntheticRuntime()
    scheduler = BackgroundMainAgentScheduler(
        {
            "runtime": runtime,
            "store": store,
            "scheduler_service": service,
        }
    )
    return store, thread, repository, service, scheduler, executed_tasks


def _run_counted_lifecycle(base: Path, owner_rel: str, wake_count: int) -> dict[str, int]:
    with sqlite_cache_state():
        store, thread, repository, service, scheduler, executed_tasks = _build_synthetic_owner(
            base, owner_rel, wake_count
        )
        try:
            locator_resolved = store.storage.wake_task_index_path.resolve()
            budgeted_locator = 0
            connect_locator = 0
            reserve_locator = 0
            locator_connections: list[sqlite3.Connection] = []

            orig_open_budgeted = sqlite_pool.open_budgeted_sqlite
            orig_connect = sqlite3.connect
            orig_reserve = sqlite_pool._CAPACITY.reserve

            def counted_open_budgeted(path, *args, **kwargs):
                nonlocal budgeted_locator
                if Path(path).resolve() == locator_resolved:
                    budgeted_locator += 1
                return orig_open_budgeted(path, *args, **kwargs)

            def counted_connect(target, *args, **kwargs):
                nonlocal connect_locator
                conn = orig_connect(target, *args, **kwargs)
                if locator_resolved.name in str(target):
                    connect_locator += 1
                    locator_connections.append(conn)
                return conn

            def counted_reserve(ticket, *args, **kwargs):
                nonlocal reserve_locator
                if Path(str(ticket.database)).resolve() == locator_resolved:
                    reserve_locator += 1
                return orig_reserve(ticket, *args, **kwargs)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(sqlite_pool, "open_budgeted_sqlite", counted_open_budgeted)
                patch.setattr(sqlite3, "connect", counted_connect)
                patch.setattr(sqlite_pool._CAPACITY, "reserve", counted_reserve)

                wake_ids = service.enqueue_ready_runs(now=1_000.0, limit=wake_count)
                assert len(wake_ids) == wake_count
                pending_signals = store.wakes.pending(limit=0, thread_id=thread.thread_id)
                assert len(pending_signals) == wake_count

                reports = scheduler.tick_thread(thread.thread_id, now=1_001.0)
                assert len(reports) == wake_count
                assert len(executed_tasks) == wake_count
                assert store.wakes.pending(limit=0, thread_id=thread.thread_id) == []

            history, errors = repository.history(limit=wake_count)
            assert not errors and len(history) == wake_count
            assert all(row["status"] == "done" for row in history)

            # 定位库连接随 owner 车道结束立即物理关闭，不跨线程停放。
            assert all(
                sqlite_pool.physical_sqlite_close_confirmed(conn) for conn in locator_connections
            )
            counts = {
                "budgeted_locator": budgeted_locator,
                "connect_locator": connect_locator,
                "reserve_locator": reserve_locator,
            }
        finally:
            service.monitor_pool.shutdown()
    return counts


def test_wake_locator_lifecycle_connection_and_reservation_counts_are_constant(
    tmp_path: Path,
) -> None:
    counts_50 = _run_counted_lifecycle(
        tmp_path / "batch_50", "providers/feishu/users/ou_locator", 50
    )
    counts_100 = _run_counted_lifecycle(
        tmp_path / "batch_100", "providers/feishu/users/ou_locator", 100
    )

    assert counts_50 == counts_100
    assert counts_50["budgeted_locator"] <= 2
    assert counts_50["connect_locator"] <= 2
    assert counts_50["reserve_locator"] <= 2


@pytest.mark.parametrize("owner_rel", ("local/main", "providers/feishu/users/ou_locator"))
def test_wake_locator_content_and_cross_process_visibility(
    tmp_path: Path, owner_rel: str
) -> None:
    store, thread, repository, service, scheduler, _executed = _build_synthetic_owner(
        tmp_path, owner_rel, 3
    )
    try:
        wake_ids = service.enqueue_ready_runs(now=1_000.0, limit=3)
        assert len(wake_ids) == 3
        signals = store.wakes.pending(limit=0, thread_id=thread.thread_id)
        assert len(signals) == 3
        root_ids = [signal.root_task_id for signal in signals]
        assert all(root_ids)

        with sqlite_owner_lane(repository.root):
            # 登记后能按 root_task_id 查到。
            for signal in signals:
                assert root_wake_pending(store.storage, [signal.root_task_id], "", 16) is True
                assert (
                    settled_monitor_roots_unreferenced(
                        store.storage, signal, should_yield=lambda: False
                    )
                    is False
                )

            # 结案后对应 root_task_id 立即查不到。
            reports = scheduler.tick_thread(thread.thread_id, now=1_001.0)
            assert len(reports) == 3
            for signal in signals:
                assert root_wake_pending(store.storage, [signal.root_task_id], "", 16) is False
                assert (
                    settled_monitor_roots_unreferenced(
                        store.storage, signal, should_yield=lambda: False
                    )
                    is True
                )

            # 在同一未退出的 owner 车道内，由另一个进程写入新的定位记录并提交，下一次读取立即可见。
            external_root_id = "ext_run_cross_proc_01"
            external_task_id = "stask_cross_proc_01"
            assert root_wake_pending(store.storage, [external_root_id], "", 16) is False
            assert store.wakes.task_responsibility_report(thread.thread_id, external_task_id) == (
                [],
                None,
            )

            script = (
                "import sys\n"
                "from pathlib import Path\n"
                "from agent_py_agent.agent.conversation.store import ConversationStore\n"
                "conv_root, thread_id, root_id, task_id = sys.argv[1:]\n"
                "child_store = ConversationStore(Path(conv_root))\n"
                "sig = child_store.wakes.raise_signal({\n"
                "    'thread_id': thread_id,\n"
                "    'reason': 'session_task',\n"
                "    'root_task_id': root_id,\n"
                "    'dedupe_key': 'cross-proc-dedupe-1',\n"
                "    'metadata': {'session_task_id': task_id},\n"
                "    'now': 1005.0,\n"
                "})\n"
                "print(sig.wake_signal_id)\n"
            )
            completed = subprocess.run(
                [
                    sys.executable,
                    "-X",
                    "gil=0",
                    "-c",
                    script,
                    str(store.storage.root),
                    thread.thread_id,
                    external_root_id,
                    external_task_id,
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            external_wake_id = completed.stdout.strip()
            assert external_wake_id

            assert root_wake_pending(store.storage, [external_root_id], "", 16) is True
            rows, error = store.wakes.task_responsibility_report(
                thread.thread_id, external_task_id
            )
            assert error is None
            assert rows == [{"wake_signal_id": external_wake_id, "phase": "published"}]

            handled = store.wakes.mark_handled(external_wake_id, now=1_006.0)
            assert handled is not None
            assert root_wake_pending(store.storage, [external_root_id], "", 16) is False
            assert store.wakes.task_responsibility_report(thread.thread_id, external_task_id) == (
                [],
                None,
            )
    finally:
        service.monitor_pool.shutdown()


def test_wake_locator_respects_mode_nonblocking_and_generation_boundaries(tmp_path: Path) -> None:
    store, thread, repository, service, _scheduler, _executed = _build_synthetic_owner(
        tmp_path, "local/main", 0
    )
    try:
        with sqlite_owner_lane(repository.root):
            first = store.wakes.raise_signal(
                {
                    "thread_id": thread.thread_id,
                    "reason": "session_task",
                    "root_task_id": "root-bound-1",
                    "dedupe_key": "bound-key-1",
                    "metadata": {"session_task_id": "stask-bound-1"},
                    "now": 1_010.0,
                }
            )
            assert root_wake_pending(store.storage, ["root-bound-1"], "", 16) is True

            # 正规结案后原件已在 handled，外部连接持写锁时同一车道内的非阻塞删除必须立即报忙（busy_timeout=0）。
            handled_first = store.wakes.mark_handled(first.wake_signal_id, now=1_011.0)
            assert handled_first is not None
            with closing(sqlite3.connect(store.storage.wake_task_index_path, timeout=0)) as locker:
                locker.execute("BEGIN IMMEDIATE")
                started = time.monotonic()
                with pytest.raises(BlockingIOError):
                    remove_task_locator(store.storage, handled_first, blocking=False)
                assert time.monotonic() - started < 1.0

            # 锁释放后，同一车道内非阻塞删除成功，接着数据库重建换代（inode 替换）后读到新代次准确数据。
            assert remove_task_locator(store.storage, handled_first, blocking=False) is True
            assert root_wake_pending(store.storage, ["root-bound-1"], "", 16) is False

            third = store.wakes.raise_signal(
                {
                    "thread_id": thread.thread_id,
                    "reason": "session_task",
                    "root_task_id": "root-bound-3",
                    "dedupe_key": "bound-key-3",
                    "metadata": {"session_task_id": "stask-bound-3"},
                    "now": 1_013.0,
                }
            )
            old_inode = store.storage.wake_task_index_path.stat().st_ino
            _rebuild_task_index_locked(store.storage)
            new_inode = store.storage.wake_task_index_path.stat().st_ino
            assert new_inode != old_inode
            assert root_wake_pending(store.storage, [third.root_task_id], "", 16) is True
            rows, err = store.wakes.task_responsibility_report(thread.thread_id, "stask-bound-3")
            assert err is None and [r["wake_signal_id"] for r in rows] == [third.wake_signal_id]
    finally:
        service.monitor_pool.shutdown()
