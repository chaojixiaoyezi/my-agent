from __future__ import annotations

import gc
import json
import os
import threading
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.common.global_write_commit import GlobalWriteCommitUnavailable
from agent_py_agent.agent.memory_store import candidates as memory_candidates
from agent_py_agent.agent.memory_store import retention_scan
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.tests.test_issues_w14_lane_wiring_e2e import _fd_count, _settled_fd_delta
from agent_py_agent.tests.test_r2_store_candidate_paging import _rows


def test_owner_maintenance_applies_once_per_configured_interval(tmp_path: Path) -> None:
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due

    home = ensure_my_agent_home(tmp_path)
    old_cache = home.owner_cache_dir / "old.tmp"
    old_cache.write_text("old", encoding="utf-8")
    os.utime(old_cache, (1, 1))
    policy = json.loads(home.owner_retention_json.read_text(encoding="utf-8"))
    policy.update({"cache_days": 1, "maintenance_interval_seconds": 100})
    home.owner_retention_json.write_text(json.dumps(policy), encoding="utf-8")

    first = run_owner_retention_if_due(home, now=200_000)
    # 同一日的有界通道与配额先续完，节流断言只针对已经完整结清的周期。
    for _ in range(128):
        marker = json.loads((home.owner_data_dir / "maintenance.json").read_text())
        if not marker.get("maintenance_partial"):
            break
        assert run_owner_retention_if_due(home, now=200_000).ran
    else:
        pytest.fail("maintenance continuation did not settle")
    throttled = run_owner_retention_if_due(home, now=200_050)
    next_run = run_owner_retention_if_due(home, now=200_101)

    assert first.ran is True
    assert first.status == "success"
    assert (first.apply_outcome, first.isolated_error_count) == ("applied", 0)
    assert not old_cache.exists()
    assert throttled.to_dict() == {"ran": False, "status": "not_due"}
    assert next_run.ran is True
    marker = json.loads((home.owner_data_dir / "maintenance.json").read_text(encoding="utf-8"))
    assert marker["last_attempt_at"] == 200_101
    assert marker["status"] == "success"
    assert (marker["apply_outcome"], marker["isolated_error_count"], marker["last_applied_at"]) == ("applied", 0, 200_101)


def test_owner_maintenance_can_be_disabled_by_structured_policy(tmp_path: Path) -> None:
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_maintenance import (
        owner_maintenance_due,
        run_owner_retention_if_due,
    )

    home = ensure_my_agent_home(tmp_path)
    policy = json.loads(home.owner_retention_json.read_text(encoding="utf-8"))
    policy["maintenance_enabled"] = False
    home.owner_retention_json.write_text(json.dumps(policy), encoding="utf-8")

    assert owner_maintenance_due(home.owner_home_dir, now=200_000) is False
    assert run_owner_retention_if_due(home, now=200_000).status == "not_due"
    assert not (home.owner_data_dir / "maintenance.json").exists()


def test_owner_maintenance_records_fail_closed_policy_error(tmp_path: Path) -> None:
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due

    home = ensure_my_agent_home(tmp_path)
    home.owner_retention_json.write_text("{broken", encoding="utf-8")

    result = run_owner_retention_if_due(home, now=200_000)

    assert result.ran is True
    assert result.status == "policy_unavailable"
    assert result.to_dict()["apply_outcome"] == "refused"
    marker = json.loads((home.owner_data_dir / "maintenance.json").read_text(encoding="utf-8"))
    assert marker["load_errors"]
    assert marker["last_success_at"] == 0.0
    assert (marker["apply_outcome"], marker["isolated_error_count"], marker["last_applied_at"]) == ("refused", 0, 0.0)
    event = _retention_events(home)[-1]
    assert (event["applied"], event["isolated_error_count"], event["isolated_error_codes"]) == (False, 0, {})


def _retention_events(home) -> list[dict]:
    lines = Path(home.owner_audit_log_jsonl).read_text(encoding="utf-8").splitlines()
    return [row for row in map(json.loads, lines) if row.get("event_type") == "owner_retention_applied"]


def _home_with_old_cache(tmp_path: Path):
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path)
    old_cache = home.owner_cache_dir / "old.tmp"
    old_cache.write_text("old", encoding="utf-8")
    os.utime(old_cache, (1, 1))
    policy = json.loads(home.owner_retention_json.read_text(encoding="utf-8"))
    policy.update({"cache_days": 1, "maintenance_interval_seconds": 100})
    home.owner_retention_json.write_text(json.dumps(policy), encoding="utf-8")
    return home, old_cache


def _break_task_state(home) -> None:
    work = Path(home.owner_tasks_dir) / "2026-01-01" / "broken-task" / "work"
    work.mkdir(parents=True)
    (work / "state.json").write_text("{broken", encoding="utf-8")


