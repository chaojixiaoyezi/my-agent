"""在一倍、十倍历史上核对调度每轮实际读取的位置和外部写入。"""
from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation import task_history
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.tests.test_scheduler_pre_script_lane import monitor as monitor

OWNERS = ("local/main", "providers/feishu/users/ou_monitor")


@pytest.mark.parametrize("owner", OWNERS)
def test_recent_window_checks_once_per_new_task(tmp_path, monkeypatch, owner):
    reads = []
    original = task_history._read

    def read(root, parts, *, once_per_step=False):
        reads.append(parts[0])
        return original(root, parts, once_per_step=once_per_step)

    counts = []
    for n in (1000, 10000):
        ids = tuple(f"old-{i}" for i in range(n))
        path = tmp_path / owner / "conversations/threads" / f"chat-{n}.json"
        thread = ConversationThread(path.stem, owner, task_ids=ids)
        task_history.initialize(path, thread)
        current = replace(thread, task_history_version=1, task_ids=ids[-128:])
        passes = []
        with monkeypatch.context() as patch:
            patch.setattr(task_history, "_read", read)
            for _ in range(2):
                reads.clear()
                recent, version = task_history.add_and_recent(path, current, "now", None)
                assert version == 1 and recent == (*ids[-127:], "now")
                current = replace(current, task_ids=recent)
                passes.append((reads.count("members"), len(reads)))
        counts.append(passes)
        # 清理标记已写，线程窗口还没改。另一个写者又在发表新成员后中断。
        task_history.remove(path, current, ids[-2])
        assert ids[-2] in current.task_ids
        task_history.add(path, current, "interrupted")
        recent, _ = task_history.add_and_recent(path, current, "last", None)
        assert recent == task_history.recent(path, current)
        assert ids[-2] not in recent and recent[-3:] == ("now", "interrupted", "last")
        assert task_history.selected_members(path, current, (ids[-2], "last")) == ("last",)
    assert counts == [[(128, 131), (1, 4)]] * 2


@pytest.mark.parametrize("kind", ("main", "user"))
def test_retention_interrupted_before_window_write(tmp_path, kind, monkeypatch):
    from agent_py_agent.agent.common.json_io import write_private_json_file_atomic_unlocked
    from agent_py_agent.agent.conversation.models import ThreadTaskLink
    from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
    from agent_py_agent.agent.gateway_parts.status_projection import status_display_facts
    from agent_py_agent.tests.test_m1_post_storm_quiet import _owner

    agent, _, _, tid = _owner(tmp_path, kind)
    store = agent.conversation_store
    scope = GatewayControlScope(agent.config.my_agent_owner_id, "tui" if kind == "main" else "feishu", "quiet")
    path = store.storage.thread_path(tid)
    keys = tuple(f"old-{i}" for i in range(1000))
    removed = keys[-2]
    for task_id in keys:
        link = ThreadTaskLink(tid, task_id, "定时巡检", status="completed")
        write_private_json_file_atomic_unlocked(store.storage.task_path(task_id), link.to_dict())

    def seed(thread):
        task_history.initialize(path, replace(thread, task_ids=keys))
        return replace(thread, task_history_version=1, task_ids=keys[-128:])

    thread = store.threads.update_atomic(tid, seed)
    before = status_display_facts(agent, thread, scope=scope)
    assert store.tasks.contains_task(tid, removed)
    store.storage.task_path(removed).unlink()
    remove = task_history.remove

    def interrupted(*args):
        remove(*args)
        raise InterruptedError("成员删除已发表")

    with monkeypatch.context() as patch, pytest.raises(InterruptedError, match="成员删除已发表"):
        patch.setattr(task_history, "remove", interrupted)
        store.tasks._prune_ghost_task_ids(tid, {removed})
    stale = store.threads.require(tid)
    assert removed in stale.task_ids and removed not in stale.active_task_ids
    assert not store.tasks.contains_task(tid, removed)
    assert store.tasks.task_ids_page(tid, cursor=872)[0] == (*keys[-128:-2], keys[-1])
    links, errors = store.tasks.list_report(tid)
    assert not errors and tuple(link.task_id for link in links) == (*keys[:-2], keys[-1])
    assert store.tasks.active_report(tid) == ([], [])
    facts = status_display_facts(agent, stale, scope=scope)
    assert facts == before
    if kind == "user":
        assert all(facts["im_task_status"][key] == 0 for key in ("queued", "running", "waiting_input"))
    else:
        assert facts["im_task_status"] == {}
    store.tasks.bind({"thread_id": tid, "task_id": "next", "goal": "下一轮", "status": "active"})
    fixed = store.threads.require(tid)
    assert fixed.task_ids == (*keys[-127:-2], keys[-1], "next")
    assert fixed.active_task_ids == ("next",)
    assert not store.tasks.contains_task(tid, removed)


