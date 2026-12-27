"""定时任务每拍的读取次数、领取竞争与下一拍换代。"""
import time

import pytest

from agent_py_agent.agent.common.step_looks import one_step
from agent_py_agent.agent.conversation.store_wakes import WakePlanningCursor
from agent_py_agent.agent.scheduler import repository
from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish
from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_MS
from agent_py_agent.tests.test_hist_index import _append_history, _calls
from agent_py_agent.tests.test_scheduler_closed_tick import _assert_dispatch, _running, _tick
from agent_py_agent.tests.test_scheduler_pre_script_lane import _consume, _create
from agent_py_agent.tests.test_scheduler_pre_script_lane import monitor as monitor
from agent_py_agent.tests.test_scheduler_round_cost import _history_case, _other_writer

histories = pytest.mark.parametrize(("kind", "n"), [(k, n) for k in ("main", "user") for n in (300, 3000)])


@histories
def test_closed_cursor_uses_remaining_slice(tmp_path, kind, monkeypatch, n):
    _, repo, service, job = _history_case(tmp_path, kind, n)
    claim = _running(repo, service, job)
    repo.finish_run(*claim, SchedulerRunFinish(status="done", now=953))
    observed, page = [], WakePlanningCursor.page

    def read(cursor, *, limit, deadline):
        observed.append(deadline)
        return page(cursor, limit=limit, deadline=deadline)

    monkeypatch.setattr(WakePlanningCursor, "page", read)
    start = time.monotonic()
    service._tick_progress._attention_scan_after = start + 30
    stop = start + STORAGE_LANE_SLICE_MS / 2000
    assert not service.prepare_tick_slice(now=954, deadline=stop, limit=16)
    first = time.monotonic()
    assert service.tick_slice_idle(now=955)
    assert observed[0] == stop
    assert first < observed[1] <= time.monotonic() + STORAGE_LANE_SLICE_MS / 1000
    assert not service.prepare_tick_slice(now=956, deadline=start, limit=16)
    assert observed[-1] == start
    assert not service.tick_slice_idle(now=1000)


@pytest.mark.parametrize("n", (300, 3000))
def test_script_round_reads_definition_and_records_once(monitor, monkeypatch, n):
    from agent_py_agent.agent.agent_core import (
        runtime_mixin,
        tool_call_runtime,
        tool_runtime_ledger,
    )
    from agent_py_agent.agent.assets.descriptor import RuntimeSummary
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.agent.workflows import run_summary_index

    job = _create(monitor, output=False)
    _append_history(monitor.repo, job, n)
    assert any(monitor.repo.maintain_history_index()["complete"] for _ in range(64))
    store = ScriptStore(monitor.agent.home_paths.owner_home_dir)
    key = job["pre_script"]
    definition = store._summary_snapshot(key)
    index = run_summary_index.RunSummaryIndex(store.owner_home)
    rows = [{"run_id": f"old-{i}", "run_at": f"2025-01-01T00:00:00.{i:06}Z",
             "status": "succeeded", "duration_ms": 10, "last_error": ""} for i in range(n)]
    index.ingest("script", key, RuntimeSummary(), definition["metadata"], rows)
    calls = []

    def observe(module, name):
        original = getattr(module, name)
        monkeypatch.setattr(module, name, lambda *a, **kw: calls.append(name) or original(*a, **kw))

    observe(run_summary_index.RunSummaryIndex, "connection")
    observe(runtime_mixin, "_turn_skill_snapshot")
    for module in (tool_call_runtime, tool_runtime_ledger):
        observe(module, "write_boundary_with_runtime_ledger")
    first, counts = job["next_run_at"], []
    for number in (1, 2):
        calls.clear()
        identity = _consume(monitor, job, first + 120 * (number - 1))
        counts.append((calls.count("connection"), calls.count("_turn_skill_snapshot"),
                       calls.count("write_boundary_with_runtime_ledger")))
        assert store.get_script(key)["runtime_summary"]["run_count"] == n + number
        row, = monitor.repo.history(job_id=job["job_id"], limit=1)[0]
        assert row["run_id"] == identity
        assert row["pre_script_observation"]["status"] == "quiet"
        if number == 1:
            path = store.owner_home / "scripts" / key / definition["entrypoint"]
            path.write_text("import sys\nprint(sum(range(1000)), file=sys.stderr)\n")
        else:
            assert row["pre_script_observation"]["stderr_tail"].strip() == "499500"
    assert counts == [(1, 0, 1)] * 2, counts