# LLM: 保留既有隔离错误的精确种类与计数；基线的坏state同时触发两条任务错误及一条pin来源错误。
# 函数用途: 验证局部错误仍完整可见，且不会掩盖其余保留动作确实已执行。
def test_applied_run_with_isolated_errors_is_not_masked(tmp_path: Path) -> None:
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due

    home, old_cache = _home_with_old_cache(tmp_path)
    _break_task_state(home)

    result = run_owner_retention_if_due(home, now=200_000)

    # 旧口径不变：有路径级错误就还是 policy_unavailable，last_success_at 不前进。
    assert result.status == "policy_unavailable"
    # 新字段说清执行事实：执行了、有被隔离的错误，其余动作照常执行。计数是错误条数、不是子树数：
    #   解析不了的坏 state.json 会被 completed_task 与 tool_output 两个扫描器各报一次（既有行为），所以是 2；
    #   同一个坏state还使已有pin来源不可读，额外隔离一条PIN_SOURCE_UNREADABLE；不能把这条真实错误隐藏掉。
    assert (result.apply_outcome, result.isolated_error_count, result.failed_action_count) == ("applied", 3, 0)
    assert result.to_dict()["failed_action_count"] == 0
    assert not old_cache.exists()
    marker = json.loads((home.owner_data_dir / "maintenance.json").read_text(encoding="utf-8"))
    assert (marker["status"], marker["last_success_at"]) == ("policy_unavailable", 0.0)
    assert (marker["apply_outcome"], marker["isolated_error_count"], marker["last_applied_at"]) == ("applied", 3, 200_000)
    expected_codes = ["MEMORY_RETENTION_TASK_STATE_INVALID"] * 2 + ["MEMORY_RETENTION_PIN_SOURCE_UNREADABLE"]
    assert [error["error_code"] for error in marker["load_errors"]] == expected_codes
    assert [error["error_code"] for error in result.retention.to_dict()["isolated_errors"]] == expected_codes
    event = _retention_events(home)[-1]
    assert (event["applied"], event["ok"], event["errors"]) == (True, True, [])
    assert (event["isolated_error_count"], event["isolated_error_codes"]) == (
        3, {"MEMORY_RETENTION_TASK_STATE_INVALID": 2, "MEMORY_RETENTION_PIN_SOURCE_UNREADABLE": 1})


def test_last_applied_at_survives_a_refused_run(tmp_path: Path) -> None:
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due

    home, _old_cache = _home_with_old_cache(tmp_path)
    assert run_owner_retention_if_due(home, now=200_000).apply_outcome == "applied"
    home.owner_retention_json.write_text("{broken", encoding="utf-8")

    # 策略读不了时到期判断按默认 86400 秒。
    result = run_owner_retention_if_due(home, now=200_000 + 86_400)

    assert (result.status, result.apply_outcome) == ("policy_unavailable", "refused")
    marker = json.loads((home.owner_data_dir / "maintenance.json").read_text(encoding="utf-8"))
    assert (marker["last_attempt_at"], marker["apply_outcome"], marker["last_applied_at"]) == (286_400, "refused", 200_000)
    assert marker["isolated_error_count"] == 0


def test_legal_hold_outcome_is_explicit(tmp_path: Path) -> None:
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due

    home, old_cache = _home_with_old_cache(tmp_path)
    policy = json.loads(home.owner_retention_json.read_text(encoding="utf-8"))
    policy["legal_hold"] = True
    home.owner_retention_json.write_text(json.dumps(policy), encoding="utf-8")

    result = run_owner_retention_if_due(home, now=200_000)

    assert (result.status, result.apply_outcome, result.isolated_error_count) == ("legal_hold", "legal_hold", 0)
    assert old_cache.exists()
    marker = json.loads((home.owner_data_dir / "maintenance.json").read_text(encoding="utf-8"))
    assert (marker["apply_outcome"], marker["last_applied_at"]) == ("legal_hold", 0.0)


def test_perf_e_owner_sidecar_cleanup_preserves_logical_and_live_locks(tmp_path):
    from agent_py_agent.agent.gateway_parts.io import locked_file_transition
    from agent_py_agent.agent.user_space import owner_maintenance as module
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path)
    reclaim = getattr(module, "reclaim_owner_orphan_lock_files", None)
    assert callable(reclaim), "missing owner sidecar maintenance"
    orphan = home.owner_memory_dir / "gone.jsonl.lock"
    present = home.owner_memory_dir / "present.json.lock"
    logical = home.owner_memory_dir / ".owner-quota.lock"
    active = home.owner_memory_dir / "active.json"
    fresh = home.owner_memory_dir / "fresh.json.lock"
    excluded = home.root / "local_users" / "operations" / "op.lock"
    excluded.parent.mkdir(parents=True, exist_ok=True)
    for path in (orphan, present, logical, excluded):
        path.write_text("")
        os.utime(path, (1, 1))
    present.with_suffix("").write_text("{}")
    fresh.write_text("")
    with locked_file_transition(active):
        active_lock = active.with_suffix(".json.lock")
        os.utime(active_lock, (1, 1))
        assert reclaim(home) == 1
        assert active_lock.exists()
    assert not orphan.exists()
    assert all(path.exists() for path in (logical, present, fresh, excluded))