def _history_case(root, kind, count):
    from agent_py_agent.tests.test_hist_index import _append_history
    from agent_py_agent.tests.test_m1_post_storm_quiet import _owner
    from agent_py_agent.tests.test_scheduler_service import _create

    agent, repo, service, tid = _owner(root, kind)
    job = _create(repo, tid, name="巡检")
    _append_history(repo, job, count)
    for _ in range(64):
        if repo.maintain_history_index()["complete"]:
            break
    else:
        pytest.fail("未完成历史回填")
    return agent, repo, service, job


def _other_writer(repo):
    from agent_py_agent.agent.scheduler.repository import SchedulerRepository

    return SchedulerRepository(repo.root, owner_provider=repo.owner["provider"],
                               owner_kind=repo.owner["kind"], owner_id=repo.owner["id"])


@pytest.mark.parametrize("kind", ("main", "user"))
def test_current_ledger_and_execution_identity(tmp_path, kind, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.common.step_looks import one_step
    from agent_py_agent.agent.scheduler.execution import execution_run
    from agent_py_agent.tests.test_hist_index import _calls

    counts = []
    for n in (300, 3000):
        root = tmp_path / str(n)
        agent, repo, _, job = _history_case(root, kind, n)
        other = _other_writer(repo)
        run = repo.reserve_manual_run(job["job_id"], now=940)
        rid = run["run_id"]
        claim = repo.claim_run(rid, now=run["dispatch_after"], lease_seconds=120)
        cid = claim["claim_id"]
        repo.mark_run_running(rid, cid, now=990)
        request = SimpleNamespace(thread_id=job["thread_id"], task_id=rid)
        clock_reads = []
        lookup = repo._claim_clock.apply_renewals

        def observe(rows):
            clock_reads.append(1)
            return lookup(rows)

        with monkeypatch.context() as patch, one_step():
            patch.setattr(repo._claim_clock, "apply_renewals", observe)
            with _calls(root) as files:
                assert execution_run(agent, request)["claim_id"] == cid
                assert repo.get_job(job["job_id"])["name"] == job["name"]
            counts.append((len(clock_reads), sum(files.values())))
            assert other.heartbeat_run(rid, cid, lease_seconds=180, now=995)
            assert repo.get_active_run(rid)["claim_expires_at"] == 1175
            other.cancel_job_runs(job["job_id"], expected_version=other.get_job(job["job_id"])["version"])
            assert execution_run(agent, request)["cancel_requested_at"]
        assert repo._claim_store_generation() == other._claim_store_generation()
        moved = repo.store_path.with_suffix(".saved")
        repo.store_path.rename(moved)
        repo.store_path.symlink_to(moved)
        assert repo._claim_store_generation() is None
    assert counts[0] == counts[1] and counts[0][0] == 0 and counts[0][1] <= 35, counts


def _due_group(root, kind, count):
    from agent_py_agent.tests.test_scheduler_service import _create

    agent, repo, service, first = _history_case(root, kind, count)
    for i in range(4):
        _create(repo, first["thread_id"], name=f"检查-{i}")
    assert len(service.enqueue_ready_runs(now=1010)) == 5
    signals = agent.conversation_store.wakes.pending()
    assert len(signals) == 5
    return repo, service, signals


@pytest.mark.parametrize("kind", ("main", "user"))
def test_one_lookup_per_recovery_page(tmp_path, kind, monkeypatch):
    import time
    from contextlib import contextmanager

    counts = []
    for n in (300, 3000):
        repo, service, signals = _due_group(tmp_path / str(n), kind, n)
        clock = repo._claim_clock
        opening = clock._connection
        sql = []

        @contextmanager
        def trace(**options):
            with opening(**options) as conn:
                conn.set_trace_callback(sql.append)
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)

        with monkeypatch.context() as patch:
            patch.setattr(clock, "_connection", trace)
            claims = [service.claim_wake(signal, now=1011, lease_seconds=60).claim for signal in signals]
            original = {claim.run_id: claim.run for claim in claims}
            ids = {claim.run_id: claim.claim_id for claim in claims}
            writes = sum("SELECT source FROM claim_clock_state" in q for q in sql)
            other = _other_writer(repo)
            for key, cid in ids.items():
                assert other.heartbeat_run(key, cid, lease_seconds=180, now=1012)
            sql.clear()
            rows = clock.apply_selected_renewals(original, ids, deadline=time.monotonic() + 1)
            assert {row["claim_expires_at"] for row in rows.values()} == {1192}
            counts.append((writes, sum("renewed" in q for q in sql)))
            first, second = claims[:2]
            adjusted = {**original, first.run_id: {**first.run, "claim_id": second.claim_id}}
            rows = clock.apply_selected_renewals(adjusted, {**ids, first.run_id: second.claim_id},
                                                 deadline=time.monotonic() + 1)
            assert rows[first.run_id]["claim_expires_at"] == 1071
            assert rows[second.run_id]["claim_expires_at"] == 1192
    assert counts == [(5, 1), (5, 1)], counts


