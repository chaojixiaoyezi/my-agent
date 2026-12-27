"""定时任务每拍的读取次数、领取竞争与下一拍换代。"""
import time

import pytest

from agent_py_agent.agent.conversation.store_wakes import WakePlanningCursor
from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish
from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_MS
from agent_py_agent.tests.test_m1_post_storm_quiet import BOTH
from agent_py_agent.tests.test_scheduler_closed_tick import _running
from agent_py_agent.tests.test_scheduler_pre_script_lane import monitor as monitor
from agent_py_agent.tests.test_scheduler_round_cost import _history_case


@BOTH
def test_closed_cursor_uses_remaining_slice(tmp_path, kind, monkeypatch):
    _, repo, service, job = _history_case(tmp_path, kind, 3000)
    claim = _running(repo, service, job)
    repo.finish_run(*claim, SchedulerRunFinish(status="done", now=953))
    observed = []
    page = WakePlanningCursor.page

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
    from agent_py_agent.agent.agent_core import runtime_mixin, tool_call_runtime, tool_runtime_ledger
    from agent_py_agent.agent.assets.descriptor import RuntimeSummary
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.agent.workflows import run_summary_index
    from agent_py_agent.tests.test_hist_index import _append_history
    from agent_py_agent.tests.test_scheduler_pre_script_lane import _consume, _create

    job = _create(monitor, output=False)
    _append_history(monitor.repo, job, n)
    for _ in range(64):
        if monitor.repo.maintain_history_index()["complete"]:
            break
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

        def counted(*args, **kwargs):
            calls.append(name)
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, counted)

    observe(run_summary_index.RunSummaryIndex, "connection")
    observe(runtime_mixin, "_turn_skill_snapshot")
    for module in (tool_call_runtime, tool_runtime_ledger):
        observe(module, "write_boundary_with_runtime_ledger")
    first = job["next_run_at"]
    counts = []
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


@BOTH
@pytest.mark.parametrize("n", (300, 3000))
def test_one_path_batch_per_launch(tmp_path, kind, monkeypatch, n):
    from agent_py_agent.agent.agent_core.self_map_bootstrap import _script_runtime_options
    from agent_py_agent.agent.tooling import registry_workspace, write_boundary
    from agent_py_agent.agent.workflows import script_runner

    agent, _, _, _ = _history_case(tmp_path, kind, n)
    home, owner = agent.home_paths.root, agent.home_paths.owner_home_dir
    work = owner / "reports"
    work.mkdir()
    paths = tuple(work / str(i) for i in range(60))
    calls = []
    resolve = script_runner.resolve_protection_paths

    def count(group):
        calls.append(len(group))
        return resolve(group)

    monkeypatch.setattr(script_runner, "resolve_protection_paths", count)
    probes = []
    real = registry_workspace.real_path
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
    runner = script_runner.ScriptRunner(owner, **options)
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