def test_perf_e_owner_retention_reclaims_sidecars_after_apply(tmp_path):
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due

    home, _cache = _home_with_old_cache(tmp_path)
    orphan = home.owner_memory_dir / "retired.json.lock"
    orphan.write_text("")
    os.utime(orphan, (1, 1))
    assert run_owner_retention_if_due(home, now=200_000).ran
    assert not orphan.exists()


def test_perf_e_sidecar_registry_is_exact_and_never_creates_paths(tmp_path):
    from agent_py_agent.agent.user_space import owner_maintenance as module
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path)
    registry = getattr(module, "owner_lock_sidecar_dirs", None)
    assert callable(registry), "missing registered sidecar directories"
    expected = (home.owner_memory_dir, home.owner_memory_daily_dir, home.owner_memory_curator_runs_dir,
        home.owner_compact_dir, home.owner_cache_dir, home.owner_tmp_dir, home.owner_scheduler_dir,
        *(home.owner_data_dir / name for name in ("decision", "context", "skill_learning", "skill_proposals")),
        home.owner_compact_dir / "conversations")
    assert registry(home) == expected
    before = {path for path in expected if path.exists()}
    module.reclaim_owner_orphan_lock_files(home)
    assert {path for path in expected if path.exists()} == before


def test_perf_e_cli_maintenance_runs_once_and_skips_subagent(tmp_path):
    from types import SimpleNamespace

    from agent_py_agent.agent.runtime_context import (
        restore_current_subagent_context,
        set_current_subagent_context,
    )
    from agent_py_agent.agent.user_space import owner_maintenance as module

    home, cache = _home_with_old_cache(tmp_path)
    wrapper = getattr(module, "maybe_run_cli_owner_maintenance", None)
    assert callable(wrapper), "missing safe CLI maintenance wrapper"
    agent = SimpleNamespace(home_paths=home)
    previous = set_current_subagent_context(agent, run_id="child")
    try:
        assert wrapper(agent, now=200_000) is None and cache.exists()
    finally:
        restore_current_subagent_context(agent, previous)
    result = wrapper(agent, now=200_000)
    assert result.ran and not cache.exists()
    # 同一日的原配额观察可续片，但不能再次执行保留清理。
    for _ in range(64):
        continuation = wrapper(agent, now=200_001)
        if continuation is None:
            break
        assert continuation.retention is None
    else:
        pytest.fail("CLI maintenance observation did not settle")
    assert wrapper(agent, now=200_001) is None
    assert wrapper(SimpleNamespace(home_paths=home.owner_home_dir), now=200_000) is None


def test_cli_maintenance_refuses_an_unissued_owner_generation(tmp_path):
    from types import SimpleNamespace

    from agent_py_agent.agent.user_space import owner_maintenance
    from agent_py_agent.agent.user_space.managed_owner_generation import (
        ManagedOwnerGenerationError,
        require_agent_managed_owner_generation,
    )

    home, cache = _home_with_old_cache(tmp_path)
    agent = SimpleNamespace(home_paths=home, _managed_owner_generation=object())
    with pytest.raises(ManagedOwnerGenerationError) as denied:
        require_agent_managed_owner_generation(agent, "request_admission")
    assert denied.value.error_code == "MANAGED_OWNER_GENERATION_INVALID"
    assert owner_maintenance.maybe_run_cli_owner_maintenance(agent, now=200_000) is None
    assert not (home.owner_data_dir / "maintenance.json").exists()
    assert cache.exists()