@pytest.mark.parametrize("kind", ("main", "user"))
def test_process_exit_leaves_other_due_rounds_queued(tmp_path, kind):
    import json
    import subprocess
    import sys

    repo, _, signals = _due_group(tmp_path, kind, 3000)
    rows = {s.root_task_id: s.wake_signal_id for s in signals}
    # 第一个消费者刚开工就退出。其余四轮还未交给执行者，不能带走它们的领取。
    script = """
import json, os, sys
from pathlib import Path
from agent_py_agent.agent.scheduler.repository import SchedulerRepository

owner, first, wake = json.loads(sys.argv[2])
repo = SchedulerRepository(Path(sys.argv[1]), owner_provider=owner["provider"], owner_kind=owner["kind"],
                           owner_id=owner["id"])
claim = repo.claim_run(first, now=1011, lease_seconds=60, wake_signal_id=wake)
repo.mark_run_running(first, claim["claim_id"], now=1012)
os._exit(0)
"""
    first = signals[0]
    request = json.dumps([repo.owner, first.root_task_id, first.wake_signal_id])
    subprocess.run([sys.executable, "-c", script, str(repo.root), request], check=True, timeout=60)
    for i, (key, wake) in enumerate(rows.items()):
        old = repo.get_active_run(key)
        if not i:
            assert old["claim_epoch"] == 1 and old["status"] == "running"
            assert repo.claim_run(key, now=1013, lease_seconds=60, wake_signal_id=wake) is None
            continue
        assert old["claim_epoch"] == 0 and old["status"] == "queued" and not old["claim_id"]
        current = repo.claim_run(key, now=1013, lease_seconds=60, wake_signal_id=wake)
        assert current["claim_epoch"] == 1
        assert repo.claim_run(key, now=1014, lease_seconds=60, wake_signal_id=wake) is None