@histories
def test_one_path_batch_per_launch(tmp_path, kind, monkeypatch, n):
    from agent_py_agent.agent.agent_core.self_map_bootstrap import _script_runtime_options
    from agent_py_agent.agent.conversation.store_wake_publication import _publication_guard
    from agent_py_agent.agent.tooling import registry_workspace, write_boundary
    from agent_py_agent.agent.workflows import script_runner

    agent, _, _, _ = _history_case(tmp_path, kind, n)
    home, owner = agent.home_paths.root, agent.home_paths.owner_home_dir
    work = owner / "reports"
    work.mkdir()
    paths = tuple(work / str(i) for i in range(60))
    calls, resolve = [], script_runner.resolve_protection_paths

    monkeypatch.setattr(script_runner, "resolve_protection_paths", lambda g: calls.append(len(g)) or resolve(g))
    probes, real = [], registry_workspace.real_path
    monkeypatch.setattr(registry_workspace, "real_path", lambda p: probes.append(p) or real(p))
    access = write_boundary.resolve_access_path
    monkeypatch.setattr(write_boundary, "resolve_access_path", lambda p: probes.append(p) or access(p))
    boundary = {"execution_cwd": work, "allowed_read_roots": [str(p) for p in paths]}
    assert _script_runtime_options(agent, boundary=boundary)["public_read_roots"] == paths
    options = dict(owner_scope_root=owner, agent_home_root=home, read_scope_mode="exact",
                   extra_write_roots=paths[:10], public_read_roots=paths[10:20],
                   host_exclusive_paths=paths[20:30],
                   write_protection=write_boundary.SandboxWriteProtection(paths[30:40], paths[40:50]),
                   host_path_protection=script_runner.HostSandboxPaths(readonly=paths[50:]))
    with _calls(owner) as checks, _publication_guard(owner, blocking=False):
        runner = script_runner.ScriptRunner(owner, **options)
    print(kind, n, checks)
    assert checks["lstat"] <= 2 * len(paths) + 8 * len(work.parts), checks
    assert runner.extra_write_roots == paths[:10] and runner.write_protection.denied_roots == paths[40:50]
    assert registry_workspace.effective_registry_cwd(owner, {"execution_cwd": work}) == work
    previous = list(calls)
    work.rename(owner / "old-reports")
    work.symlink_to(owner.parent / "other", target_is_directory=True)
    with pytest.raises(ValueError, match="SCRIPT_EXACT_READ_ROOT_OWNER_DENIED"):
        script_runner.ScriptRunner(owner, **options)
    assert registry_workspace.effective_registry_cwd(owner, {"execution_cwd": work}) == owner.parent / "other"
    assert _script_runtime_options(agent, boundary=boundary)["public_read_roots"][0] == owner.parent / "other" / "0"
    assert probes == [work, work], len(probes)
    assert previous == [60] and calls == [60, 60], calls


@histories
def test_step_connections_and_claim_witness(tmp_path, kind, monkeypatch, n):
    import sqlite3

    _, repo, service, job = _history_case(tmp_path, kind, n)
    key, cid = _running(repo, service, job)
    due, clock = repo.due_index, repo._claim_clock
    calls = []
    connect, read, overlay = sqlite3.connect, clock.connect, clock.apply_renewals
    verify = repository._verify_committed_witness

    def opened(path, *args, **kwargs):
        if due.path.name in str(path):
            calls.append("due")
        return connect(path, *args, **kwargs)

    with monkeypatch.context() as patch, one_step():
        patch.setattr(sqlite3, "connect", opened)
        patch.setattr(clock, "connect", lambda **kw: calls.append("clock") or read(**kw))
        patch.setattr(clock, "apply_renewals", lambda store: calls.append("row") or overlay(store))
        patch.setattr(repository, "_verify_committed_witness", lambda *a: calls.append("store") or verify(*a))
        for _ in range(4):
            assert repo.get_active_run(key)["claim_id"] == cid
            assert repo.get_job(job["job_id"])["name"] == job["name"]
            projected = due.owner_due_projection(repo.due_owner, deadline=time.monotonic() + 1)
            assert projected is not None
        counts = [calls.count(label) for label in ("clock", "due", "store", "row")]
        other = _other_writer(repo)
        assert other.heartbeat_run(key, cid, lease_seconds=200, now=953)
        assert repo.get_active_run(key)["claim_expires_at"] == 1153
        due.publish_due(repo.due_owner, 1500, now=projected[1] + 1)
        assert due.owner_due_projection(repo.due_owner, deadline=time.monotonic() + 1)[0] == 1500
    assert counts == [1, 1, 1, 1], counts


@histories
def test_step_read_loses_to_other_process(tmp_path, kind, n):
    import json
    import subprocess
    import sys

    _, repo, _, job = _history_case(tmp_path, kind, n)
    row = repo.reserve_manual_run(job["job_id"], now=940)
    key, now = row["run_id"], row["dispatch_after"]
    script = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