def test_perf_e_plain_local_completion_calls_safe_maintenance(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.user_space import owner_maintenance
    from agent_py_agent.cli.chat_parts import plain_handlers as module

    called = []
    monkeypatch.setattr(owner_maintenance, "maybe_run_cli_owner_maintenance",
        lambda agent: called.append(agent), raising=False)
    result = SimpleNamespace(response="done", runtime_status="ok")
    agent = SimpleNamespace(run=lambda *args, **kwargs: result, config=SimpleNamespace(agent_name="test"))
    job = SimpleNamespace(request_id="local-test", user="test", system_task=False, prompt_files=[])
    ctx = module.PlainJobContext(job, agent, SimpleNamespace(no_save=True), None, [], lambda: "",
        local_run=SimpleNamespace(request_id=job.request_id, check_admission=lambda: None))
    monkeypatch.setattr(module, "_make_chunk_handler", lambda *args, **kwargs: (None, [0]))
    monkeypatch.setattr(module, "_turn_inject", lambda *args, **kwargs: [])
    monkeypatch.setattr(module, "resume_context_override", lambda args: None)
    monkeypatch.setattr(module, "_render_if_needed", lambda *args: None)
    monkeypatch.setattr(module, "_print_local_timing", lambda *args: None)
    assert module._plain_local_handle(ctx)[0] == "done"
    assert called == [agent]


def test_perf_e_owner_cleanup_pins_directory_before_ancestor_replacement(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import io
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_maintenance import reclaim_owner_orphan_lock_files

    home = ensure_my_agent_home(tmp_path / "home")
    external = tmp_path / "external"
    (external / "daily").mkdir(parents=True)
    sentinel = external / "daily" / "external.json.lock"
    sentinel.write_text("")
    os.utime(sentinel, (1, 1))
    actual = io.cleanup_orphan_lock_files
    swapped = []

    def switch(directory, **kwargs):
        if directory == home.owner_memory_daily_dir and not swapped:
            home.owner_memory_dir.rename(home.owner_home_dir / "moved-memory")
            home.owner_memory_dir.symlink_to(external, target_is_directory=True)
            swapped.append(True)
        return actual(directory, **kwargs)

    monkeypatch.setattr(io, "cleanup_orphan_lock_files", switch)
    reclaim_owner_orphan_lock_files(home)
    assert swapped and sentinel.exists()


def test_perf_e_orphan_cleanup_closes_raw_fd_when_fdopen_fails(tmp_path, monkeypatch):
    import time

    import pytest

    from agent_py_agent.agent.gateway_parts import io

    lock = tmp_path / "old.json.lock"
    lock.write_text("")
    os.utime(lock, (1, 1))
    directory_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    opened = []

    def refuse(fd, *args, **kwargs):
        opened.append(fd)
        raise OSError("fdopen failed before ownership transfer")

    monkeypatch.setattr(io.os, "fdopen", refuse)
    try:
        assert not io._cleanup_orphan_lock_at(directory_fd, lock.name, current=time.time())
        assert opened and lock.exists()
        with pytest.raises(OSError):
            os.fstat(opened[0])
    finally:
        for fd in [*opened, directory_fd]:
            try:
                os.close(fd)
            except OSError:
                pass


# LLM: 使用原异常工厂取得实际四类对象；维护记录不得将未知执行结果改成普通失败或成功。
# 函数用途: 验证LocalStore维护叶子的未知异常按同一对象从两种owner入口上抛。
@pytest.mark.parametrize("kind", ["tool", "bounded"])
def test_b2_r3_local_event_unknown_preserves_original_error(tmp_path, monkeypatch, kind):
    from types import SimpleNamespace

    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
    from agent_py_agent.tests.test_local_store import _r3_owner_store
    from agent_py_agent.tests.test_owner_maintenance_execution_ports import _failure

    home, _store = _r3_owner_store(tmp_path, "data")
    with _failure(kind, monkeypatch) as error:
        # LLM: 原异常对象由真实测试工厂取得，不用同名error_code替代类型。
        # 函数用途: 在被调用维护叶抛出同一个未知结果错误。
        def refuse(*_args, **_kwargs):
            raise error
        monkeypatch.setattr(LocalStore, "maintain_events", refuse)
        # 留存扫描仍走真实条目、字节和时间三重预算，本例验证的是后续事件处理。
        options = {"include_global_indexes": False,
                   "config": SimpleNamespace(retention_scan_slice_entries=1024, retention_scan_slice_ms=5000)}
        with pytest.raises(type(error)) as caught:
            run_owner_retention_if_due(home, now=200_000, **options)
        assert caught.value is error
    assert not (home.owner_data_dir / "maintenance.json").exists()


# LLM: 即使普通错误带未知结果同名error_code也不升级类型；保留原retention口径，新增effect说清失败。
# 函数用途: 验证Store构造或裁剪故障不会反噬owner保留主流程。
@pytest.mark.parametrize("stage", ["construct", "maintain"])
def test_b2_r3_local_event_ordinary_error_is_isolated(tmp_path, monkeypatch, stage):
    from types import SimpleNamespace

    from agent_py_agent.agent import local_storage
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
    from agent_py_agent.tests.test_local_store import _r3_owner_store

    home, _store = _r3_owner_store(tmp_path, "data")
    error = RuntimeError("ordinary synthetic failure")
    error.error_code = "ACTIVE_TURN_OUTCOME_UNCERTAIN"
    # LLM: 即使文本或error_code相同，普通RuntimeError也不能冒充真实执行未知类型。
    # 函数用途: 为构造或维护阶段注入一个普通业务错误。
    def refuse(*_args, **_kwargs):
        raise error
    if stage == "construct":
        monkeypatch.setattr(local_storage, "LocalStore", refuse)
    else:
        monkeypatch.setattr(local_storage.LocalStore, "maintain_events", refuse)
    options = {"include_global_indexes": False,
               "config": SimpleNamespace(retention_scan_slice_entries=1024, retention_scan_slice_ms=5000)}
    result = run_owner_retention_if_due(home, now=200_000, **options)
    marker = json.loads((home.owner_data_dir / "maintenance.json").read_text())
    assert result.status == "success" and result.apply_outcome == "applied"
    assert marker.get("local_store_events_maintenance") == {
        "executed": False, "reason": "error", "error_type": "RuntimeError",
        "side_effects_unknown": True, "counts_complete": False}


# 日调度稍晚于 24 小时，仍须保留进行中的配额游标并从下个维护拍继续。
@pytest.mark.parametrize("quota_tick", [0.000001, 0.001], ids=["entry-budget", "time-budget"])
def test_quota_maintenance_due_and_daily_jitter_converge(tmp_path, monkeypatch, quota_tick):
    import types

    from agent_py_agent.agent.user_space import owner_maintenance as m
    from agent_py_agent.agent.user_space import owner_quota as q
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "isolated-env"))
    home = ensure_my_agent_home(tmp_path / "host")
    quota_path = home.owner_home_dir / "quota.json"
    policy = json.loads(quota_path.read_text())
    policy["max_disk_mb"] = 64
    quota_path.write_text(json.dumps(policy))
    for d in range(500):
        sub = home.owner_workspace_dir / "tree" / f"d{d:04d}"
        sub.mkdir(parents=True, exist_ok=True)
        for f in range(5):
            (sub / f"f{f}").write_bytes(b"x")
    clock = [3_000_000_000.0]
    scan_clock = [0.0]

    def monotonic():
        # 用确定性时钟分别触发条数与时间预算，避免依赖CI宿主当前负载。
        scan_clock[0] += quota_tick
        return scan_clock[0]

    monkeypatch.setattr(q, "time", types.SimpleNamespace(time=lambda: clock[0], monotonic=monotonic))

    for day in range(3):
        clock[0] = 3_000_000_000.0 + day * (86400 + 60)
        assert m.owner_maintenance_due(home.owner_home_dir, now=clock[0]) is True
        result = m.run_owner_retention_if_due(
            home,
            now=clock[0],
            include_global_indexes=False,
        )
        assert result.ran
        if day == 0:
            clock[0] += 60
            assert m.owner_maintenance_due(home.owner_home_dir, now=clock[0])
    # 日调度只保证推进一片；时间预算提前耗尽时继续走原维护入口，不能把三天三片当完成证明。
    for _ in range(256):
        ledger = json.loads((home.owner_home_dir / ".owner-quota-ledger.json").read_text())
        if ledger["reconcile_cursor"]["complete"] and ledger["dirty_since"] is None:
            break
        clock[0] += 60
        assert m.owner_maintenance_due(home.owner_home_dir, now=clock[0])
        result = m.run_owner_retention_if_due(
            home, now=clock[0], include_global_indexes=False,
        )
        assert result.ran
    ledger = json.loads((home.owner_home_dir / ".owner-quota-ledger.json").read_text())
    assert ledger["reconcile_cursor"]["complete"] is True and ledger["dirty_since"] is None


