"""固定调度目标开工与结案的增量账本编码、增量到期计算与同代只读快照直装回归。"""
from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import time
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
from agent_py_agent.agent.scheduler.dispatch import _PhaseIndex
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
        orig_store_text = repository._store_text
        orig_full = repository._LedgerEncodingState.encode_full
        orig_compact_json = repository._compact_json
        orig_read_bytes = repository.read_atomic_store_bytes
        orig_job_due_times = due_index._job_due_times
        orig_validated_runs = due_index._validated_active_runs
        orig_check_at = watchdog.check_at

        @wraps(orig_store_text)
        def counted_store_text(store):
            metrics["full_store_encodes"] += 1
            return orig_store_text(store)

        @wraps(orig_full)
        def counted_full(store):
            metrics["full_store_encodes"] += 1
            return orig_full(store)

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

        # owner 唤醒发现也调用此函数，但只取计划时间；只统计到期索引的实际计算。
        @wraps(orig_job_due_times)
        def counted_job_due_times(*args, **kwargs):
            if not kwargs.get("scheduled_only"):
                metrics["due_jobs_traversed"] += 1
            return orig_job_due_times(*args, **kwargs)

        @wraps(orig_validated_runs)
        def counted_validated_runs(store, runs):
            metrics["due_runs_traversed"] += len(runs)
            return orig_validated_runs(store, runs)

        @wraps(orig_check_at)
        def counted_check_at(*args, **kwargs):
            metrics["watchdog_runs_traversed"] += 1
            return orig_check_at(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(repository, "_store_text", counted_store_text)
            patch.setattr(repository._LedgerEncodingState, "encode_full", staticmethod(counted_full))
            patch.setattr(repository, "_compact_json", counted_compact_json)
            patch.setattr(repository, "read_atomic_store_bytes", counted_read_bytes)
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
    print(provider, small, large)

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


@pytest.fixture(scope="module", params=["local", "feishu"])
def ledger_template(request, tmp_path_factory):
    with _build_synthetic_owner(
        tmp_path_factory.mktemp(request.param), request.param, jobs_count=1000, runs_count=1000,
    ) as (agent, _, job, run):
        repo = agent.scheduler_repository
        return repo.owner, repo.store_path.read_bytes(), job["job_id"], run["run_id"]


@pytest.fixture
def ledger(tmp_path, ledger_template):
    owner, data, job_id, run_id = ledger_template
    repo = SchedulerRepository(
        tmp_path / "scheduler", owner_provider=owner["provider"],
        owner_kind=owner["kind"], owner_id=owner["id"],
    )
    store = repo._load_store_from_bytes_unlocked(data)
    assert len(data) < repository._STORE_PAYLOAD_CACHE_MAX_BYTES
    return repo, store, job_id, run_id


def _commit(repo, store):
    with repo._owned_store_write() as admission:
        repo._write_store_unlocked(store, admission)


def _coarse_ctime(monkeypatch, path, fraction):
    # 只固定目标文件的 ctime。原子替换、打开的描述符、文件正文和其它指纹均走真实路径。
    real_stat, real_fstat = os.stat, os.fstat
    coarse = int(time.time()) * 1_000_000_000 + fraction

    def fixed(st):
        return os.stat_result(st, {
            "st_atime_ns": st.st_atime_ns, "st_mtime_ns": st.st_mtime_ns, "st_ctime_ns": coarse,
        })

    def stat(name, *args, **kwargs):
        result = real_stat(name, *args, **kwargs)
        return fixed(result) if name == path or name == str(path) else result

    def fstat(fd):
        result = real_fstat(fd)
        if path.exists() and result.st_ino == real_stat(path).st_ino:
            return fixed(result)
        return result

    monkeypatch.setattr(os, "stat", stat)
    monkeypatch.setattr(os, "fstat", fstat)


def test_tick_dispatch_advances_clock_before_claim(ledger, monkeypatch):
    repo, store, _, run_id = ledger
    _commit(repo, store)
    clock = repo._claim_clock
    statements = []
    connect = clock.connect

    def traced_connection(**kwargs):
        db = connect(**kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(clock, "connect", traced_connection)
    with repository.scheduler_tick_deadline(time.monotonic() + 30):
        repo.attach_wake_signal(run_id, "wake_reassigned")
    generation = repo._claim_store_generation()
    with clock._connection() as db:
        dispatch_source = clock.current_source(db)
    hint = repo._round_check_hint
    repo._release_tick_store_source()
    claimed = repo.claim_run(run_id, now=1032, lease_seconds=600)
    assert claimed["status"] == "claimed"
    with clock._connection() as db:
        assert clock.current_source(db) == repository._CLAIM_CLOCK_PROJECTION_PREFIX + repo._claim_store_generation()
        assert db.execute("SELECT claim_id FROM claim_clock WHERE run_id=?", (run_id,)).fetchone()[0] == claimed["claim_id"]
    assert any("INSERT INTO claim_clock " in sql for sql in statements)
    assert [sql for sql in statements if sql.strip() in (
        "SELECT due_at,kind,item FROM round_checks", "SELECT run_id FROM claim_clock",
    )] == []
    assert dispatch_source == repository._CLAIM_CLOCK_PROJECTION_PREFIX + generation
    assert hint == (generation, watchdog.due_entries(store, repository.compute_next_run)[0][0])


def test_renewed_run_only_conflicts_with_its_own_reservation(ledger):
    repo, store, job_id, run_id = ledger
    _commit(repo, store)
    claim = repo.claim_run(run_id, now=1032, lease_seconds=30)
    source = repo._tick_store_source()
    peer_id = next(row["job_id"] for row in store["runs"].values() if row["job_id"] != job_id)
    draft = source.editable_rows()
    draft["jobs"][peer_id]["name"] = "另一任务的修改"
    peer_patch = source.patch(draft, {peer_id})
    draft["jobs"][job_id]["name"] = "过期草稿中的修改"
    own_patch = source.patch(draft, {job_id})

    other = SchedulerRepository(
        repo.root, owner_provider=repo.owner["provider"], owner_kind=repo.owner["kind"], owner_id=repo.owner["id"],
    )
    assert other.heartbeat_run(run_id, claim["claim_id"], now=1033, lease_seconds=90)
    assert repo.get_active_run(run_id)["claim_expires_at"] == 1123
    with repo._mutation_scope() as (updated, admission):
        prepared = repo._encode_store_write(updated)
        assert prepared.commit_bundle.changed_runs == {run_id}
        repo._write_store_unlocked(updated, admission, prepared=prepared)

    # 键仍相同，只有这一条运行的租期变了。独立读者从盘上确认续租确实写入。
    current = other._tick_store_source()
    assert source.store["runs"][run_id]["claim_expires_at"] == 1062
    assert current.store["runs"][run_id]["claim_expires_at"] == 1123
    assert source.store["jobs"][job_id] == current.store["jobs"][job_id]
    merged = peer_patch.rebase(source, current)
    assert merged["jobs"][peer_id]["name"] == "另一任务的修改"
    assert merged["runs"][run_id]["claim_expires_at"] == 1123
    with pytest.raises(repository.SchedulerStoreBusyError) as conflict:
        own_patch.rebase(source, current)
    assert conflict.value.error_code == "SCHEDULER_STORE_CHANGED"


def test_cross_tick_content_allows_phase_selection_and_write_on_coarse_clock(ledger, monkeypatch):
    repo, store, job_id, run_id = ledger
    # 正好一片，超过此数时 _PhaseIndex 按合同不参与判空。
    jobs = store["jobs"]
    store["jobs"] = {job_id: jobs.pop(job_id)}
    store["jobs"].update(list(jobs.items())[:repository.STORAGE_LANE_SLICE_ENTRIES - 2])
    store["runs"] = {run_id: store["runs"][run_id]}
    _coarse_ctime(monkeypatch, repo.store_path, 0)
    _commit(repo, store)
    repo._release_tick_store_source()
    with repository.scheduler_tick_deadline(time.monotonic() + 30):
        source = repo._tick_store_source()
        with repo._mutation_scope(source=source) as (draft, admission):
            assert source.content == repo.store_path.read_bytes()
            assert _PhaseIndex.select(source, 30, None) is not None
            draft["runs"][run_id]["wake_signal_id"] = "wake_next_tick"
            repo._write_store_unlocked(draft, admission, publish_due=False, refresh_clock=False)
    assert repo.get_active_run(run_id)["wake_signal_id"] == "wake_next_tick"


@pytest.mark.parametrize("fraction", [0, 123_000_000])
def test_recent_commit_detects_in_place_external_edit_with_identical_stat(ledger, monkeypatch, fraction):
    repo, store, job_id, _ = ledger
    _coarse_ctime(monkeypatch, repo.store_path, fraction)
    _commit(repo, store)
    assert repo._active_committed_generation() is not None
    before = repo._claim_store_generation()
    subprocess.run([
        sys.executable, "-I", "-c", """
import os, pathlib, sys
path = pathlib.Path(sys.argv[1])
st = path.stat()
raw = path.read_bytes()
edited = raw.replace('主固定巡检'.encode(), '新固定巡检'.encode(), 1)
assert len(edited) == len(raw) and edited != raw
pos = edited.rindex(b'"updated_at":') + len(b'"updated_at":')
digit = b'2' if edited[pos:pos + 1] == b'1' else b'1'
edited = edited[:pos] + digit + edited[pos + 1:]
path.write_bytes(edited)
os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
""", str(repo.store_path),
    ], check=True)
    assert before == repo._claim_store_generation()
    assert not repository.cache_entry_trustworthy(repo.store_path.stat().st_mtime_ns)
    assert repo.get_job(job_id)["name"] == "新固定巡检"
    with repository.scheduler_tick_deadline(time.monotonic() + 30):
        assert repo.get_job(job_id)["name"] == "新固定巡检"


def test_committed_snapshot_expires_at_recheck(ledger, monkeypatch):
    repo, store, job_id, _ = ledger
    _commit(repo, store)
    read_bytes = repository.read_atomic_store_bytes
    reads = []

    def counted(path):
        if path == repo.store_path:
            reads.append(path)
        return read_bytes(path)

    monkeypatch.setattr(repository, "read_atomic_store_bytes", counted)
    monotonic = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: monotonic() + repository._STORE_PAYLOAD_CACHE_RECHECK_SECONDS)
    assert repo.get_job(job_id)["name"] == "主固定巡检"
    assert reads == [repo.store_path]


def test_large_commit_is_not_retained_by_repository(ledger):
    repo, store, job_id, _ = ledger
    store["jobs"][job_id]["prompt"] = "测" * (repository._STORE_PAYLOAD_CACHE_MAX_BYTES // 3)
    _commit(repo, store)
    assert repo.store_path.stat().st_size > repository._STORE_PAYLOAD_CACHE_MAX_BYTES
    assert repo._cached_store_entry is None
    assert repo._active_committed_generation() is None
    assert repo._bounded_store_source is None
    with repo.store_consumer_scope():
        with repo.store_consumer_scope():
            _commit(repo, store)
        assert repo._active_committed_generation() is not None
    assert repo._active_committed_generation() is None


def test_a_commit_that_replaces_the_ledger_while_it_is_checked_is_no_error(ledger, monkeypatch):
    """核对刚提交的快照时，另一个线程正好换上新账本：旧快照作废、读新账本，不能让这一轮监控报错晚跑。"""
    repo, store, _, run_id = ledger
    _coarse_ctime(monkeypatch, repo.store_path, 0)
    _commit(repo, store)
    stamp, real_open, check, replaced = repo.store_path.stat(), os.open, repository.open_readonly_file_beneath, []
    changed_at = max(stamp.st_mtime_ns, stamp.st_ctime_ns) / 1_000_000_000

    def replace_then_open(path, flags, *args, **kwargs):
        if path == repo.store_path.name and not replaced:
            replaced.append(path)
            newer = repo.store_path.with_name("newer")
            newer.write_bytes(repo.store_path.read_bytes())
            newer.replace(repo.store_path)
        return real_open(path, flags, *args, **kwargs)

    def check_during_a_commit(root, parts):
        with monkeypatch.context() as commit:
            commit.setattr(os, "open", replace_then_open)
            return check(root, parts)

    monkeypatch.setattr(time, "time", lambda: changed_at + 1)
    monkeypatch.setattr(repository, "open_readonly_file_beneath", check_during_a_commit)
    assert repo.get_active_run(run_id)["run_id"] == run_id
    assert replaced == [repo.store_path.name]


def test_commit_checks_tail_only_in_recent_window_and_rejects_new_inode(ledger, monkeypatch):
    repo, store, _, _ = ledger
    path = repo.store_path
    _coarse_ctime(monkeypatch, path, 0)
    _commit(repo, store)
    stamp = path.stat()
    changed_at = max(stamp.st_mtime_ns, stamp.st_ctime_ns) / 1_000_000_000
    reads = []
    read = os.read

    def tracked_read(fd, size):
        data = read(fd, size)
        reads.append((fd, data))
        return data

    with monkeypatch.context() as patch:
        patch.setattr(os, "read", tracked_read)
        patch.setattr(time, "time", lambda: changed_at + 1)
        committed = repo._active_committed_generation()
        assert committed is not None
        [(fd, tail)] = reads
        assert tail == b'"updated_at":' + json.dumps(store["updated_at"]).encode()
        with pytest.raises(OSError) as error:
            os.fstat(fd)
        assert error.value.errno == errno.EBADF
        patch.setattr(time, "time", lambda: changed_at + 2)
        assert repo._active_committed_generation() is committed
        assert len(reads) == 1

    # 保持内容、大小和时间戳相同，只换 inode 也必须撤销旧代。
    replacement = path.with_suffix(".new")
    replacement.write_bytes(path.read_bytes())
    os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    replacement.replace(path)
    assert path.stat().st_ino != stamp.st_ino
    assert repo._active_committed_generation() is None


def test_str_subclass_keys_survive_full_then_incremental_commit(ledger):
    class LedgerKey(str):
        pass

    repo, store, job_id, run_id = ledger
    for name in ("jobs", "runs"):
        store[name] = {LedgerKey(key): row for key, row in store[name].items()}
    _commit(repo, store)
    assert repo.store_path.read_bytes() == _canonical_reference_bytes(store)
    with repo._mutation_scope() as (draft, admission):
        draft["jobs"][job_id]["name"] = "新的巡检"
        draft["runs"][run_id]["wake_signal_id"] = "wake_changed"
        repo._write_store_unlocked(draft, admission)
        expected = _canonical_reference_bytes(deepcopy(draft))
    actual = repo.store_path.read_bytes()
    decoded = json.loads(actual)
    assert len(decoded["jobs"]) == len(decoded["runs"]) == 1000
    assert actual == expected


def test_top_level_json_keeps_numeric_types_and_signed_zero(ledger):
    _, store, _, _ = ledger
    store["schema_version"] = store["owner"] = 1
    _, state = repository._LedgerEncodingState.encode_full(store)
    for value in (1.0, True, 0.0, -0.0, False, {"count": 1}, {"count": True}):
        store["schema_version"] = store["owner"] = value
        text, state = state.encode_incremental(store, changed_jobs=set(), changed_runs=set())
        assert text == repository._store_text(store)


def test_tick_view_cannot_change_committed_rows(ledger):
    repo, store, job_id, run_id = ledger
    _commit(repo, store)
    with repository.scheduler_tick_deadline(time.monotonic() + 30):
        view = repo._tick_store_view()
        with pytest.raises(TypeError):
            view["jobs"][job_id]["schedule"]["kind"] = "invalid"
        with pytest.raises(TypeError):
            view["runs"][run_id]["owner"]["id"] = "invalid"
        with pytest.raises(TypeError):
            view["jobs"][job_id] = {}
        with pytest.raises(TypeError):
            view["runs"][run_id]["credential_targets"][0] = "invalid"


def test_transaction_views_cannot_change_committed_rows(ledger):
    repo, store, job_id, run_id = ledger
    _commit(repo, store)
    view = repo._store_snapshot(readonly=True, include_clock=False)
    with repo._mutation_scope() as (draft, _):
        for name, key in (("jobs", job_id), ("runs", run_id)):
            table = draft[name]
            for row in (next(iter(table.values())), next(iter(table.items()))[1], table.peek(key)):
                if isinstance(row, dict):
                    row["owner"]["id"] = "invalid"
                else:
                    with pytest.raises(TypeError):
                        row["owner"]["id"] = "invalid"
            table[key]["owner"]["id"] = "private"
            assert view[name][key]["owner"]["id"] == repo.owner["id"]
    with repo._mutation_scope() as (draft, _):
        assert draft["jobs"][job_id]["owner"] == draft["runs"][run_id]["owner"] == repo.owner
        for name in ("jobs", "runs"):
            assert next(iter(draft[name].values()))["owner"] == repo.owner
