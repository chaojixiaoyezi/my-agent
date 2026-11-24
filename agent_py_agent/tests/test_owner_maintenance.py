from __future__ import annotations

import json
import os
from pathlib import Path

import pytest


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


def test_perf_e_cli_maintenance_refuses_restricted_or_missing_execution(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts import request_entry_admission
    from agent_py_agent.agent.user_space import owner_maintenance as module

    home, cache = _home_with_old_cache(tmp_path)
    wrapper = getattr(module, "maybe_run_cli_owner_maintenance", None)
    assert callable(wrapper), "missing safe CLI maintenance wrapper"
    monkeypatch.setattr(request_entry_admission, "request_execution_required", lambda: True)
    assert wrapper(SimpleNamespace(home_paths=home), now=200_000) is None
    monkeypatch.setattr(request_entry_admission, "request_execution_required", lambda: False)

    def refuse(**kwargs):
        raise RuntimeError("execution unavailable")

    monkeypatch.setattr(request_entry_admission, "require_request_execution", refuse)
    assert wrapper(SimpleNamespace(home_paths=home), now=200_000) is None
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
@pytest.mark.parametrize("transition", [False, True])
@pytest.mark.parametrize("kind", ["outcome", "context", "tool", "bounded"])
def test_b2_r3_local_event_unknown_preserves_original_error(tmp_path, monkeypatch, kind, transition):
    from types import SimpleNamespace

    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
    from agent_py_agent.tests.test_local_store import _r3_owner_store
    from agent_py_agent.tests.test_local_store_coordinator_io import Door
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
        if transition:
            options["commit_transition"] = Door()
        with pytest.raises(type(error)) as caught:
            run_owner_retention_if_due(home, now=200_000, **options)
        assert caught.value is error
    assert not (home.owner_data_dir / "maintenance.json").exists()


# LLM: 即使普通错误带未知结果同名error_code也不升级类型；保留原retention口径，新增effect说清失败。
# 函数用途: 验证Store构造或裁剪故障不会反噬owner保留主流程。
@pytest.mark.parametrize("transition", [False, True])
@pytest.mark.parametrize("stage", ["construct", "maintain"])
def test_b2_r3_local_event_ordinary_error_is_isolated(tmp_path, monkeypatch, stage, transition):
    from types import SimpleNamespace

    from agent_py_agent.agent import local_storage
    from agent_py_agent.agent.user_space.owner_maintenance import run_owner_retention_if_due
    from agent_py_agent.tests.test_local_store import _r3_owner_store
    from agent_py_agent.tests.test_local_store_coordinator_io import Door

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
    if transition:
        options["commit_transition"] = Door()
    result = run_owner_retention_if_due(home, now=200_000, **options)
    marker = json.loads((home.owner_data_dir / "maintenance.json").read_text())
    assert result.status == "success" and result.apply_outcome == "applied"
    assert marker.get("local_store_events_maintenance") == {
        "executed": False, "reason": "error", "error_type": "RuntimeError",
        "side_effects_unknown": True, "counts_complete": False}


# LLM: 借用真实C/claim/P3 fixture；观察真实LocalStore SQL与文件读取，不以Door模拟替代实际短门合同。
# 函数用途: 验证SQL和封存段删除走原短门，段尾读取与锁等待在门外，活动流水保持原件。
def test_b2_r3_actual_c_local_events_use_short_writes_and_outside_reads(tmp_path, monkeypatch):
    import sqlite3
    import time
    from contextlib import closing, contextmanager

    from agent_py_agent.agent.common.request_execution_ports import (
        RequestExecutionOutcomeUncertainError,
    )
    from agent_py_agent.agent.gateway_parts.multiprocess_background_execution import (
        require_background_transaction,
    )
    from agent_py_agent.agent.local_storage import LocalStore, maintenance
    from agent_py_agent.agent.local_storage.events import (
        event_segments_dir,
        read_events_db_identity,
        write_event_segment_manifest_unlocked,
    )
    from agent_py_agent.agent.local_storage.maintenance import STEADY_STATE_EVENTS_KEEP_LAST
    from agent_py_agent.tests.test_gateway_background_curator_transactions import (
        curator_case,
        run_original,
    )
    from agent_py_agent.tests.test_local_store import _b2_seed_events

    with curator_case(tmp_path, monkeypatch, source_kind="maintenance") as (agent, _, _, gate, claim, _):
        # 本例核读写门归属；显式有限预算让初轮完成引用发现，默认续片另有覆盖。
        agent.config.retention_scan_slice_entries = 1024
        agent.config.retention_scan_slice_ms = 5000
        store = LocalStore(agent.config.local_store_path)
        store.reset()
        _b2_seed_events(store, 25005)
        # S2-1 起本地事件另有按龄上限（audit_days）：种子事件的 created_at=1 会被存储通道整批按龄删掉。
        #   本例只核读写门归属，把种子时间放到当下，留给按条数保留（保留最近两万条）处理。
        with closing(sqlite3.connect(store.db_path)) as conn, conn:
            conn.execute("UPDATE events SET created_at=?", (time.time(),))
        active_bytes = store.events_path.read_bytes()
        active_inode = store.events_path.stat().st_ino
        directory = event_segments_dir(store.events_path)
        directory.mkdir()
        expired, retained = (directory / name for name in ("2020-01-01.jsonl", "2020-01-02.jsonl"))
        # S2-1：带 manifest 的封存段按量证明（库身份一致、段内事件都已不在表中）才删；没有 manifest 的段
        #   只按龄删除，段名日期与段尾 created_at 都要过期——retained 的段尾是新的，两条规则都不删它。
        expired.write_text(json.dumps({"event_id": "b2-000000", "created_at": 1}) + "\n")
        retained.write_text(json.dumps({"event_id": "b2-025004", "created_at": time.time()}) + "\n")
        with store._connection() as conn:
            write_event_segment_manifest_unlocked(expired, read_events_db_identity(conn))
        retained_bytes, retained_inode = retained.read_bytes(), retained.stat().st_ino
        segment_identities = {(path.stat().st_dev, path.stat().st_ino) for path in (expired, retained)}
        original_open, original_connect = Path.open, sqlite3.connect
        original_fdopen, original_unlink = os.fdopen, Path.unlink
        original_lock = LocalStore._coordinator_events_lock
        original_maintain = LocalStore.maintain_events
        original_lane = maintenance.maintain_local_events_lane
        maintaining = []
        lane_counts = []
        observed = set()
        # Cat3-R4 只读封存段尾，活动流水可继续追加，但维护不得读取或重写它。
        def opened(path, *args, **kwargs):
            if maintaining and path == store.events_path and "r" in (args[0] if args else kwargs.get("mode", "r")):
                pytest.fail("维护不得读取活动 JSONL")
            return original_open(path, *args, **kwargs)

        def segment_open(descriptor, *args, **kwargs):
            info = os.fstat(descriptor)
            if maintaining and (info.st_dev, info.st_ino) in segment_identities:
                with pytest.raises(RequestExecutionOutcomeUncertainError):
                    require_background_transaction("observe_event_file_read")
                observed.add("read")
            return original_fdopen(descriptor, *args, **kwargs)

        def unlink(path, *args, **kwargs):
            if maintaining and path in (expired, retained, store.events_path):
                assert path == expired
                assert require_background_transaction("observe_event_segment_unlink") is None
                observed.add("unlink")
            return original_unlink(path, *args, **kwargs)
        # LLM: 只观察同一维护库的连接出生，不替代SQLite连接或业务SQL。
        # 函数用途: 核对实际C库连接是在原短写门内打开。
        def connect(path, *args, **kwargs):
            if maintaining and Path(path) == store.db_path:
                assert require_background_transaction("observe_event_connect") is None
                observed.add("sql")
            return original_connect(path, *args, **kwargs)
        # LLM: 原事件双层锁照常运行；观察的是进入等待之前是否已退出短门。
        # 函数用途: 核对文件锁等待不持后台事务。
        @contextmanager
        def event_lock(actual):
            with pytest.raises(RequestExecutionOutcomeUncertainError):
                require_background_transaction("observe_event_lock_wait")
            observed.add("lock")
            with original_lock(actual):
                yield
        # LLM: 仅用本地标记隔离观测范围，不改maintain参数、结果或原C提交来源。
        # 函数用途: 在真实维护调用期间开启IO观测。
        def maintain(actual, **kwargs):
            maintaining.append(True)
            try:
                return original_maintain(actual, **kwargs)
            finally:
                maintaining.pop()

        # LLM: 真实W6 lane返回时只读采样；后续响应收尾还会追加审计事件，不是该lane的保留结果。
        # 函数用途: 在准确维护边界记录同一SQL快照，不替换维护实现或修改事件数据。
        def maintain_lane(request):
            result = original_lane(request)
            with closing(original_connect(store.db_path.as_uri() + "?mode=ro", uri=True)) as conn:
                lane_counts.append(conn.execute(
                    "SELECT COUNT(*), SUM(event_type!='old'), SUM(event_type='old') FROM events").fetchone())
            return result

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", opened)
            patch.setattr(os, "fdopen", segment_open)
            patch.setattr(Path, "unlink", unlink)
            patch.setattr(sqlite3, "connect", connect)
            patch.setattr(LocalStore, "_coordinator_events_lock", event_lock)
            patch.setattr(LocalStore, "maintain_events", maintain)
            patch.setattr(maintenance, "maintain_local_events_lane", maintain_lane)
            response = run_original(agent, gate, claim)
        assert response["ok"] is True, json.dumps(response, ensure_ascii=False)
        marker = json.loads((agent.home_paths.owner_data_dir / "maintenance.json").read_text())
        assert marker.get("local_store_events_maintenance", {}).get("deleted_db") == 5000
        assert marker["local_store_events_maintenance"]["deleted_jsonl"] == 1
        assert observed == {"sql", "lock", "read", "unlink"}
        assert not expired.exists()
        assert (retained.read_bytes(), retained.stat().st_ino) == (retained_bytes, retained_inode)
        assert store.events_path.stat().st_ino == active_inode
        assert store.events_path.read_bytes().startswith(active_bytes)
        assert len(lane_counts) == 1
        total, non_old, old = lane_counts[0]
        assert total == STEADY_STATE_EVENTS_KEEP_LAST
        assert non_old == 2 and old == total - non_old
        with closing(original_connect(store.db_path)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM events WHERE event_type='old'").fetchone()[0] == old


# LLM: R8-MAINT-01：多进程Coordinator发现层必须识别已提交partial与有限配额待续作账本，且稍晚于24小时的日调度不得令活跃配额游标过期重开。
# 函数用途: 验证生产发现层与transition执行链在日内续作与稍迟日调度下均能收敛配额对账。
@pytest.mark.parametrize("quota_tick", [0.000001, 0.001], ids=["entry-budget", "time-budget"])
def test_r8_maint_01_gateway_discovery_and_daily_jitter_converge(tmp_path, monkeypatch, quota_tick):
    import types

    from agent_py_agent.agent.gateway_parts import (
        multiprocess_background_discovery as discovery_module,
    )
    from agent_py_agent.agent.gateway_parts.multiprocess_background_discovery import (
        _maintenance_has_due_work,
    )
    from agent_py_agent.agent.gateway_parts.multiprocess_background_request import (
        freeze_source,
        read_source,
    )
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.user_space import owner_maintenance as m
    from agent_py_agent.agent.user_space import owner_quota as q
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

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

    def source_payload():
        ref = freeze_source(
            home.root, OwnerIdentity.local_main(), home.owner_data_dir / "maintenance.json", "maintenance"
        )
        return read_source(home.root, ref)

    config = AgentConfig(
        my_agent_home=str(home.root),
        memory_curator_enabled=False,
        enable_self_learning=False,
        owner_maintenance_scan_interval_seconds=60,
        gateway_worker_process_count=1,
    )
    discovery = types.SimpleNamespace(
        control=types.SimpleNamespace(home_root=home.root, config=config),
        _source_cursors={},
    )
    discovery._managed_canonical_root = types.MethodType(
        discovery_module.CoordinatorBackgroundRequests._managed_canonical_root, discovery)
    target = types.SimpleNamespace(identity=OwnerIdentity.local_main(), home_dir=home.owner_home_dir)
    for day in range(3):
        clock[0] = 3_000_000_000.0 + day * (86400 + 60)
        assert _maintenance_has_due_work(source_payload(), clock[0]) is True
        result = m.run_owner_retention_if_due(
            home,
            now=clock[0],
            include_global_indexes=False,
            commit_transition=lambda operation: operation(),
        )
        assert result.ran
        assert not _maintenance_has_due_work(source_payload(), clock[0] + 60)
        if day == 0:
            clock[0] += 60
            assert _maintenance_has_due_work(source_payload(), clock[0]) is True
            with monkeypatch.context() as patch:
                patch.setattr(discovery_module, "time", types.SimpleNamespace(time=lambda: clock[0]))
                refs = [
                    ref
                    for ref in discovery_module.CoordinatorBackgroundRequests._owner_sources(discovery, target)
                    if ref["kind"] == "maintenance"
                ]
            assert len(refs) == 1
    # 日调度只保证推进一片；时间预算提前耗尽时继续走原维护入口，不能把三天三片当完成证明。
    for _ in range(256):
        ledger = json.loads((home.owner_home_dir / ".owner-quota-ledger.json").read_text())
        if ledger["reconcile_cursor"]["complete"] and ledger["dirty_since"] is None:
            break
        clock[0] += 60
        assert _maintenance_has_due_work(source_payload(), clock[0])
        result = m.run_owner_retention_if_due(
            home, now=clock[0], include_global_indexes=False,
            commit_transition=lambda operation: operation(),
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


def test_coordinator_projection_completion_survives_quota_continuation_and_new_deletion_proof(tmp_path, monkeypatch):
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
    options = dict(now=200_000, coordinator=True, commit_transition=lambda operation: operation())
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

    from agent_py_agent.agent.local_storage import records
    from agent_py_agent.agent.user_space import owner_maintenance as maintenance

    root = tmp_path / "owner"
    databases = [root / f"db-{index}.sqlite3" for index in range(9)]
    monkeypatch.setattr(maintenance, "_local_store_database_paths", lambda _root: (databases, []))
    failure = OSError("reference source temporarily unavailable")
    def paused(*args):
        raise failure
    monkeypatch.setattr(records, "owner_protected_ref_ids", paused)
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
    options = dict(coordinator=False, commit_transition=None, state_locked=True, max_entries=8, max_ms=5000)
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