@pytest.mark.parametrize("disk_limit", [0, 100])
def test_started_quota_observation_continues_and_releases_directory_stream(tmp_path, monkeypatch, disk_limit):
    from agent_py_agent.agent.user_space import owner_maintenance as maintenance
    from agent_py_agent.agent.user_space import owner_quota as quota
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path / "home")
    policy = json.loads(home.owner_retention_json.read_text())
    policy["maintenance_interval_seconds"] = 86400
    home.owner_retention_json.write_text(json.dumps(policy))
    home.owner_quota_json.write_text(json.dumps({"max_disk_mb": disk_limit}))
    for number in range(24):
        (home.owner_cache_dir / f"keep-{number}").write_text("synthetic")
    # 只缩小原扫描预算，不显式请求quota；0上限也须完成原观察账义务。
    monkeypatch.setattr(maintenance, "_quota_maintenance_budget", lambda *_: (8, 10))
    descriptor_root = Path("/proc/self/fd") if Path("/proc/self/fd").is_dir() else Path("/dev/fd")

    def owner_descriptors():
        found = []
        if descriptor_root.is_dir():
            for entry in descriptor_root.iterdir():
                try:
                    target = Path(os.readlink(entry))
                except OSError:
                    import sys

                    if sys.platform != "darwin":
                        continue
                    import fcntl

                    try:
                        target = Path(fcntl.fcntl(int(entry.name), 50, bytes(1024)).split(b"\0", 1)[0].decode())
                    except (OSError, ValueError):
                        continue
                if target.is_absolute() and target.is_relative_to(home.owner_home_dir.resolve()):
                    found.append(str(target))
        return found

    saw_partial = False
    saw_owned_descriptor = False
    for tick in range(256):
        now = 200_000 + tick / 1000
        result = maintenance.run_owner_retention_if_due(home, now=now, include_global_indexes=False)
        assert result.ran
        marker = json.loads((home.owner_data_dir / "maintenance.json").read_text())
        storage = marker.get("storage_maintenance", {})
        reconciliation = storage.get("quota_reconciliation", {})
        pending = "cache_tmp_trash" in storage.get("pending_kinds", []) or reconciliation.get("complete") is False
        if pending:
            saw_partial = True
            saw_owned_descriptor = saw_owned_descriptor or bool(owner_descriptors())
            assert marker["maintenance_partial"] is True
            assert maintenance.owner_maintenance_due(home.owner_home_dir, now=now + 0.0001)
        if not marker.get("maintenance_partial") and tick > 0:
            break
    else:
        pytest.fail("started quota observation did not settle within bounded original maintenance slices")
    assert saw_partial
    if descriptor_root.is_dir():
        assert saw_owned_descriptor
        assert owner_descriptors() == []
    assert (os.getpid(), str(home.owner_home_dir.resolve())) not in quota._QUOTA_SCANS
    ledger = quota._read_quota_ledger(home.owner_home_dir)
    assert ledger["reconcile_cursor"]["complete"] is True
    assert all((home.owner_cache_dir / f"keep-{number}").read_text() == "synthetic" for number in range(24))