@pytest.mark.parametrize("kind", ("main", "user"))
def test_planner_sees_only_free_lanes(tmp_path, kind, monkeypatch):
    import time

    from agent_py_agent.agent.common.step_looks import one_step
    from agent_py_agent.agent.conversation import runtime
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.cli import gateway_loops as loops
    from agent_py_agent.tests.test_scheduler_pickup_lag import _background_scheduler
    from agent_py_agent.tests.test_scheduler_service import _create

    counts = []
    for n in (300, 3000):
        with kept_files.writable_process_scope(True):
            agent, repo, service, job = _history_case(tmp_path / str(n), kind, n)
            scheduler = _background_scheduler(agent)
            store = service.conversation_store
            other = store.threads.get_or_create({
                "channel": "tui" if kind == "main" else "feishu", "channel_conversation_id": "other",
                "canonical_user_id": agent.config.my_agent_owner_id, "channel_user_id": agent.config.my_agent_owner_id,
                "owner_id": agent.home_paths.owner_id, "owner_home": str(agent.home_paths.owner_home_dir),
            })
            _create(repo, other.thread_id, name="另一个会话")
            # 每个任务排在自己的会话里。
            service.enqueue_ready_runs(now=1010)
            lanes = {run["job_id"] == job["job_id"]: run["thread_id"] for run in repo.queued_runs(now=1010)}
            assert len(lanes) == len(set(lanes.values())) == 2
            supervisor = object.__new__(loops._BackgroundMainSupervisor)
            supervisor._base_agent = agent
            supervisor._lane_retry = loops.BackgroundLaneRetry()
            key = ("test", kind, n)
            supervisor._leftovers_checked = {key: scheduler}
            checks, signatures, queries = [], [], []
            waiting, signing, opening = runtime._wake_waits_this_tick, supervisor._owner_planner_signature, kept_files.read_leaf

            def observe(scheduler, signal, current):
                checks.append(signal.thread_id)
                return waiting(scheduler, signal, current)

            def signature(scheduler):
                signatures.append(1)
                return signing(scheduler)

            def read(root, scope):
                queries.append(scope)
                return opening(root, scope)

            try:
                # 直接调用和嵌套规划都只排除这一次指定的会话，无需先建立文件观察作用域。
                assert scheduler.ready_thread_ids(
                    now=1010, limit=4, active_threads={lanes[True]},
                ) == (lanes[False],)
                assert set(scheduler.ready_thread_ids(now=1010, limit=4)) == {lanes[True], lanes[False]}
                with monkeypatch.context() as patch, one_step():
                    patch.setattr(runtime, "_wake_waits_this_tick", observe)
                    patch.setattr(supervisor, "_owner_planner_signature", signature)
                    now = time.monotonic()
                    ready = supervisor._plan_owner_threads(
                        key, scheduler, 4, active_threads={lanes[True]}, active_agents=set(),
                        planned_at=1010, planned_mono=now, deadline=now + 2,
                    )
                    assert ready == [lanes[False]]
                with monkeypatch.context() as patch, one_step():
                    patch.setattr(kept_files, "read_leaf", read)
                    current = store.wakes.planning_revision()
                    assert current == store.wakes.planning_revision()
                    counts.append((len(signatures), checks.count(lanes[True]), len(queries)))
                    store.wakes.mark_handled(store.wakes.pending(thread_id=lanes[False])[0].wake_signal_id, now=1012)
                    assert store.wakes.planning_revision() != current
                with one_step():
                    assert scheduler.ready_thread_ids(now=1013, limit=4, deadline=time.monotonic() + 1) == (lanes[True],)
                    assert supervisor._owner_plan_backoff_state(key, scheduler, active=False)[2] is not None
            finally:
                supervisor._drop_owner_planner_scope(key)
    assert all(a == b == 0 and c <= 1 for a, b, c in counts), counts


@pytest.mark.parametrize("kind", ("main", "user"))
def test_own_close_advances_existing_history_proof(tmp_path, kind, monkeypatch):
    import time

    from agent_py_agent.agent.scheduler import repository

    counts = []
    for n in (300, 3000):
        _, repo, _, job = _history_case(tmp_path / str(n), kind, n)
        run = repo.reserve_manual_run(job["job_id"], now=940)
        key = run["run_id"]
        cid = repo.claim_run(key, now=run["dispatch_after"], lease_seconds=120)["claim_id"]
        repo.mark_run_running(key, cid, now=990)
        index = repo._history_index
        advance = repo._advance_history_index_slice
        assert advance(deadline=time.monotonic() + 2)["complete"]
        before = repo._history_maintenance_complete
        assert before is not None
        probes = []
        maintain = index.maintain

        def count(**options):
            probes.append(1)
            return maintain(**options)

        with monkeypatch.context() as patch:
            patch.setattr(index, "maintain", count)
            repo.finish_run(key, cid, repository.SchedulerRunFinish(status="done", now=991))
            assert advance(deadline=time.monotonic() + 2)["complete"]
            counts.append(len(probes))
            assert repo._history_maintenance_complete[0] == index.maintenance_stamp() != before[0]
            other = _other_writer(repo)
            row = repository._reserved_run(job, trigger="due", scheduled_for=400, dispatch_after=400, now=400)
            terminal = repository._terminal_run_payload(row, repository.SchedulerRunFinish(status="done", now=406), now=406)
            other._history_index.append([terminal])
            assert advance(deadline=time.monotonic() + 2)["complete"]
            assert len(probes) == counts[-1] + 1
            assert index.membership(frozenset([key, row["run_id"]])) == (frozenset([key, row["run_id"]]), True)
    assert counts == [0, 0], counts


