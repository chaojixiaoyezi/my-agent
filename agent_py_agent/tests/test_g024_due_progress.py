"""黑盒回归测试：大账本（~470 jobs）在多拍调度切片内应能准备并派发到期运行。"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.scheduler import repository as scheduler_repository
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
)
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_MS

# 单次全量读/写 store.json 的确定性伪时钟增量：按字节数线性计费（ms / KiB）。
# 10 个任务时 store.json 约 14 KiB，单次全量读/写仅约 2 ms，远小于 75 ms 切片预算；
# 470 个任务时 store.json 约 560 KiB，单次全量读/写约 78 ms，使单次全量读盘即超过 75 ms 切片预算，
# 与真实大账本（~470 jobs）在单拍切片内因全量读写触发 SCHEDULER_TICK_BUDGET_EXHAUSTED 的行为一致。
READ_MS_PER_KIB = 0.14
WRITE_MS_PER_KIB = 0.14

# 允许调度器推进的最大切片拍数。
# 单条到期运行在正常情况下只需经过 due 预留 -> dispatch 准入 -> prepare -> attach wake 几个阶段，
# 小账本对照在 1 拍内即可完成；放宽到 12 拍既为合理的分片续传修复留出充足余量，又能在永久卡死时快速失败。
MAX_TICKS = 12
SLICE_BUDGET_SECONDS = STORAGE_LANE_SLICE_MS / 1000.0
TICK_WAKE_LIMIT = 16

LARGE_DELETED_COUNT = 368
LARGE_PAUSED_COUNT = 92
LARGE_ACTIVE_COUNT = 10
SMALL_ACTIVE_COUNT = 10


def _build_owner_env(tmp_path: Path, *, identity: str) -> tuple[ConversationStore, str, Path, dict[str, object]]:
    due_index = SchedulerDueIndex(tmp_path / "global_index" / "scheduler_due.sqlite3")
    if identity == "local/main":
        owner_home = tmp_path / "home"
        store = ConversationStore(owner_home / "data" / "conversations")
        thread = store.threads.get_or_create(
            {
                "canonical_user_id": "local/main",
                "channel": "tui",
                "channel_conversation_id": "local-main",
                "channel_user_id": "local-main",
                "now": 900.0,
            }
        )
        repo_root = owner_home / "data" / "scheduler"
        repo_kwargs: dict[str, object] = {
            "owner_provider": "local",
            "owner_kind": "main",
            "owner_id": "local/main",
            "due_owner_id": "main",
            "due_index": due_index,
        }
    elif identity == "feishu":
        user_id = "ou_g024_synthetic"
        owner_home = tmp_path / "owners" / "providers" / "feishu" / "users" / user_id
        store = ConversationStore(owner_home / "data" / "conversations")
        thread = store.threads.get_or_create(
            {
                "canonical_user_id": user_id,
                "channel": "feishu",
                "channel_conversation_id": "oc_g024_chat",
                "channel_user_id": user_id,
                "now": 900.0,
            }
        )
        repo_root = owner_home / "data" / "scheduler"
        repo_kwargs = {
            "owner_provider": "feishu",
            "owner_kind": "user",
            "owner_id": user_id,
            "due_index": due_index,
        }
    else:
        raise ValueError(f"unsupported identity: {identity}")
    return store, thread.thread_id, repo_root, repo_kwargs


def _create_seed_job(
    repo: SchedulerRepository,
    thread_id: str,
    *,
    name: str,
    anchor_at: int,
) -> dict[str, object]:
    return repo.create_job(
        SchedulerJobCreateRequest(
            name=name,
            prompt=f"synthetic task {name}",
            thread_id=thread_id,
            source_task_id="",
            schedule={
                "kind": "every",
                "every_seconds": 3600,
                "anchor_at": anchor_at,
                "timezone": "UTC",
            },
            misfire_grace_seconds=300,
            skill_refs=[],
            source_request_id=f"req-{name}",
            now=900,
        )
    )[0]


def _seed_store(
    tmp_path: Path,
    *,
    identity: str,
    deleted_count: int,
    paused_count: int,
    active_count: int,
) -> tuple[ConversationStore, SchedulerRepository, str]:
    assert active_count >= 1
    store, thread_id, repo_root, repo_kwargs = _build_owner_env(tmp_path, identity=identity)
    seed_repo = SchedulerRepository(repo_root, **repo_kwargs)

    # 先通过真实公开接口生成 due active / future active / paused / deleted 样板，保证字段与真实账本完全一致。
    due_job = _create_seed_job(seed_repo, thread_id, name="due-target", anchor_at=1_000)
    due_job_id = str(due_job["job_id"])

    future_template = None
    if active_count > 1:
        future_template = _create_seed_job(seed_repo, thread_id, name="active-001", anchor_at=50_000)

    paused_template = None
    if paused_count > 0:
        raw_paused = _create_seed_job(seed_repo, thread_id, name="paused-001", anchor_at=50_000)
        paused_template = seed_repo.pause_job(
            str(raw_paused["job_id"]),
            expected_version=int(raw_paused["version"]),
            reason="synthetic_paused",
            now=905,
        )

    deleted_template = None
    if deleted_count > 0:
        raw_deleted = _create_seed_job(seed_repo, thread_id, name="deleted-001", anchor_at=50_000)
        deleted_template = seed_repo.delete_job(
            str(raw_deleted["job_id"]),
            expected_version=int(raw_deleted["version"]),
            now=906,
        )

    payload = json.loads(seed_repo.store_path.read_text(encoding="utf-8"))
    jobs: dict[str, dict[str, object]] = dict(payload["jobs"])

    if future_template is not None:
        base = dict(jobs[str(future_template["job_id"])])
        for idx in range(2, active_count):
            jid = f"sjob_active_{idx:04d}"
            item = json.loads(json.dumps(base))
            item["job_id"] = jid
            item["name"] = f"active-{idx:03d}"
            item["prompt"] = f"synthetic task active-{idx:03d}"
            item["source_request_id"] = f"req-active-{idx:03d}"
            jobs[jid] = item

    if paused_template is not None:
        base = dict(jobs[str(paused_template["job_id"])])
        for idx in range(2, paused_count + 1):
            jid = f"sjob_paused_{idx:04d}"
            item = json.loads(json.dumps(base))
            item["job_id"] = jid
            item["name"] = f"paused-{idx:03d}"
            item["prompt"] = f"synthetic task paused-{idx:03d}"
            item["source_request_id"] = f"req-paused-{idx:03d}"
            jobs[jid] = item

    if deleted_template is not None:
        base = dict(jobs[str(deleted_template["job_id"])])
        for idx in range(2, deleted_count + 1):
            jid = f"sjob_deleted_{idx:04d}"
            item = json.loads(json.dumps(base))
            item["job_id"] = jid
            item["name"] = f"deleted-{idx:03d}"
            item["prompt"] = f"synthetic task deleted-{idx:03d}"
            item["source_request_id"] = f"req-deleted-{idx:03d}"
            jobs[jid] = item

    payload["jobs"] = jobs
    seed_repo.store_path.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )

    # 重新打开冷态仓库，模拟 Gateway 调度线程面对磁盘大账本的真实起步。
    fresh_repo = SchedulerRepository(repo_root, **repo_kwargs)
    return store, fresh_repo, due_job_id


def _install_fake_clock(monkeypatch, store_path: Path) -> tuple[list[float], dict[str, int]]:
    clock = [100.0]
    io_counts = {"reads": 0, "writes": 0, "read_bytes": 0, "write_bytes": 0}
    original_read = scheduler_repository._read_store_bytes
    original_write = scheduler_repository.write_text_file_atomic_unlocked

    def timed_read(path: Path) -> bytes:
        data = original_read(path)
        if Path(path) == store_path and data is not None:
            io_counts["reads"] += 1
            io_counts["read_bytes"] += len(data)
            clock[0] += (len(data) / 1024.0) * (READ_MS_PER_KIB / 1000.0)
        return data

    def timed_write(path: Path, text: str) -> None:
        original_write(path, text)
        if Path(path) == store_path:
            size = len(text.encode("utf-8"))
            io_counts["writes"] += 1
            io_counts["write_bytes"] += size
            clock[0] += (size / 1024.0) * (WRITE_MS_PER_KIB / 1000.0)

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(scheduler_repository, "_read_store_bytes", timed_read)
    monkeypatch.setattr(scheduler_repository, "write_text_file_atomic_unlocked", timed_write)
    return clock, io_counts


def _drive_ticks(
    service: SchedulerService,
    store: ConversationStore,
    due_job_id: str,
    clock: list[float],
    io_counts: dict[str, int],
    *,
    max_ticks: int = MAX_TICKS,
) -> tuple[list[str], list[dict[str, object]]]:
    # 刷新账本 mtime，避免进程首次冷导入耗时超过 2 秒新鲜窗口导致确定性抖动。
    os.utime(service.repository.store_path, None)
    all_wake_ids: list[str] = []
    trace: list[dict[str, object]] = []
    for tick in range(1, max_ticks + 1):
        start_clock = clock[0]
        reads_before = io_counts["reads"]
        writes_before = io_counts["writes"]
        deadline = start_clock + SLICE_BUDGET_SECONDS
        tick_error = None
        try:
            wake_ids = service.prepare_tick_slice(
                now=1_005 + tick,
                deadline=deadline,
                limit=TICK_WAKE_LIMIT,
                direct_history=True,
            )
        except Exception as exc:
            wake_ids = []
            tick_error = getattr(exc, "error_code", type(exc).__name__)
        all_wake_ids.extend(wake_ids)

        pending_wakes = list(store.wakes.pending())
        raw_store = json.loads(service.repository.store_path.read_text(encoding="utf-8"))
        due_runs = [
            (r.get("status"), bool(r.get("dispatch_reserved")), bool(r.get("execution_context")), bool(r.get("wake_signal_id")))
            for r in raw_store.get("runs", {}).values()
            if r.get("job_id") == due_job_id
        ]
        trace.append(
            {
                "tick": tick,
                "elapsed_ms": round((clock[0] - start_clock) * 1000.0, 2),
                "reads": io_counts["reads"] - reads_before,
                "writes": io_counts["writes"] - writes_before,
                "wake_ids": list(wake_ids),
                "pending_wakes": len(pending_wakes),
                "due_runs": due_runs,
                "error": tick_error,
            }
        )
        if all_wake_ids and pending_wakes and any(bound for _, _, _, bound in due_runs):
            break
        # 模拟下一拍重新开始（切片间自然推进，不触发任何真实 sleep）。
        clock[0] += 0.010
    return all_wake_ids, trace


def _assert_due_run_dispatched(
    service: SchedulerService,
    store: ConversationStore,
    due_job_id: str,
    wake_ids: list[str],
    trace: list[dict[str, object]],
) -> None:
    pending_wakes = list(store.wakes.pending())
    assert wake_ids and pending_wakes, (
        f"到期运行在 {MAX_TICKS} 拍内未完成准备并派发唤醒；"
        f"due_job_id={due_job_id}，各拍轨迹={trace}"
    )
    active_by_job, _ = service.repository.active_runs_by_job()
    due_run = active_by_job.get(due_job_id)
    assert due_run is not None, f"未在 active_runs 中找到到期任务 {due_job_id} 的运行记录；轨迹={trace}"
    assert due_run.get("wake_signal_id"), (
        f"到期运行未绑定 wake_signal_id；run={due_run}，轨迹={trace}"
    )


def test_large_store_local_main_due_run_dispatches_within_n_ticks(tmp_path, monkeypatch) -> None:
    store, repo, due_job_id = _seed_store(
        tmp_path,
        identity="local/main",
        deleted_count=LARGE_DELETED_COUNT,
        paused_count=LARGE_PAUSED_COUNT,
        active_count=LARGE_ACTIVE_COUNT,
    )
    clock, io_counts = _install_fake_clock(monkeypatch, repo.store_path)
    service = SchedulerService(repo, conversation_store=store)

    wake_ids, trace = _drive_ticks(service, store, due_job_id, clock, io_counts)
    _assert_due_run_dispatched(service, store, due_job_id, wake_ids, trace)


def test_large_store_feishu_user_due_run_dispatches_within_n_ticks(tmp_path, monkeypatch) -> None:
    store, repo, due_job_id = _seed_store(
        tmp_path,
        identity="feishu",
        deleted_count=LARGE_DELETED_COUNT,
        paused_count=LARGE_PAUSED_COUNT,
        active_count=LARGE_ACTIVE_COUNT,
    )
    clock, io_counts = _install_fake_clock(monkeypatch, repo.store_path)
    service = SchedulerService(repo, conversation_store=store)

    wake_ids, trace = _drive_ticks(service, store, due_job_id, clock, io_counts)
    _assert_due_run_dispatched(service, store, due_job_id, wake_ids, trace)


def test_small_store_control_dispatches_within_n_ticks(tmp_path, monkeypatch) -> None:
    store, repo, due_job_id = _seed_store(
        tmp_path,
        identity="local/main",
        deleted_count=0,
        paused_count=0,
        active_count=SMALL_ACTIVE_COUNT,
    )
    clock, io_counts = _install_fake_clock(monkeypatch, repo.store_path)
    service = SchedulerService(repo, conversation_store=store)

    wake_ids, trace = _drive_ticks(service, store, due_job_id, clock, io_counts)
    _assert_due_run_dispatched(service, store, due_job_id, wake_ids, trace)