@pytest.mark.parametrize("conflicting_identity", [False, True])
def test_projection_lanes_bind_default_home_and_reject_explicit_identity_conflict(
    tmp_path, monkeypatch, conflicting_identity,
):
    from dataclasses import replace
    from types import SimpleNamespace

    from agent_py_agent.agent.user_space import owner_maintenance, storage_lanes
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path / "home")
    if conflicting_identity:
        home = replace(home, owner_id="local/another")
    called = []

    def resolve(kind, *, projection_only=False):
        # S2-2：本库自证的两条通道不受全局否决，以删除入口运行；其余删除通道只跑投影。
        assert projection_only is (kind not in storage_lanes.LANE_OWN_STORE_PROOF_KINDS)
        assert kind in storage_lanes.LANE_PROJECTION_BINDINGS or kind in storage_lanes.LANE_OWN_STORE_PROOF_KINDS
        def lane(request):
            called.append(request.home)
            return {"cursor": {}, "complete": True, "items": 0, "bytes": 0}
        return lane

    monkeypatch.setattr(storage_lanes, "resolve_storage_lane", resolve)
    retention = SimpleNamespace(applied=False, legal_hold=False, load_errors=[])
    options = dict(now=200_000, state_locked=True, include_global_indexes=True,
                   quota_max_entries=8, quota_max_ms=5000)
    report = owner_maintenance.run_owner_storage_maintenance_slice(home, {}, retention, **options)
    if conflicting_identity:
        assert not called
        assert report["errors"][0]["error_message"] == "CANONICAL_OWNER_SCOPE_REQUIRED"
        assert report["errors"][0]["side_effects_unknown"] is True
        assert report["errors"][0]["next_action"]
    else:
        assert len(called) == len(storage_lanes.LANE_PROJECTION_BINDINGS) + len(storage_lanes.LANE_OWN_STORE_PROOF_KINDS)
        assert all(value.owner_id == "local/main" and value.owner_home_dir == home.owner_home_dir
                   for value in called)
        assert not report["errors"]
        assert report["pending_kinds"] == []
        assert report["quota_reconciliation"]["complete"] is False and report["continuation_pending"]
        # 同一所有者的原持久配额游标继续推进，投影此时已经结清。
        for _ in range(128):
            report = owner_maintenance.run_owner_storage_maintenance_slice(
                home, {"storage_maintenance": report}, retention, **options,
            )
            assert not report["errors"] and report["pending_kinds"] == []
            assert report["deletion_enabled"] is False
            if not report["continuation_pending"]:
                break
        else:
            pytest.fail("bounded quota continuation did not settle")
        assert report["quota_reconciliation"]["complete"] is True
        assert all(value.owner_id == "local/main" and value.owner_home_dir == home.owner_home_dir
                   for value in called)
    assert report["deletion_enabled"] is False


def test_projection_completion_survives_quota_continuation_and_new_deletion_proof(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.user_space import owner_maintenance as maintenance
    from agent_py_agent.agent.user_space import storage_lanes
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path / "home")
    calls = []
    def resolve(kind, *, projection_only=False):
        def lane(request):
            calls.append((kind, projection_only))
            return {"cursor": {"complete": True}, "complete": True, "items": 0, "bytes": 0}
        return lane
    monkeypatch.setattr(storage_lanes, "resolve_storage_lane", resolve)
    monkeypatch.setattr(maintenance, "_deferred_quota_reconciliation", lambda *args, **kwargs: {"complete": False})
    options = dict(now=200_000, state_locked=True, include_global_indexes=True, quota_max_entries=4096, quota_max_ms=5000)
    unsafe = SimpleNamespace(applied=False, legal_hold=False, load_errors=[])
    first = maintenance.run_owner_storage_maintenance_slice(home, {}, unsafe, **options)
    # S2-2：全局否决下本库自证的两条通道仍以删除入口运行。
    assert {kind for kind, _ in calls} == set(storage_lanes.LANE_PROJECTION_BINDINGS) | storage_lanes.LANE_OWN_STORE_PROOF_KINDS
    assert {kind for kind, projection in calls if not projection} == storage_lanes.LANE_OWN_STORE_PROOF_KINDS
    assert first["pending_kinds"] == [] and first["continuation_pending"]
    calls.clear()
    second = maintenance.run_owner_storage_maintenance_slice(home, {"storage_maintenance": first}, unsafe, **options)
    assert calls == [] and second["pending_kinds"] == []
    safe = SimpleNamespace(applied=True, legal_hold=False, load_errors=[])
    third = maintenance.run_owner_storage_maintenance_slice(home, {"storage_maintenance": second}, safe, **options)
    assert {kind for kind, projection in calls if not projection} == set(storage_lanes.LANE_BINDINGS)
    assert third["pending_kinds"] == [] and third["retention_deletion_safe"] is True