@pytest.mark.parametrize("kind", ("main", "user"))
def test_recovery_follows_own_claim_and_not_foreign_changes(tmp_path, kind, monkeypatch):
    import time

    from agent_py_agent.agent.scheduler import repository
    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage, SchedulerTickProgress
    from agent_py_agent.tests.test_hist_index import _calls

    counts = []
    for n in (300, 3000):
        root = tmp_path / str(n)
        _, repo, _, job = _history_case(root, kind, n)
        run = repo.reserve_manual_run(job["job_id"], now=940)
        key = run["run_id"]
        assert repo._advance_history_index_slice(deadline=time.monotonic() + 2)["complete"]
        sources, lookups = [], []
        active_source, locate = repo._tick_store_source, repo._history_terminal_runs

        def source(*, asset_lock=True):
            sources.append(1)
            return active_source(asset_lock=asset_lock)

        def lookup(store, **options):
            lookups.append(1)
            return locate(store, **options)

        def recover(now):
            deadline = time.monotonic() + 2
            with repository.scheduler_tick_deadline(deadline):
                page = SchedulerTickPage(deadline, 16)
                page.discovery = active_source(asset_lock=False)
                return repo.recover_interrupted_executions(now=now, page=page)

        assert not recover(941)
        assert key in repo._recovery_history_absent[1]
        claim = repo.claim_run(key, now=run["dispatch_after"], lease_seconds=120)
        repo.mark_run_running(key, claim["claim_id"], now=990)
        with monkeypatch.context() as patch:
            patch.setattr(repo, "_tick_store_source", source)
            patch.setattr(repo, "_history_terminal_runs", lookup)
            assert not recover(991)
            progress = SchedulerTickProgress()
            with _calls(root) as files:
                assert not progress._has_pending_asset_batch(repo)
            counts.append((len(sources), len(lookups), sum(files.values())))
            other = _other_writer(repo)
            terminal = repository._terminal_run_payload(claim, repository.SchedulerRunFinish(status="done", now=992), now=992)
            other._history_index.append([terminal])
            assert recover(993) == [key]
            assert repo.get_active_run(key) is None
    assert counts == [(0, 0, 1), (0, 0, 1)], counts


@pytest.mark.parametrize("kind", ("main", "user"))
def test_one_history_check_per_recovery_page(tmp_path, kind, monkeypatch):
    import time
    from pathlib import Path

    from agent_py_agent.agent.common.step_looks import one_step
    from agent_py_agent.agent.scheduler import repository
    from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage

    counts = []
    for n in (300, 3000):
        repo, service, signals = _due_group(tmp_path / str(n), kind, n)
        claims = [service.claim_wake(signal, now=1011, lease_seconds=60).claim for signal in signals]
        index = repo._history_index
        deadline = time.monotonic() + 5

        def recover():
            with repository.scheduler_tick_deadline(deadline):
                return repo.recover_interrupted_executions(now=1013, page=SchedulerTickPage(deadline, 16))

        assert repo._advance_history_index_slice(deadline=deadline)["complete"]
        assert not recover()
        assert repo._recovery_history_absent[1].issuperset(c.run_id for c in claims)
        stat, lstat, visits = Path.stat, Path.lstat, []

        def observe(path, *, follow_symlinks=True):
            if follow_symlinks and (path == index.source or path.name.startswith(index.path.name)):
                visits.append(path.name)
            return stat(path, follow_symlinks=follow_symlinks)

        def inspect(path):
            if path == index.source or path.name.startswith(index.path.name):
                visits.append(path.name)
            return lstat(path)

        with monkeypatch.context() as patch, one_step():
            patch.setattr(Path, "stat", observe)
            patch.setattr(Path, "lstat", inspect)
            assert not recover()
            assert repo._advance_history_index_slice(deadline=deadline)["complete"]
            counts.append((visits.count(index.source.name), len(visits) - visits.count(index.source.name)))
        other = _other_writer(repo)
        last = claims[-1]
        terminal = repository._terminal_run_payload(
            last.run, repository.SchedulerRunFinish(status="done", now=1012), now=1012,
        )
        other._history_index.append([terminal])
        with one_step():
            assert recover() == [last.run_id]
            assert repo.get_active_run(last.run_id) is None
    assert counts == [(4, 3), (4, 3)], counts


