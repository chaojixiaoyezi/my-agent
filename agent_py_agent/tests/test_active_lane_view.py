"""G：跨 owner 共享 processing 目录下的用户车道检查复杂度与跨进程可见性合同。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.run_claim import user_input_turn_on_lane
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.technical_continuation import (
    USER_INPUT_YIELD_WAKE_REASON,
)
from agent_py_agent.agent.gateway_parts import request_context
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

_REQUESTS_PER_OWNER = 50
_LANE_CHECKS = 20


class _CountingLock:
    def __init__(self, lock) -> None:
        self._lock = lock
        self.entries = 0

    def __enter__(self):
        self._lock.acquire()
        self.entries += 1
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._lock.release()
        return False

    def acquire(self, *args, **kwargs) -> bool:
        acquired = self._lock.acquire(*args, **kwargs)
        if acquired:
            self.entries += 1
        return acquired

    def release(self) -> None:
        self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()


class _CountedDirEntry:
    def __init__(self, entry: os.DirEntry, on_stat) -> None:
        self._entry = entry
        self._on_stat = on_stat

    @property
    def name(self) -> str:
        return self._entry.name

    @property
    def path(self) -> str:
        return self._entry.path

    def inode(self) -> int:
        return self._entry.inode()

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        return self._entry.is_dir(follow_symlinks=follow_symlinks)

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        return self._entry.is_file(follow_symlinks=follow_symlinks)

    def is_symlink(self) -> bool:
        return self._entry.is_symlink()

    def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        self._on_stat(self._entry.path, None)
        return self._entry.stat(follow_symlinks=follow_symlinks)

    def __fspath__(self) -> str:
        return os.fspath(self._entry)


class _CountedScandir:
    def __init__(self, iterator, on_stat) -> None:
        self._iterator = iterator
        self._on_stat = on_stat

    def __enter__(self):
        self._iterator.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._iterator.__exit__(exc_type, exc, tb)

    def __iter__(self):
        for entry in self._iterator:
            yield _CountedDirEntry(entry, self._on_stat)

    def close(self) -> None:
        self._iterator.close()


def _processing_payload(request_id: str, owner: OwnerIdentity, thread_id: str = "", **extra) -> dict:
    conversation = extra.pop("conversation", {"thread_id": thread_id})
    return {
        "id": request_id,
        "kind": "ask",
        "prompt": request_id,
        "status": "processing",
        "turn_phase": "open",
        REQUEST_OWNER_KEY: asdict(owner),
        "conversation": conversation,
        **extra,
    }


def _populate_owner_requests(paths, owner: OwnerIdentity, prefix: str, count: int = _REQUESTS_PER_OWNER) -> None:
    for idx in range(count):
        request_id = f"{prefix}-{idx:03d}"
        write_json_file_atomic(
            paths.processing / f"{request_id}.json",
            _processing_payload(request_id, owner, thread_id=f"{prefix}-busy-{idx:03d}"),
        )


def _build_world(root: Path, *, other_owner_count: int = 9):
    paths = gateway_paths_from_root(root / "gateway")
    ensure_gateway_folders(paths)
    owner_a = OwnerIdentity.provider_user("feishu", "owner-a")
    store_a = ConversationStore(root / "owners" / "owner-a" / "conversations")
    agent_a = SimpleNamespace(
        root=root,
        config=AgentConfig(
            gateway_workspace="gateway",
            technical_cutoff_continuation_enabled=True,
        ),
        home_paths=SimpleNamespace(
            root=root,
            owner_home_dir=root / "owners" / "owner-a",
            identity=owner_a,
            owner_id=owner_a.owner_id,
        ),
        conversation_store=store_a,
    )
    _populate_owner_requests(paths, owner_a, "owner-a")
    others = [
        OwnerIdentity.local_main() if idx == 0 else OwnerIdentity.provider_user("feishu", f"other-{idx:03d}")
        for idx in range(other_owner_count)
    ]
    for idx, other in enumerate(others):
        _populate_owner_requests(paths, other, f"other-{idx:03d}")
    return paths, owner_a, store_a, agent_a


@contextmanager
def _measure_calls(monkeypatch, processing_dir: Path):
    real_stat = os.stat
    real_lstat = os.lstat
    real_scandir = os.scandir
    processing_prefix = os.path.abspath(processing_dir) + os.sep
    processing_exact = os.path.abspath(processing_dir)
    counts = {"processing_stats": 0, "processing_dir_stats": 0, "all_stats": 0}

    def record(target, dir_fd) -> None:
        counts["all_stats"] += 1
        if dir_fd is None and not isinstance(target, int):
            raw = os.fsdecode(os.fspath(target))
            resolved = os.path.abspath(raw)
            if resolved == processing_exact:
                counts["processing_dir_stats"] += 1
            elif resolved.startswith(processing_prefix):
                counts["processing_stats"] += 1

    def counted_stat(path, *args, **kwargs):
        record(path, kwargs.get("dir_fd"))
        return real_stat(path, *args, **kwargs)

    def counted_lstat(path, *args, **kwargs):
        record(path, kwargs.get("dir_fd"))
        return real_lstat(path, *args, **kwargs)

    def counted_scandir(path="."):
        return _CountedScandir(real_scandir(path), record)

    counting_lock = _CountingLock(request_context._HISTORY_REPAIR_LOCK)
    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", counted_stat)
        patch.setattr(os, "lstat", counted_lstat)
        patch.setattr(os, "scandir", counted_scandir)
        patch.setattr(request_context, "_HISTORY_REPAIR_LOCK", counting_lock)
        yield counts, counting_lock


def test_direct_lane_checks_scale_with_owner_requests_not_other_owners(tmp_path, monkeypatch):
    monkeypatch.setattr(request_context, "_ADMITTED_LANES", OrderedDict())
    paths, _owner_a, store_a, agent_a = _build_world(tmp_path, other_owner_count=9)
    free_thread = store_a.threads.get_or_create({
        "canonical_user_id": "owner-a",
        "channel": "feishu",
        "channel_conversation_id": "free-conv",
        "channel_user_id": "owner-a",
    }).thread_id
    # 先热一次稳态缓存，随后对 owner A 自己的会话连续做 20 次车道检查。
    assert user_input_turn_on_lane(store_a, free_thread, agent=agent_a) is False

    with _measure_calls(monkeypatch, paths.processing) as (counts_10, lock_10):
        for _ in range(_LANE_CHECKS):
            assert user_input_turn_on_lane(store_a, free_thread, agent=agent_a) is False

    for idx in range(9, 30):
        other = OwnerIdentity.provider_user("feishu", f"other-{idx:03d}")
        _populate_owner_requests(paths, other, f"other-{idx:03d}")
    assert user_input_turn_on_lane(store_a, free_thread, agent=agent_a) is False

    with _measure_calls(monkeypatch, paths.processing) as (counts_30, lock_30):
        for _ in range(_LANE_CHECKS):
            assert user_input_turn_on_lane(store_a, free_thread, agent=agent_a) is False

    budget = _LANE_CHECKS * _REQUESTS_PER_OWNER
    dir_budget = 2 * _LANE_CHECKS
    summary = (counts_10, lock_10.entries, counts_30, lock_30.entries)
    assert counts_10["processing_stats"] <= budget, summary
    assert counts_10["processing_dir_stats"] <= dir_budget, summary
    assert lock_10.entries <= budget, summary
    assert counts_30["processing_stats"] <= budget, summary
    assert counts_30["processing_dir_stats"] <= dir_budget, summary
    assert lock_30.entries <= budget, summary
    assert abs(counts_30["processing_stats"] - counts_10["processing_stats"]) <= 5, summary
    assert abs(counts_30["processing_dir_stats"] - counts_10["processing_dir_stats"]) <= 2, summary
    assert abs(counts_30["all_stats"] - counts_10["all_stats"]) <= 10, summary
    assert abs(lock_30.entries - lock_10.entries) <= 2, summary


def test_scheduler_batch_twenty_lane_checks_stay_within_owner_budget(tmp_path, monkeypatch):
    paths, _owner_a, store_a, agent_a = _build_world(tmp_path, other_owner_count=9)
    for idx in range(_LANE_CHECKS):
        thread = store_a.threads.get_or_create({
            "canonical_user_id": "owner-a",
            "channel": "feishu",
            "channel_conversation_id": f"sched-conv-{idx:02d}",
            "channel_user_id": "owner-a",
        })
        task_id = f"srun_batch_{idx:02d}"
        store_a.tasks.bind({
            "thread_id": thread.thread_id,
            "task_id": task_id,
            "goal": f"monitor-{idx:02d}",
            "now": 900.0,
        })
        store_a.wakes.raise_signal({
            "thread_id": thread.thread_id,
            "root_task_id": task_id,
            "urgency": "normal",
            "reason": USER_INPUT_YIELD_WAKE_REASON,
            "dedupe_key": f"user-input-yield:{task_id}:w0",
            "metadata": {
                "scheduler_run_id": task_id,
                "scheduler_job_id": f"job-{idx:02d}",
                "yielded_wake_signal_id": "w0",
            },
        })
    runtime = BackgroundMainAgentRuntime(agent=agent_a, store=store_a, channels=None)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store_a})

    monkeypatch.setattr(request_context, "_ADMITTED_LANES", OrderedDict())
    with _measure_calls(monkeypatch, paths.processing) as (counts_10, lock_10):
        ready_10 = scheduler.ready_thread_ids(now=1_000.0)
    assert len(ready_10) == _LANE_CHECKS

    for idx in range(9, 30):
        other = OwnerIdentity.provider_user("feishu", f"other-{idx:03d}")
        _populate_owner_requests(paths, other, f"other-{idx:03d}")

    monkeypatch.setattr(request_context, "_ADMITTED_LANES", OrderedDict())
    with _measure_calls(monkeypatch, paths.processing) as (counts_30, lock_30):
        ready_30 = scheduler.ready_thread_ids(now=1_000.0)
    assert ready_30 == ready_10

    budget = _LANE_CHECKS * _REQUESTS_PER_OWNER
    summary = (counts_10, lock_10.entries, counts_30, lock_30.entries)
    assert counts_10["all_stats"] <= budget, summary
    assert lock_10.entries <= budget, summary
    assert counts_30["all_stats"] <= budget, summary
    assert lock_30.entries <= budget, summary
    assert abs(counts_30["processing_stats"] - counts_10["processing_stats"]) <= 5, summary
    assert counts_30["all_stats"] <= counts_10["all_stats"] + 10, summary
    assert abs(lock_30.entries - lock_10.entries) <= 2, summary


def test_lane_occupancy_semantics_preserve_claim_thread_and_channel_routing(tmp_path, monkeypatch):
    monkeypatch.setattr(request_context, "_ADMITTED_LANES", OrderedDict())
    paths, owner_a, store_a, agent_a = _build_world(tmp_path, other_owner_count=9)
    routed_thread = store_a.threads.get_or_create({
        "canonical_user_id": "owner-a",
        "channel": "feishu",
        "channel_conversation_id": "legacy-channel-chat",
        "channel_user_id": "owner-a",
    }).thread_id
    claimed_thread = store_a.threads.get_or_create({
        "canonical_user_id": "owner-a",
        "channel": "feishu",
        "channel_conversation_id": "claimed-chat",
        "channel_user_id": "owner-a",
    }).thread_id
    free_thread = store_a.threads.get_or_create({
        "canonical_user_id": "owner-a",
        "channel": "feishu",
        "channel_conversation_id": "free-chat",
        "channel_user_id": "owner-a",
    }).thread_id

    write_json_file_atomic(
        paths.processing / "owner-a-routed.json",
        _processing_payload(
            "owner-a-routed",
            owner_a,
            conversation={
                "channel": "feishu",
                "channel_conversation_id": "legacy-channel-chat",
                "channel_user_id": "owner-a",
            },
        ),
    )
    write_json_file_atomic(
        paths.processing / "owner-a-claimed.json",
        _processing_payload(
            "owner-a-claimed",
            owner_a,
            conversation={"thread_id": "stale-before-claim"},
            conversation_claim={
                "schema_version": "gateway_conversation_claim.v1",
                "request_id": "owner-a-claimed",
                "task_id": "gateway:owner-a-claimed",
                "thread_id": claimed_thread,
            },
        ),
    )
    write_json_file_atomic(
        paths.processing / "owner-a-cancelled.json",
        _processing_payload("owner-a-cancelled", owner_a, thread_id=free_thread, cancel_requested=True),
    )
    write_json_file_atomic(
        paths.processing / "owner-a-closing.json",
        _processing_payload("owner-a-closing", owner_a, thread_id=free_thread, turn_phase="closing"),
    )

    assert user_input_turn_on_lane(store_a, "owner-a-busy-000", agent=agent_a) is True
    assert user_input_turn_on_lane(store_a, routed_thread, agent=agent_a) is True
    assert user_input_turn_on_lane(store_a, claimed_thread, agent=agent_a) is True
    assert user_input_turn_on_lane(store_a, "stale-before-claim", agent=agent_a) is False
    assert user_input_turn_on_lane(store_a, free_thread, agent=agent_a) is False
    assert user_input_turn_on_lane(store_a, "other-000-busy-000", agent=agent_a) is False


def test_cross_process_write_and_delete_take_effect_on_next_check(tmp_path, monkeypatch):
    monkeypatch.setattr(request_context, "_ADMITTED_LANES", OrderedDict())
    paths, owner_a, store_a, agent_a = _build_world(tmp_path, other_owner_count=9)
    target_thread = store_a.threads.get_or_create({
        "canonical_user_id": "owner-a",
        "channel": "feishu",
        "channel_conversation_id": "cross-proc-chat",
        "channel_user_id": "owner-a",
    }).thread_id
    assert user_input_turn_on_lane(store_a, target_thread, agent=agent_a) is False

    repo_root = str(Path(__file__).resolve().parents[2])
    env = {**os.environ, "PYTHONPATH": repo_root}
    writer_code = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.user_space import kept_files

kept_files.declare_writable_process()
target = Path(sys.argv[1])
payload = json.loads(sys.argv[2])
write_json_file_atomic(target, payload)
"""
    cross_file = paths.processing / "cross-proc-turn.json"
    payload_json = json.dumps(_processing_payload("cross-proc-turn", owner_a, thread_id=target_thread))
    subprocess.run(
        [sys.executable, "-c", writer_code, str(cross_file), payload_json],
        check=True,
        env=env,
        timeout=30,
    )
    assert user_input_turn_on_lane(store_a, target_thread, agent=agent_a) is True

    deleter_code = """
import sys
from pathlib import Path
from agent_py_agent.agent.gateway_parts.request_active_index import forget_finished_active_request
from agent_py_agent.agent.user_space import kept_files

kept_files.declare_writable_process()
target = Path(sys.argv[1])
kept_files.remove(target)
forget_finished_active_request(target.parent.with_name("pending"), target.name)
"""
    subprocess.run(
        [sys.executable, "-c", deleter_code, str(cross_file)],
        check=True,
        env=env,
        timeout=30,
    )
    assert user_input_turn_on_lane(store_a, target_thread, agent=agent_a) is False

    # 即使外部进程刚删掉原件、尚未调 forget_finished_active_request，下一次检查也必须立即不算占用。
    cross_unlinked = paths.processing / "cross-proc-raw-unlink.json"
    raw_payload = json.dumps(_processing_payload("cross-proc-raw-unlink", owner_a, thread_id=target_thread))
    subprocess.run(
        [sys.executable, "-c", writer_code, str(cross_unlinked), raw_payload],
        check=True,
        env=env,
        timeout=30,
    )
    assert user_input_turn_on_lane(store_a, target_thread, agent=agent_a) is True
    raw_deleter_code = (
        "import sys; from pathlib import Path; "
        "from agent_py_agent.agent.user_space import kept_files; "
        "kept_files.declare_writable_process(); kept_files.remove(Path(sys.argv[1]))"
    )
    subprocess.run(
        [sys.executable, "-c", raw_deleter_code, str(cross_unlinked)],
        check=True,
        env=env,
        timeout=30,
    )
    assert user_input_turn_on_lane(store_a, target_thread, agent=agent_a) is False