owner, key, now = json.loads(sys.argv[2])
repo = SchedulerRepository(Path(sys.argv[1]), owner_provider=owner["provider"],
                           owner_kind=owner["kind"], owner_id=owner["id"])
print(repo.claim_run(key, now=now, lease_seconds=120)["claim_id"], flush=True)
sys.stdin.readline()
"""
    with one_step():
        source = repo._tick_store_source()
        assert source.store["runs"][key]["status"] == "queued"
        with subprocess.Popen([sys.executable, "-c", script, str(repo.root), json.dumps([repo.owner, key, now])],
                              text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as peer:
            winner = peer.stdout.readline().strip()
            assert winner and repo.claim_run(key, now=now, lease_seconds=120) is None
            peer.communicate("\n", timeout=60)
            assert peer.returncode == 0
    with one_step():
        current = repo.get_active_run(key)
        assert (current["claim_id"], current["claim_epoch"]) == (winner, 1)
        assert repo.claim_run(key, now=now + 1, lease_seconds=120)["claim_epoch"] == 2


@histories
def test_cold_planning_and_live_local_recovery(tmp_path, kind, monkeypatch, n):
    _, repo, service, job = _history_case(tmp_path, kind, n)
    key, cid = _running(repo, service, job)
    cold, calls = _other_writer(repo), []
    read = repository._read_store_bytes
    apply = repo._claim_clock.apply_selected_renewals
    with monkeypatch.context() as patch, one_step():
        patch.setattr(repository, "_read_store_bytes", lambda path: calls.append("cold") or read(path))
        for _ in range(4):
            assert cold._tick_store_source().store["runs"][key]["claim_id"] == cid
            cold._release_tick_store_source()
    with monkeypatch.context() as patch:
        patch.setattr(repo._claim_clock, "apply_selected_renewals", lambda *a, **kw: calls.append("clock") or apply(*a, **kw))
        # 初次回填完成后要先确认本页没有终态，随后四拍才有可复用的证明。
        assert not _tick(service, 953)
        assert key in repo._recovery_history_absent[1]
        before = calls.count("clock")
        for _ in range(4):
            assert not _tick(service, 953)
        counts = [calls.count("cold"), calls.count("clock") - before]
        claim = repo.get_active_run(key)
        terminal = repository._terminal_run_payload(claim, SchedulerRunFinish(status="done", now=954), now=954)
        cold._history_index.append([terminal])
        for _ in range(16):
            assert not _tick(service, 955)
            if repo.get_active_run(key) is None:
                break
        assert repo.get_active_run(key) is None
    assert counts == [1, 0], counts


@histories
def test_idle_reads_only_intent_and_one_history_stamp(tmp_path, kind, n, monkeypatch):
    from agent_py_agent.agent.runtime_db import recovery_guard

    _, repo, service, job = _history_case(tmp_path, kind, n)
    _running(repo, service, job)
    progress, calls = service._tick_progress, []
    stamp, probe = repo._history_index.maintenance_stamp, recovery_guard._look_at_database
    monkeypatch.setattr(repo._history_index, "maintenance_stamp", lambda **k: calls.append("history") or stamp(**k))
    monkeypatch.setattr(recovery_guard, "_look_at_database", lambda path: calls.append("db") or probe(path))
    with recovery_guard.sqlite_wakeup():
        for _ in range(4):
            assert progress._history_idle_token(repo) is not None
            assert not progress._has_pending_recovery_intent(repo)
    assert calls == ["history"], calls


@histories
def test_history_yield_after_dispatch(tmp_path, kind, n, monkeypatch):
    _, repo, service, job = _history_case(tmp_path, kind, n)
    advance = repo._advance_history_index_slice

    def exhausted(*, deadline):
        monkeypatch.setattr(repo, "_advance_history_index_slice", advance)
        return advance(deadline=time.monotonic())

    monkeypatch.setattr(repo, "_advance_history_index_slice", exhausted)
    _assert_dispatch(repo, service, _tick(service, 1002), job, 1002)


@histories
def test_active_schedule_shortcuts_retirement(tmp_path, kind, n, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery as wake

    agent, repo, _, job = _history_case(tmp_path, kind, n)
    home, seen, roots = agent.home_paths.owner_home_dir, [], wake._retirement_store_roots
    monkeypatch.setattr(wake, "_retirement_store_roots", lambda *a: seen.append(1) or roots(*a))
    assert wake.owner_retirement_readiness(home) == wake.OwnerRetirementState.PRESENT
    repo.pause_job(job["job_id"], expected_version=job["version"], now=930)
    wake.owner_retirement_readiness(home)
    assert seen == [1], seen