@pytest.mark.parametrize("kind", ("main", "user"))
def test_planner_accepts_fresh_terminal_only_while_unchanged(tmp_path, kind, monkeypatch):
    import time

    from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish
    from agent_py_agent.tests.test_scheduler_service import _create

    counts = []
    for n in (300, 3000):
        _, repo, service, job = _history_case(tmp_path / str(n), kind, n)
        run = repo.reserve_manual_run(job["job_id"], now=940)
        key = run["run_id"]
        claim = repo.claim_run(key, now=run["dispatch_after"], lease_seconds=120)
        repo.mark_run_running(key, claim["claim_id"], now=951)
        for _ in range(64):
            assert not service.prepare_tick_slice(now=952, deadline=time.monotonic() + 1, limit=16, direct_history=True)
            future = service.round_supervision.future
            if future is not None:
                future.result(timeout=10)
            elif not service.tick_slice_pending() and repo._history_maintenance_complete:
                break
        else:
            pytest.fail("未完成初次核验")
        assert not service.tick_slice_idle(now=952)
        repo.finish_run(key, claim["claim_id"], SchedulerRunFinish(status="done", now=953))
        planner = service._tick_progress
        scans = []
        original = planner.run

        def count(*args, **options):
            scans.append(1)
            return original(*args, **options)

        with monkeypatch.context() as patch:
            patch.setattr(planner, "run", count)
            assert not service.prepare_tick_slice(now=954, deadline=time.monotonic() + 1, limit=16, direct_history=True)
            counts.append(len(scans))
        assert not service.tick_slice_idle(now=1000)
        other = _other_writer(repo)
        _create(other, job["thread_id"], name="并发新计划")
        assert not service.tick_slice_idle(now=955)
    assert counts == [0, 0], counts


@pytest.mark.parametrize("n", (300, 3000))
def test_monitor_rechecks_after_tool(monitor, n, monkeypatch, tmp_path):
    import threading

    from agent_py_agent.agent.agent_core import _tool_loop_service, tool_call_runtime
    from agent_py_agent.agent.common import step_looks
    from agent_py_agent.agent.runtime_db import recovery_guard
    from agent_py_agent.agent.scheduler import execution
    from agent_py_agent.agent.workflows import ScriptRunner
    from agent_py_agent.tests.test_hist_index import _append_history
    from agent_py_agent.tests.test_scheduler_pre_script_lane import _consume, _create

    case = monitor
    job = _create(case, output=False)
    _append_history(case.repo, job, n)
    for _ in range(64):
        if case.repo.maintain_history_index()["complete"]:
            break
    else:
        pytest.fail("未完成脚本运行前的索引回填")
    seen, checks = [], []
    original = recovery_guard._look_at_database
    tool, verify = tool_call_runtime.execute_traced_tool_call, ScriptRunner.run_script
    prepare, record = execution._pre_script_host_call, _tool_loop_service._record_tool_call
    change = tmp_path / "changed"

    def glance(path):
        if threading.current_thread().name.startswith("monitor") and not checks:
            seen.append(path.name)
        return original(path)

    def before(*args, **kwargs):
        assert step_looks.entry(change) is None
        return prepare(*args, **kwargs)

    def invoke(request, *, scheduled_script):
        checks.append(("tool", step_looks.in_step()))
        change.write_text("updated")
        return tool(request, scheduled_script=scheduled_script)

    def launch(*args, **kwargs):
        checks.append(("launch", step_looks.entry(change) is not None))
        return verify(*args, **kwargs)

    def after(*args, **kwargs):
        checks.append(("return", step_looks.entry(change) is not None))
        return record(*args, **kwargs)

    monkeypatch.setattr(recovery_guard, "_look_at_database", glance)
    monkeypatch.setattr(execution, "_pre_script_host_call", before)
    monkeypatch.setattr(tool_call_runtime, "execute_traced_tool_call", invoke)
    monkeypatch.setattr(ScriptRunner, "run_script", launch)
    monkeypatch.setattr(_tool_loop_service, "_record_tool_call", after)
    key = _consume(case, job, job["next_run_at"])
    assert checks == [("tool", False), ("launch", True), ("return", True)], checks
    assert case.repo.history(job_id=job["job_id"], limit=1)[0][0]["run_id"] == key
    # 物理开库前必须重新核验，不得为了计数沿用过期的文件身份。
    assert 0 < seen.count("runtime.db") <= 8, seen
