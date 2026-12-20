"""固定调度目标开工与结案的增量账本编码、增量到期计算与同代只读快照直装回归。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from copy import deepcopy
from functools import wraps
from pathlib import Path

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.common.heartbeat import process_start_time
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler import due_index, repository, watchdog
from agent_py_agent.agent.scheduler.due_index import _earliest_due_at
from agent_py_agent.agent.scheduler.execution_policy import execution_definition_ref
from agent_py_agent.agent.scheduler.monitor_state import persisted_store
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    _reserved_run,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_scheduler_runtime import _Backend, _RetryDelivery

_PROBE_SCRIPT = 'print(\'{"version": "script-output.v1", "ok": true}\')\n'


def _canonical_reference_bytes(raw_store: dict) -> bytes:
    """修前 _store_text + _store_text_bytes 的规范逐字节定义。"""
    text = json.dumps(
        persisted_store(raw_store),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ) + "\n"
    return text.replace("\n", os.linesep).encode("utf-8")


@contextmanager
def _build_synthetic_owner(tmp_path: Path, provider: str, *, jobs_count: int, runs_count: int):
    who = "ou_sched_inc" if provider == "feishu" else "main"
    config = AgentConfig(
        model_backend="echo",
        enable_plugins=False,
        my_agent_home=str(tmp_path / "home"),
        my_agent_owner_provider=provider,
        my_agent_owner_kind="user" if provider == "feishu" else "main",
        my_agent_owner_id=who,
    )
    agent = SimpleAgent(config, tmp_path)
    try:
        agent.backend = _Backend()
        agent.delivery_service = _RetryDelivery()
        home = agent.home_paths.owner_home_dir
        thread = agent.conversation_store.threads.get_or_create({
            "channel": provider,
            "channel_conversation_id": "oc_sched_inc",
            "canonical_user_id": who,
            "channel_user_id": who,
            "owner_id": agent.home_paths.owner_id,
            "owner_home": str(home),
            "workspace_root": str(tmp_path),
            "now": 900,
        })
        definition = ScriptStore(home).save_script(
            AssetDescriptor(
                "cost",
                "script",
                "合成固定目标巡检",
                metadata={"effects": "read_only", "timeout_seconds": 60},
            ),
            _PROBE_SCRIPT,
        )
        target = {
            "kind": "script",
            "asset_id": "cost",
            "input_ref": {"inputs": {}},
            "execution_definition_ref": execution_definition_ref("script", "cost", definition),
        }
        repo = agent.scheduler_repository
        primary_job, _ = repo.create_job(SchedulerJobCreateRequest(
            name="主固定巡检",
            prompt="",
            thread_id=thread.thread_id,
            source_thread_id=thread.thread_id,
            now=900,
            schedule={"kind": "every", "every_seconds": 3600, "anchor_at": 1000, "timezone": "UTC"},
            delivery={"mode": "none"},
            execution_target=target,
        ))
        template_job, _ = repo.create_job(SchedulerJobCreateRequest(
            name="合成背景任务-1",
            prompt="合成背景巡检载荷",
            thread_id=thread.thread_id,
            source_thread_id=thread.thread_id,
            source_request_id="req_template_1",
            now=900,
            schedule={"kind": "every", "every_seconds": 3600, "anchor_at": 5000, "timezone": "UTC"},
            delivery={"mode": "none"},
        ))
        runtime = BackgroundMainAgentRuntime(
            agent=agent,
            store=agent.conversation_store,
            channels=agent.delivery_service,
        )
        scheduler = BackgroundMainAgentScheduler({
            "runtime": runtime,
            "store": runtime.store,
            "scheduler_service": agent.scheduler_service,
        })
        agent.scheduler_service.enqueue_ready_runs(now=1031)
        queued = repo.queued_runs(now=1031)
        assert len(queued) == 1 and queued[0]["job_id"] == primary_job["job_id"]
        target_run = queued[0]

        pid = os.getpid()
        runner_start = process_start_time(pid)
        base_run = _reserved_run(
            template_job,
            trigger="due",
            scheduled_for=6000.0,
            dispatch_after=6000.0,
            now=1000.0,
        )
        with repo._mutation_scope() as (store, admission):
            jobs = store["jobs"]
            runs = store["runs"]
            filler_job_ids = [template_job["job_id"]]
            for index in range(2, jobs_count):
                job_id = f"job_{index:032x}"
                filler_job_ids.append(job_id)
                status = "paused" if index % 10 == 0 else "active"
                jobs[job_id] = {
                    **template_job,
                    "job_id": job_id,
                    "alias": f"job{index + 1}",
                    "name": f"合成背景任务-{index}",
                    "source_request_id": f"req_{index}",
                    "status": status,
                    "paused_at": 910.0 if status == "paused" else 0.0,
                    "paused_reason": "manual_pause" if status == "paused" else "",
                    "next_run_at": 0.0 if status == "paused" else 5000.0 + index,
                }
            for index in range(1, runs_count):
                run_id = f"srun_{index:032x}"
                job_id = filler_job_ids[(index - 1) % len(filler_job_ids)]
                kind = index % 4
                if kind == 0:
                    runs[run_id] = {
                        **base_run,
                        "run_id": run_id,
                        "job_id": job_id,
                        "scheduled_for": 6000.0 + index,
                        "dispatch_after": 6000.0 + index,
                    }
                elif kind == 1:
                    runs[run_id] = {
                        **base_run,
                        "run_id": run_id,
                        "job_id": job_id,
                        "status": "claimed",
                        "claim_id": f"claim_1_{index:032x}",
                        "claim_epoch": 1,
                        "claimed_at": 1000.0,
                        "claim_expires_at": 7000.0 + index,
                        "runner_pid": pid,
                        "runner_start_time": runner_start,
                    }
                elif kind == 2:
                    runs[run_id] = {
                        **base_run,
                        "run_id": run_id,
                        "job_id": job_id,
                        "status": "running",
                        "claim_id": f"claim_1_{index:032x}",
                        "claim_epoch": 1,
                        "claimed_at": 1000.0,
                        "claim_expires_at": 7000.0 + index,
                        "started_at": 1001.0,
                        "runner_pid": pid,
                        "runner_start_time": runner_start,
                        "watchdog": {"budget_seconds": 3600, "check_at": 4601.0 + index},
                    }
                else:
                    runs[run_id] = {
                        **base_run,
                        "run_id": run_id,
                        "job_id": job_id,
                        "status": "waiting",
                        "started_at": 1001.0,
                        "waiting_since": 1002.0 + index,
                        "watchdog": {"budget_seconds": 3600, "check_at": 4602.0 + index},
                    }
            repo._write_store_unlocked(store, admission)

        snapshot = repo._store_snapshot(readonly=True, include_clock=False)
        assert len(snapshot["jobs"]) == jobs_count
        assert len(snapshot["runs"]) == runs_count
        yield agent, scheduler, primary_job, target_run
    finally:
        agent.scheduler_service.monitor_pool.shutdown()


def _measure_start_and_closeout(tmp_path: Path, monkeypatch, provider: str, *, jobs_count: int, runs_count: int) -> dict[str, int]:
    case_dir = tmp_path / f"{provider}_{jobs_count}_{runs_count}"
    with _build_synthetic_owner(case_dir, provider, jobs_count=jobs_count, runs_count=runs_count) as (
        agent,
        scheduler,
        primary_job,
        target_run,
    ):
        repo = agent.scheduler_repository
        metrics = {
            "full_store_encodes": 0,
            "encoded_bytes": 0,
            "due_jobs_traversed": 0,
            "due_runs_traversed": 0,
            "due_traversed": 0,
            "watchdog_runs_traversed": 0,
            "store_full_reads": 0,
        }
        in_due = 0

        orig_store_text = repository._store_text
        orig_compact_json = repository._compact_json
        orig_read_bytes = repository.read_atomic_store_bytes
        orig_due_components = due_index._due_components
        orig_job_due_times = due_index._job_due_times
        orig_validated_runs = due_index._validated_active_runs
        orig_check_at = watchdog.check_at

        @wraps(orig_store_text)
        def counted_store_text(store):
            metrics["full_store_encodes"] += 1
            return orig_store_text(store)

        @wraps(orig_compact_json)
        def counted_compact_json(value):
            encoded = orig_compact_json(value)
            metrics["encoded_bytes"] += len(encoded.encode("utf-8"))
            return encoded

        @wraps(orig_read_bytes)
        def counted_read_bytes(path):
            if path == repo.store_path:
                metrics["store_full_reads"] += 1
            return orig_read_bytes(path)

        @wraps(orig_due_components)
        def counted_due_components(*args, **kwargs):
            nonlocal in_due
            in_due += 1
            try:
                return orig_due_components(*args, **kwargs)
            finally:
                in_due -= 1

        @wraps(orig_job_due_times)
        def counted_job_due_times(*args, **kwargs):
            if in_due:
                metrics["due_jobs_traversed"] += 1
            return orig_job_due_times(*args, **kwargs)

        @wraps(orig_validated_runs)
        def counted_validated_runs(store, runs):
            if in_due:
                metrics["due_runs_traversed"] += len(runs)
            return orig_validated_runs(store, runs)

        @wraps(orig_check_at)
        def counted_check_at(*args, **kwargs):
            metrics["watchdog_runs_traversed"] += 1
            return orig_check_at(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(repository, "_store_text", counted_store_text)
            patch.setattr(repository, "_compact_json", counted_compact_json)
            patch.setattr(repository, "read_atomic_store_bytes", counted_read_bytes)
            patch.setattr(due_index, "_due_components", counted_due_components)
            patch.setattr(repository, "_due_components", counted_due_components)
            patch.setattr(due_index, "_job_due_times", counted_job_due_times)
            patch.setattr(due_index, "_validated_active_runs", counted_validated_runs)
            patch.setattr(watchdog, "check_at", counted_check_at)

            scheduler.tick_thread(target_run["thread_id"], now=1032)

        metrics["due_traversed"] = metrics["due_jobs_traversed"] + metrics["due_runs_traversed"]
        history, errors = repo.history(job_id=primary_job["job_id"])
        assert not errors and len(history) == 1
        assert history[0]["run_id"] == target_run["run_id"]
        assert history[0]["status"] == "done"
        assert history[0]["target_outcome"]["script"] == {"script_id": "cost", "script_effects": "read_only"}
        assert repo.get_active_run(target_run["run_id"]) is None
        return metrics


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_fixed_target_bytes_identical_and_cross_process_write_visible(tmp_path: Path, monkeypatch, provider: str):
    with _build_synthetic_owner(tmp_path / provider, provider, jobs_count=24, runs_count=48) as (
        agent,
        scheduler,
        primary_job,
        target_run,
    ):
        repo = agent.scheduler_repository
        # 加入带默认缺省字段的复合规则与待剪枝的已删除监控 health_due，覆盖 persisted_store 回滚映射。
        deleted_job, _ = repo.create_job(SchedulerJobCreateRequest(
            name="待删除监控",
            prompt="验证 health_due 剪枝一致性",
            thread_id=target_run["origin_thread_id"],
            source_thread_id=target_run["origin_thread_id"],
            source_request_id="req_deleted",
            now=905,
            schedule={"kind": "every", "every_seconds": 1800, "anchor_at": 2000, "timezone": "UTC"},
        ))
        deleted = repo.delete_job(deleted_job["job_id"], expected_version=deleted_job["version"], now=906)
        composite_job, _ = repo.create_job(SchedulerJobCreateRequest(
            name="复合规则监控",
            prompt="",
            thread_id=target_run["origin_thread_id"],
            source_thread_id=target_run["origin_thread_id"],
            source_request_id="req_composite",
            now=907,
            schedule={"kind": "every", "every_seconds": 1200, "anchor_at": 2400, "timezone": "UTC"},
            rules=[
                {
                    "id": "r1",
                    "name": "规则一",
                    "use_llm": True,
                    "prompt": "规则一检查",
                    "schedule": {"kind": "every", "every_seconds": 1200, "anchor_at": 2400, "timezone": "UTC"},
                },
                {
                    "id": "r2",
                    "name": "规则二",
                    "use_llm": True,
                    "prompt": "规则二检查",
                    "schedule": {"kind": "every", "every_seconds": 1800, "anchor_at": 3000, "timezone": "UTC"},
                },
            ],
        ))
        with repo._mutation_scope() as (store, admission):
            store["health_due"] = {deleted["job_id"]: 1200.0, composite_job["job_id"]: 2500.0}
            repo._write_store_unlocked(store, admission)
        assert not repo.corruption_report()["corrupt"]

        committed_snapshots: list[tuple[bytes, bytes, float]] = []
        orig_write_unlocked = repo._write_store_unlocked

        def verify_each_commit(store, admission, **kwargs):
            rows = orig_write_unlocked(store, admission, **kwargs)
            disk_bytes = repo.store_path.read_bytes()
            expected_bytes = _canonical_reference_bytes(deepcopy(store))
            committed_snapshots.append((disk_bytes, expected_bytes, float(store["updated_at"])))
            return rows

        with monkeypatch.context() as patch:
            patch.setattr(repo, "_write_store_unlocked", verify_each_commit)
            scheduler.tick_thread(target_run["thread_id"], now=1032)

        assert len(committed_snapshots) >= 4
        for disk_bytes, expected_bytes, _updated_at in committed_snapshots:
            assert disk_bytes == expected_bytes

        # 独立冷实例可原样解析落盘字节，且全局到期索引与全量重算完全一致。
        cold = SchedulerRepository(
            repo.root,
            owner_provider=repo.owner["provider"],
            owner_kind=repo.owner["kind"],
            owner_id=repo.owner["id"],
        )
        cold_store = cold._load_store_unlocked(include_clock=False)
        assert _canonical_reference_bytes(cold_store) == repo.store_path.read_bytes()
        expected_due = _earliest_due_at(cold_store, now=float(cold_store["updated_at"]))
        assert repo.due_index.next_due_at(repo.due_owner) == expected_due

        # 另一个进程改写 store.json（含正常仓库原子提交与同尺寸原地改写）后，下一次读取必须立刻看到新内容。
        subprocess.run(
            [
                sys.executable,
                "-X",
                "gil=0",
                "-c",
                (
                    "import sys\n"
                    "from agent_py_agent.agent.scheduler.repository import ("
                    "SchedulerJobCreateRequest, SchedulerRepository)\n"
                    "root, provider, kind, owner, thread_id = sys.argv[1:]\n"
                    "other = SchedulerRepository(root, owner_provider=provider, owner_kind=kind, owner_id=owner)\n"
                    "other.create_job(SchedulerJobCreateRequest(\n"
                    "    name='跨进程新增监控', prompt='跨进程写入可见性', thread_id=thread_id,\n"
                    "    source_request_id='req_cross_proc', now=1040,\n"
                    "    schedule={'kind': 'every', 'every_seconds': 900, 'anchor_at': 1900, 'timezone': 'UTC'},\n"
                    "))\n"
                ),
                str(repo.root),
                repo.owner["provider"],
                repo.owner["kind"],
                repo.owner["id"],
                target_run["origin_thread_id"],
            ],
            check=True,
        )
        jobs_after_ext, errors = repo.list_jobs()
        assert not errors
        ext_job = next((item for item in jobs_after_ext if item["name"] == "跨进程新增监控"), None)
        assert ext_job is not None

        # 再验证跨进程同尺寸 + 恢复 mtime 的改写同样立即可见，不被进程内已装快照掩盖。
        subprocess.run(
            [
                sys.executable,
                "-X",
                "gil=0",
                "-c",
                (
                    "import os, pathlib, sys\n"
                    "path = pathlib.Path(sys.argv[1])\n"
                    "st = path.stat()\n"
                    "raw = path.read_bytes()\n"
                    "updated = raw.replace('跨进程新增监控'.encode('utf-8'), '跨进程已改监控'.encode('utf-8'), 1)\n"
                    "assert len(updated) == len(raw) and updated != raw\n"
                    "path.write_bytes(updated)\n"
                    "os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))\n"
                ),
                str(repo.store_path),
            ],
            check=True,
        )
        assert repo.get_job(ext_job["job_id"])["name"] == "跨进程已改监控"


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_fixed_target_start_and_closeout_counts_independent_of_ledger_size(
    tmp_path: Path, monkeypatch, provider: str
):
    small = _measure_start_and_closeout(tmp_path, monkeypatch, provider, jobs_count=2000, runs_count=5000)
    large = _measure_start_and_closeout(tmp_path, monkeypatch, provider, jobs_count=4000, runs_count=10000)

    assert (small["store_full_reads"], large["store_full_reads"]) == (0, 0), (small, large)
    assert (small["full_store_encodes"], large["full_store_encodes"]) == (0, 0), (small, large)
    assert small["encoded_bytes"] <= 65_536 and abs(large["encoded_bytes"] - small["encoded_bytes"]) <= 1024, (
        small,
        large,
    )
    assert 0 < small["due_traversed"] <= 32 and abs(large["due_traversed"] - small["due_traversed"]) <= 2, (
        small,
        large,
    )
    assert (
        0 < small["watchdog_runs_traversed"] <= 32
        and abs(large["watchdog_runs_traversed"] - small["watchdog_runs_traversed"]) <= 2
    ), (small, large)