def test_derived_reference_pause_preserves_existing_store_cursor(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from agent_py_agent.agent.memory_store import retention_scan
    from agent_py_agent.agent.user_space import owner_maintenance as maintenance

    root = tmp_path / "owner"
    databases = [root / f"db-{index}.sqlite3" for index in range(9)]
    monkeypatch.setattr(maintenance, "_local_store_database_paths", lambda _root: (databases, []))
    failure = OSError("reference source temporarily unavailable")
    def paused(*args):
        raise failure
    monkeypatch.setattr(retention_scan, "owner_protected_ref_ids", paused)
    cursor = {"after": "db-7.sqlite3", "pending": [], "mode": "all"}
    report = maintenance._prune_local_store_derived_records(root, now=datetime.now(timezone.utc), cursor=cursor)
    assert report["partial"] and report["executed"] is False
    assert report["cursor"] == cursor and report["cursor"] is not cursor
    assert report["error_message"] == str(failure) and report["next_action"]


def test_completed_quota_observation_revalidates_before_reuse_and_detects_external_write(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import owner_maintenance as maintenance
    from agent_py_agent.agent.user_space import owner_quota
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path / "home")
    options = dict(state_locked=True, max_entries=8, max_ms=5000)
    previous = None
    for _ in range(128):
        previous = maintenance._deferred_quota_reconciliation(home, previous=previous, **options)
        if previous["complete"]:
            break
    else:
        pytest.fail("原8条配额预算未完成基线")
    calls, original = [], owner_quota.reconcile_owner_quota_slice
    def observed(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(owner_quota, "reconcile_owner_quota_slice", observed)
    reused = maintenance._deferred_quota_reconciliation(home, previous=previous, **options)
    assert reused["complete"] and reused["reused_completed"] and calls == []
    # 未声明外写改变根成员：原元数据门必须拒绝复用，重新进入相同8条预算的真实扫描。
    (home.owner_home_dir / "external-evidence").write_text("new data")
    changed = maintenance._deferred_quota_reconciliation(home, previous=reused, **options)
    assert calls == [True] and changed["complete"] is False
    assert "reused_completed" not in changed


def test_foreign_thread_io_does_not_change_owner_fd_balance(tmp_path):
    home = ensure_my_agent_home(tmp_path / 'foreign')
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    stop, ready, installed = threading.Event(), threading.Event(), threading.Event()
    wrote_after_install, close_requested, closed = threading.Event(), threading.Event(), threading.Event()
    descriptor_lock = threading.Lock()
    held, errors = [], []

    def close_held():
        with descriptor_lock:
            if held:
                os.close(held.pop())

    def foreign_writer():
        try:
            with descriptor_lock:
                held.append(os.open(tmp_path / 'held.txt', os.O_WRONLY | os.O_CREAT, 0o600))
            while not stop.is_set():
                with descriptor_lock:
                    observed = installed.is_set()
                    (tmp_path / 'foreign.txt').write_text('foreign writer\n', encoding='utf-8')
                    ready.set()
                    if observed:
                        wrote_after_install.set()
                if close_requested.is_set():
                    close_held()
                    closed.set()
                stop.wait(0.01)
        except Exception as exc:
            errors.append(exc)
        finally:
            close_held()

    thread = threading.Thread(target=foreign_writer, daemon=True)
    thread.start()
    try:
        assert ready.wait(5), '外部写线程没有准备完成'
        gc.collect()
        # 只在写入句柄关闭后取同目录范围基准，目录外持有的 FD 不归因于维护。
        with descriptor_lock:
            before_fds = _fd_count(root=home.root)
        installed.set()
        assert wrote_after_install.wait(5)
        close_requested.set()
        assert closed.wait(5)
        now = time.time()
        for tick in range(128):
            assert owner_maintenance.owner_maintenance_due(home.owner_home_dir, now=now + tick)
            result = owner_maintenance.run_owner_retention_if_due(home, now=now + tick)
            marker = json.loads((home.owner_data_dir / 'maintenance.json').read_text())
            if marker.get('maintenance_partial') is False:
                quota = json.loads((home.owner_home_dir / '.owner-quota-ledger.json').read_text())
                assert quota['reconcile_cursor']['complete'] is True and quota['dirty_since'] is None
                break
        else:
            pytest.fail(f'维护未在有界续片内完成：{marker}')
    finally:
        stop.set()
        thread.join(5)
        close_held()
        assert not thread.is_alive(), '外部写线程未退出'
    assert errors == []
    assert result.ran
    assert _settled_fd_delta(before_fds, root=home.root) <= 0


# LLM: 冷真实入口沿不可变候选快照读取，不预创建锁或替代领域算法。
def test_cold_candidate_snapshot_takes_no_write_lock(tmp_path, monkeypatch):
    """冷 owner 的候选快照不需要写锁；有限续片中的真实读取留在门外。"""
    home = ensure_my_agent_home(tmp_path / 'candidate-cold')
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    lock = home.owner_memory_candidates_jsonl.with_suffix('.jsonl.lock')
    assert not lock.exists()
    births, flocks, reads = [], [], []
    original_open = json_io._open_private_lock_descriptor
    original_flock = json_io._flock_descriptor
    original_read = retention_scan._PinProjection._candidate_rows

    # 函数用途: 观察准确候选锁FD的出生窗口。
    def opened(path):
        if path == lock:
            births.append(path)
        return original_open(path)

    # LLM: 以设备及inode匹配真实候选FD，原flock及其阻塞行为保持。
    def flocked(descriptor, *, blocking=True):
        if lock.exists():
            actual, target = os.fstat(descriptor), lock.stat()
            if (actual.st_dev, actual.st_ino) == (target.st_dev, target.st_ino):
                flocks.append(descriptor)
        return original_flock(descriptor, blocking=blocking)

    # LLM: 透传原只读借用入口，不伪造缓存或返回行。
    # 函数用途: 观察真实候选解析时的门状态。
    def scanned(projection, path):
        if path == home.owner_memory_candidates_jsonl:
            reads.append(path)
        yield from original_read(projection, path)

    monkeypatch.setattr(json_io, '_open_private_lock_descriptor', opened)
    monkeypatch.setattr(json_io, '_flock_descriptor', flocked)
    monkeypatch.setattr(retention_scan._PinProjection, '_candidate_rows', scanned)
    for tick in range(128):
        result = owner_maintenance.run_owner_retention_if_due(home, now=time.time() + tick)
        if reads:
            break
    assert result.ran and result.apply_outcome == 'applied'
    assert births == flocks == [], '不可变候选快照读取不应创建或等待写锁'
    assert reads and all(path == home.owner_memory_candidates_jsonl for path in reads)
    assert not lock.exists()
    assert (home.owner_data_dir / "maintenance.json").is_file()


# LLM: 使用真实候选writer与删除CAS；不重入门、准确删除回执和实际清空均须满足。
def test_owner_retention_deletes_only_due_candidate(tmp_path):
    """维护回执的删除 ID 必须与实际退役的候选一致。"""
    home = ensure_my_agent_home(tmp_path / 'candidate-due')
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
    candidates = memory_candidates.CandidateService(home.owner_memory_candidates_jsonl)
    candidate = candidates.observe(memory_candidates.CandidateObservation(candidate_type='lesson',
        content='到期候选正文', subject_key='w14.candidate-retire', origin='model_inferred',
        scope=memory_candidates.MemoryScope('personal', 'personal'), promotion_target='lesson'))
    candidates.transition(candidate.candidate_id, 'rejected', reviewer='fixture')
    assert len(candidates.list()) == 1
    clock = time.time() + 40 * 86400
    removals = []
    for tick in range(128):
        result = owner_maintenance.run_owner_retention_if_due(home, now=clock + tick)
        assert result.ran and result.apply_outcome == 'applied'
        if result.retention is not None:
            assert result.retention.ok
            removals.extend((action.record_id, action.status) for action in result.retention.actions
                            if action.operation == 'candidate_delete')
        if not candidates.list():
            break
    assert candidates.list() == [] and removals == [(candidate.candidate_id, 'deleted')]


def test_candidate_repair_closed_commit_blocks_first_sidecar_and_preserves_source(tmp_path):
    source = tmp_path / "candidates.jsonl"
    source.write_text(json.dumps(_rows(1)[0].to_record()) + "\n")
    initial = source.read_bytes()
    service = memory_candidates.CandidateService(source)
    error = GlobalWriteCommitUnavailable("repair owner closed")

    def refuse(_operation):
        raise error

    with pytest.raises(GlobalWriteCommitUnavailable) as denied:
        service.advance_read_index(commit=refuse)
    assert denied.value is error and source.read_bytes() == initial
    assert set(tmp_path.iterdir()) == {source}
    assert service.advance_read_index()
    assert service.readonly_page(limit=1).total == 1
