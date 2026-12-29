"""同样的日常工作在两档存量下计次。改动由下一拍实际读回。"""

import hashlib
import json
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep as sweep
from agent_py_agent.agent.agent_core.orchestration.dispatch import orphan_revive_ledger as ledger
from agent_py_agent.agent.capability import skill_learning
from agent_py_agent.agent.capability import skill_learning_store as learn
from agent_py_agent.agent.common import settled_files, step_looks
from agent_py_agent.agent.io.sqlite_lease import SQLiteConnectionLease, SQLiteLeaseExpiredError
from agent_py_agent.agent.local_storage import event_segment_proofs, maintenance
from agent_py_agent.agent.memory_store import candidate_node_maintenance as marks
from agent_py_agent.agent.memory_store import lessons
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.observability import task_call_retention as pack
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.settings import model_profiles
from agent_py_agent.agent.user_space import home_index_rebuild as rebuild
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests import test_hist_index as history
from agent_py_agent.tests import test_hist_quiet as quiet
from agent_py_agent.tests import test_s2_1_event_segment_proofs as segments
from agent_py_agent.tests import test_stage12_task_call_packing as calls
from agent_py_agent.tests import test_subagent_provider_429_resilience as provider
from agent_py_agent.tests.test_m1_post_storm_quiet import BOTH, _owner
from agent_py_agent.tests.test_next_idle_events import _event_store
from agent_py_agent.tests.test_rf_w2_provider_supply_redispatch import _attempt, _fake_start

pytestmark = BOTH


@pytest.fixture(params=(1, 10))
def scale(request, monkeypatch):
    monkeypatch.setattr(settled_files, "cache_entry_trustworthy", lambda ns: True)
    return request.param


def _supply(tmp_path, kind, parent):
    agent, *_ = _owner(tmp_path, kind)
    with patch.object(provider, "SimpleAgent", return_value=agent):
        result = provider._scoped_failed_run(
            tmp_path, channel="tui" if kind == "main" else "feishu", parent_status=parent, limit=6)
    assert Path(result[1].workspace).is_relative_to(agent.home_paths.owner_home_dir)
    return result


@pytest.mark.parametrize("case", ["reopen", "refresh", None, "unavailable", True])
def test_review(tmp_path, kind, case, monkeypatch):
    from agent_py_agent.agent.conversation.killed_turns import _reopen_if_unanswered
    from agent_py_agent.agent.conversation.models import WakeSignal

    shell, manager, store, thread, task = _supply(tmp_path, kind, "completed" if case == "reopen" else "cancelled")
    monkeypatch.setattr(model_profiles, "model_catalog_generation", lambda _: "same")
    starts = []
    bg, start = _fake_start(manager, starts)
    monkeypatch.setattr(bg, "auto_start_tasks", start)
    def end(value):
        return manager.mutate(task.id, lambda row: setattr(row, "ended_at", value))
    end(time.time()-86401 if case in ("reopen", "refresh") else case)
    decide = sweep.conversation_lifecycle_decisions
    def change(agent, tasks):
        decisions = decide(agent, tasks)
        end(time.time()-3600)
        return decisions
    if case == "refresh":
        monkeypatch.setattr(sweep, "conversation_lifecycle_decisions", change)
    run = sweep.redispatch_provider_supply_failures
    run(shell)
    assert not starts
    if case == "reopen":
        parent = task.attributes["conversation_task_id"]
        link = next(t for t in store.tasks.list(thread.thread_id) if t.task_id == parent)
        wake = WakeSignal("wake", thread.thread_id, reason="subagent_runner_finished")
        assert _reopen_if_unanswered(shell, {"attempt_id": "a", "started_at": 1}, link, [wake])
        run(shell)
        assert starts == [[task.id]]
    else:
        assert [row.id for row in manager.persistence.supply_failures_report().runs] == [task.id]
    monkeypatch.setattr(sweep, "conversation_lifecycle_decisions", decide)
    if case == "reopen":
        store.tasks.update_status(dict(task_id=parent, status="cancelled", expected_status="active"))
    end(time.time()-86401)
    run(shell)
    assert not manager.persistence.supply_failures_report().runs


@pytest.mark.parametrize("age", [pytest.param(3600, id="one-hour"), pytest.param(86400, id="exactly-one-day")])
def test_closed_supply(tmp_path, kind, scale, age, monkeypatch):
    agent, manager, store, _, task = _supply(tmp_path, kind, "cancelled")
    task = manager.mutate(task.id, lambda row: setattr(row, "ended_at", time.time()))
    monkeypatch.setattr(model_profiles, "model_catalog_generation", lambda _: "same")
    starts, parent = [], task.attributes["conversation_task_id"]
    bg, start = _fake_start(manager, starts)
    monkeypatch.setattr(bg, "auto_start_tasks", start)
    # 与历史库夹具相同，批量发布旧运行，保持它们指向同一位已关父任务。
    locator = (manager.workspace / task.id / "task.json").read_text()
    source = Path(json.loads(locator)["canonical_state_ref"])
    body, index = source.read_text(), manager.persistence.run_index
    with index.connect(write=True) as db:
        for i in range(126 * scale - 1):
            key = f"subagent-old-{i}"
            target = Path(str(source).replace(task.id, key))
            target.parent.mkdir(parents=True)
            target.write_text(body.replace(task.id, key).replace("parent-" + key, parent))
            folder = manager.workspace / key
            folder.mkdir()
            (folder / "task.json").write_text(locator.replace(task.id, key))
            index._write_projection(db, index._prepare_projection(replace(task, id=key, root_id=key)), watch=False)
    report, run = manager.persistence.supply_failures_report, sweep.redispatch_provider_supply_failures
    assert len(report().runs) == 126 * scale
    # 父任务虽已关闭，最近一天内结束的运行仍可能补报结果。
    now = task.ended_at + age
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
    assert not run(agent)["provider_supply_waiting"]
    assert len(report().runs) == 126 * scale and not starts
    now = task.ended_at + 86401
    assert not run(agent)["provider_supply_waiting"]
    with patch.object(manager.persistence, "list_runs_by_ids_report", wraps=manager.persistence.list_runs_by_ids_report) as load:
        assert not run(agent)["provider_supply_waiting"]
    cost = sum(len(call.args[0]) for call in load.call_args_list)
    print(kind, scale, "重复读取失败", cost, flush=True)
    assert cost == 0 and not starts and not report().runs
    assert store.tasks.update_status(dict(task_id=parent, status="active", expected_status="cancelled"))
    _attempt(manager, task.id, 2)
    assert run(agent)["provider_supply_redispatched"] == 1
    assert run(agent)["provider_supply_revive_skipped"] == {"backoff": 1}
    monkeypatch.setattr(ledger, "time", SimpleNamespace(time=lambda: time.time() + ledger.ORPHAN_REVIVE_BACKOFF_MAX_SECONDS))
    assert run(agent)["provider_supply_redispatched"] == 1 and starts == [[task.id], [task.id]]


def test_finished_learning(tmp_path, kind, scale):
    home = history._home(tmp_path, kind).owner_home_dir
    store = learn.SkillLearningStore(home / "data/skill_learning", home / "skills")
    with store.state_lock():
        for i in range(142 * scale):
            cid = f"candidate-{i}"
            digest = hashlib.sha256(cid.encode()).hexdigest()
            key = learn.lesson_candidate_version_ref(cid, digest)[:16]
            request = dict(schema_version=learn.REQUEST_SCHEMA_VERSION, request_key=key, source="subagent_lesson",
                           candidate_id=cid, candidate_content_hash=digest)
            store._record_lesson_completion_locked(request, learn.SkillLearningEvent("skipped", request_key=key).to_record())
            if i < 10 * scale:
                folder = "requests" if i < learn.MAX_PENDING_REQUESTS else "requests_overflow"
                store._write_request_locked(folder, f"{1700000000000+i}-{key}.json", request)
    store.pending_requests(refill=True)
    with patch.object(store, "inspect_request", wraps=store.inspect_request) as read:
        queue = store.pending_requests(refill=True, include_overflow=True)
    print(kind, scale, "完成后重读", read.call_count)
    assert read.call_count == 0 and not queue and not store.has_requests()
    assert store.lesson_completion(request)["event"] == "skipped"
    assert store.enqueue(dict(schema_version=learn.REQUEST_SCHEMA_VERSION, request_key="0"*16)) == "queued"
    [path] = store.pending_requests(refill=True)
    assert store.read_request(path)["request_key"] == "0"*16


def test_lessons(tmp_path, kind, scale):
    owner = history._home(tmp_path, kind).owner_home_dir
    repo = lessons.LessonRepository(owner / "memory/lessons", owner / "index.json")
    for i in range(47 * scale):
        path = repo.lessons_dir / f"topic-{i:08x}.md"
        record = lessons.LessonRecord(lessons.LESSON_SCHEMA_VERSION, str(i), str(i), "s", {}, "甲",
                                      1, (), (), (), "", "", path.name)
        path.write_text(lessons._render_lesson(record))
    with patch.object(lessons, "_read_lesson", wraps=lessons._read_lesson) as again:
        assert len(repo.list()) == 47 * scale
    path.write_text(lessons._render_lesson(replace(record, content="乙")))
    assert [row.content for row in repo.list() if row.lesson_id == str(i)] == ["乙"]
    store = learn.SkillLearningStore(owner / "data/skill_learning", owner / "skills")
    host = SimpleNamespace(store=store, _auxiliary_profile=lambda: None, _call_model=lambda row: row)
    with patch.object(skill_learning, "_active_lessons_context", wraps=skill_learning._active_lessons_context) as scan:
        material = skill_learning._material(store, {}, ())
    sent = skill_learning.SkillLearningService._call_model_guarded(host, material)
    print(kind, scale, "经验二读", again.call_count, "准入前枚举", scan.call_count)
    assert not again.call_count and not scan.call_count and sent.active_lessons


def test_event_connection_identity(tmp_path, kind, scale):
    _, store = _event_store(tmp_path, kind, 177000 * scale)
    with gateway_loops.sqlite_connection_scope(True):
        with store._connection() as previous:
            assert previous.execute("SELECT MAX(seq) FROM events").fetchone()[0] == 177000 * scale
        with store._connection() as current, store._connection() as other:
            assert current is not previous and current.same_connection_as(previous)
            assert not other.same_connection_as(previous)
            with pytest.raises(SQLiteLeaseExpiredError):
                previous.same_connection_as(current)
            with pytest.raises(SQLiteLeaseExpiredError):
                previous.execute("SELECT 1")


def test_pin_source_error(tmp_path, kind, scale, monkeypatch):
    from agent_py_agent.agent.memory_store import retention_apply, retention_scan_budget
    from agent_py_agent.agent.memory_store.candidates import CandidateService
    from agent_py_agent.agent.memory_store.retention import MemoryRetentionService
    from agent_py_agent.tests.test_memory_retention_phase2 import NOW, _complete_plan, old_file

    home, _ = _event_store(tmp_path, kind, 177000 * scale)
    # 按原条目和字节上限读到损坏的候选来源，排除共享主机的墙钟抖动。
    monkeypatch.setattr(retention_scan_budget, "time", SimpleNamespace(monotonic=lambda: 0.0))
    candidates = CandidateService(home.owner_memory_candidates_jsonl)
    service = MemoryRetentionService(home_paths=home, candidates=candidates)
    evidence = old_file(home.owner_tasks_dir / "2026-10-01/sample/tmp/x", "keep")
    independent = old_file(home.owner_tmp_dir / "unrelated.tmp")
    plan = _complete_plan(service, now=NOW)
    assert plan.actions[0].category == "task_tmp"
    old_file(candidates.path, "{broken\n")
    result = retention_apply.execute_retention_plan(home=home, candidates=candidates, plan=plan, now=NOW)
    assert evidence.read_text() == "keep" and not independent.exists()
    assert [e.error_code for e in result.errors] == ["MEMORY_RETENTION_CANDIDATES_UNREADABLE"]
    assert result.scan_partial and result.actions[0].status == "not_started"


def test_pending_scratch(tmp_path, kind, scale):
    from agent_py_agent.agent.memory_store import retention_apply, retention_scan
    from agent_py_agent.agent.memory_store.candidates import CandidateService
    from agent_py_agent.agent.memory_store.retention import MemoryRetentionService
    from agent_py_agent.tests.test_memory_retention_phase2 import NOW, _complete_plan, old_file

    home, _ = _event_store(tmp_path, kind, 177000 * scale)
    candidates = CandidateService(home.owner_memory_candidates_jsonl)
    service = MemoryRetentionService(home_paths=home, candidates=candidates)
    for i in range(210 * scale):
        key = f"run-{i:06d}"
        work = home.owner_home_dir / "runs" / "2026-10-06" / key / "work"
        old_file(work / "state.json", json.dumps(dict(task_id=key, run_id=key, status="DONE",
                                                      updated_at=NOW.timestamp() - 20 * 86400)))
        old_file(work / "tmp/old.txt")
    plan = _complete_plan(service, now=NOW)
    assert not plan.errors, plan.errors
    assert len(plan.actions) == 210 * scale
    # 清理已规划，执行前引用投影被回收，重新核查须跨片。
    retention_scan.release_owner_pin_builds(home.owner_home_dir)
    execute = retention_apply.execute_retention_plan
    with patch.object(retention_apply, "_load_policy", wraps=retention_apply._load_policy) as read:
        result = execute(home=home, candidates=candidates, plan=plan, now=NOW)
    print(kind, scale, "引用未完时策略读取", read.call_count, flush=True)
    assert read.call_count == 1 and result.scan_partial and not result.errors
    assert [a.status for a in result.actions] == ["not_started"]
    resumed = service.plan(now=NOW, scan_cursor=result.scan_cursor)
    assert resumed.actions == plan.actions
    first = plan.actions[0]
    old_file(first.authority_path, json.dumps(dict(task_id=first.record_id, status="RUNNING")))
    result = execute(home=home, candidates=candidates, plan=resumed, now=NOW)
    assert result.actions[0].status == "state_changed" and (first.path / "old.txt").exists()


def test_priority_maintenance(tmp_path, kind, scale):
    from agent_py_agent.agent.user_space import owner_maintenance

    # 双向核对跨户调度，宿主和等待续办的目标必须使用不同工作区。
    base, *_ = history._owner(tmp_path, "user" if kind == "main" else "main")
    home, _ = _event_store(base.home_paths.root, kind, 177000 * scale)
    identity = quiet.owner_identity_from_owner_id(home.owner_id)
    key = (identity.provider, identity.owner_kind, identity.owner_id)
    loop = gateway_loops._GatewayOwnerMaintenanceController(SimpleNamespace(agent=base))
    loop._priority[key] = identity
    reports, now = [], time.time()
    with (patch.object(owner_maintenance, "_maintenance_due", wraps=owner_maintenance._maintenance_due) as check,
          patch.object(owner_maintenance, "_run_due_retention", wraps=owner_maintenance._run_due_retention) as run):
        loop._run_scoped_owner(identity, now, reports)
    assert reports and run.call_count == 1
    config = run.call_args.args[-1]
    print(kind, scale, "续办到期检查", check.call_count, "沿用宿主会话路径", bool(config.conversation_workspace), flush=True)
    assert check.call_count == 2 and not config.conversation_workspace
    assert base.config.conversation_workspace and run.call_args.args[0].owner_home_dir == home.owner_home_dir
    # 提示排队后留存已完成，但索引还到期。只办索引，再来同一提示就不应重办。
    marker = home.owner_data_dir / "maintenance.json"
    marker.write_text(json.dumps({"last_attempt_at": now}))
    loop._priority[key] = identity
    loop._run_scoped_owner(identity, now, reports)
    assert reports[-1].ran and reports[-1].status == "index_maintenance"
    loop._priority[key] = identity
    loop.interval = 60
    due, seen = owner_maintenance._maintenance_due, []

    def publish(path, current):
        answer = due(path, current)
        seen.append(answer)
        if not answer:
            marker.write_text(json.dumps({"last_attempt_at": now, "maintenance_partial": True}))
        return answer

    with patch.object(owner_maintenance, "_maintenance_due", publish):
        loop._run_scoped_owner(identity, now, reports)
    assert seen == [False, True] and key in loop._maintenance_rechecks
    assert loop._scheduler_history_wait() == 0.075
    assert len(reports) == 3
    assert not reports[-1].ran and reports[-1].status == "not_due"


def test_daily_events(tmp_path, kind, scale):
    count = 177000 * scale
    _, store = _event_store(tmp_path, kind, count)
    with store._connection() as db:
        db.execute("UPDATE events SET created_at=CASE WHEN seq<=512 THEN 2 ELSE 9 END WHERE seq<=512 OR seq>1024")
        db.commit()
    with (segments.event_maintenance_slice(time.monotonic()+60), gateway_loops.sqlite_connection_scope(True),
          quiet.closing(quiet.sqlite3.connect(store.db_path, isolation_level=None)) as writer,
          patch.object(SQLiteConnectionLease, "same_connection_as", autospec=True,
                       side_effect=SQLiteConnectionLease.same_connection_as) as compared,
          patch.object(maintenance, "_count_event_prefix", wraps=maintenance._count_event_prefix) as prefix):
        def idle():
            if not writer.total_changes:
                writer.execute("UPDATE events SET created_at=1 WHERE seq=1026")
            return True
        assert store.prune_events_step(before=3, age_before=2, keep_last=20000, max_delete=5000, idle=idle)["deleted_db"] == 1024
    with store._connection() as db:
        assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == count - 1024
        db.execute("UPDATE events SET created_at=1 WHERE seq=1025")
        db.commit()
    assert store.prune_events_step(before=3, age_before=2, keep_last=20000)["deleted_db"] == 2
    tail = f"e-{count:08d}"
    lines = [segments._line(f"gone-{i}", 9, padding="x"*285) for i in range(2400 * scale)]
    path = segments._seal(store, "2026-10-01.jsonl", lines + [segments._line(tail, 9)])
    with patch.object(event_segment_proofs, "_first_live_row", wraps=event_segment_proofs._first_live_row) as look:
        assert maintenance._expire_event_segments(store, 8388608)["complete"] and path.exists()
    cost = sum(len(call.args[1]) for call in look.call_args_list)
    segments._delete(store, [tail])
    assert maintenance._expire_event_segments(store, 8388608)["removed_segments"] == 1 and not path.exists()
    print(kind, scale, "过期 1026 段 1 前缀", prefix.call_count, "段内查表", cost)
    assert prefix.call_count == 2 and cost <= 2
    assert any(isinstance(c.args[1], SQLiteConnectionLease) and c.args[0] is not c.args[1]
               for c in compared.call_args_list)


def test_retire_marks(tmp_path, kind, scale):
    home = SimpleNamespace(owner_data_dir=history._home(tmp_path, kind).owner_home_dir / "data")
    path, keep = marks.workspace(home), {"a"*32}
    path.mkdir(parents=True)
    for epoch in [*keep, *(f"{i:032x}" for i in range(scale))]:
        for shard in marks.SHARDS:
            (path / f"{epoch}.{shard}.marks").touch()
    def run():
        return marks.retire_marks(home, keep, RetentionScanBudget(128, 8388608, time.monotonic()+30))
    for _ in range(2 * scale + 2):
        run()
    assert len(list(path.iterdir())) == 256
    with patch.object(marks.nofollow_fs, "list_names_beneath", wraps=marks.nofollow_fs.list_names_beneath) as scan:
        assert not any(run() for _ in range(20))
    extra = path / ("c"*32 + ".marks")
    extra.touch()
    assert not run() and not extra.exists()
    keep.clear()
    assert run() and not run() and not path.exists()
    print(kind, scale, "退役", 256*(scale+1)+1, "重列", scan.call_count)
    assert not scan.call_count


def test_index_reads(tmp_path, kind, scale):
    home, n = history._home(tmp_path, kind), 210 * scale
    active = history._seed(home, n)
    with step_looks.one_step(), patch.object(rebuild, "read_bytes_beneath", wraps=rebuild.read_bytes_beneath) as read:
        assert history._page(home, {}, limit=n*6)["complete"]
    history._state(active, "failed")
    with step_looks.one_step():
        history._round(home)
    assert [history._status(home, f"t{n}", phase) for phase in (0, 1)] == ["failed"] * 2
    print(kind, scale, "状态原件", read.call_count)
    assert read.call_count == n+1


def test_runtime(tmp_path, kind, scale):
    owner = history._home(tmp_path, kind).owner_home_dir
    owner.mkdir(parents=True)
    repo, now = RuntimeRepository(owner / "runtime.db"), time.time()
    agent = SimpleNamespace(subagents=SimpleNamespace(runtime_db=repo))
    with repo._runtime_connection() as db:
        db.executemany("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) VALUES(?,?,'created',?,?)",
                       [(str(i), str(i), now, now) for i in range(1000 * scale)])
        db.executemany("INSERT INTO agent_runs(agent_run_id,task_run_id,run_id,role,status,current_attempt_id,"
                       "current_attempt_generation,workspace_epoch,created_at,updated_at) VALUES(?,?,?,'main','created','',1,1,?,?)",
                       [(str(i), str(i), str(i), now, now) for i in range(1000 * scale)])
        db.commit()
    with patch.object(repo, "_stale_runtime_rows", wraps=repo._stale_runtime_rows) as probe:
        for _ in range(20):
            gateway_loops._cleanup_runtime_repositories([agent])
    with repo._runtime_connection() as db:
        db.execute("UPDATE agent_runs SET created_at=? WHERE CAST(agent_run_id AS INTEGER)<256", (now-7200,))
        db.commit()
    gateway_loops._cleanup_runtime_repositories([agent])
    with repo._runtime_connection() as db:
        gone = db.execute("SELECT count(*) FROM agent_runs WHERE status='cancelled'").fetchone()[0]
    print(kind, scale, "运行页", probe.call_count, "结清", gone)
    assert gone == 256 and not probe.call_count


def test_pack(tmp_path, kind, scale):
    home, n = history._home(tmp_path, kind), 50 * scale
    folder = home.owner_home_dir.joinpath(*pack._LEGACY)
    folder.mkdir(parents=True)
    for i in range(n):
        calls.old_task(folder, home.owner_id, f"job-{i}", i)
    def finish():
        total = 0
        for _ in range(500):
            result = pack.compact_legacy_task_calls_slice(home.owner_home_dir, max_entries=128, max_ms=3000, now=calls.START)
            assert not result["errors"] and result["scanned"] <= 128
            total += result["packed"]
            if result["complete"]:
                return total
    assert finish() == 2*n
    with patch.object(pack, "_pack_db", wraps=pack._pack_db) as opened:
        assert finish() == 0
    calls.old_task(folder, home.owner_id, "next", n)
    assert finish() == 2
    assert calls.sweep(home.owner_home_dir, now=calls.START+calls.WEEK+1)["unlinked"] == 2*n+2
    print(kind, scale, "封段开库", opened.call_count, "删除", 2*n+2)
    assert opened.call_count <= 2*n//128+4


@pytest.mark.parametrize("invalid", [False, True])
def test_pack_progress(tmp_path, kind, invalid, monkeypatch):
    from contextlib import contextmanager

    home = history._home(tmp_path, kind)
    root = home.owner_home_dir
    folder = root.joinpath(*pack._LEGACY)
    folder.mkdir(parents=True)
    for i in range(512):
        calls.old_task(folder, home.owner_id, f"job-{i}", i)
    original, clock = pack._pack_db, [time.monotonic()]
    with original(root, write=True) as db:
        if invalid:
            resume = json.dumps(dict(file=dict(name="typo"), directory_done=False, scan={}))
            db.execute("INSERT OR REPLACE INTO progress VALUES ('legacy',?)", (resume,))

    @contextmanager
    def slow(*args, **kwargs):
        with original(*args, **kwargs) as opened:
            clock[0] += 0.080
            yield opened

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    with patch.object(pack, "_pack_db", slow):
        rows = [pack._compact_legacy_slice(root, now=calls.START) for _ in range(3)]
    if invalid:
        assert rows.pop(0)["errors"][0]["reason"] == "TASK_PACK_INVALID_ORIGINAL_PATH"
    assert all(r["packed"] == r["scanned"] == 1 for r in rows), rows
    with original(root, write=True) as db:
        db.execute("DELETE FROM progress WHERE key='legacy'")
    replay = pack._compact_legacy_slice(root, now=calls.START)
    assert replay["scanned"] == len(rows) + 1 and replay["packed"] == 1


def test_old_locks_beside_history(tmp_path, kind, scale):
    from agent_py_agent.agent.conversation import task_history
    from agent_py_agent.agent.gateway_parts import older_data_pass as older

    home = history._home(tmp_path, kind).owner_home_dir
    parts = ("conversations", "threads")
    folder = home.joinpath(*parts)
    folder.mkdir(parents=True)
    for i in range(10 * scale):
        path = folder / f"thread-{i}.json"
        ids = [f"task-{i}-{j}" for j in range(task_history.PAGE_SIZE + 1)]
        thread = SimpleNamespace(task_ids=ids, active_task_ids=())
        path.write_text(json.dumps(vars(thread)))
        task_history.initialize(path, thread)
    live = path.with_suffix(".json.lock")
    live.touch()
    with patch.object(older.os, "scandir", wraps=older.os.scandir) as listing:
        assert sum(older._clear_folder(home, parts)) == 0
    stale = folder / "removed.json.lock"
    stale.touch()
    assert sum(older._clear_folder(home, parts)) == 1 and not stale.exists()
    assert live.exists() and task_history.contains(path, thread, ids[-1])
    print(kind, scale, "清旧锁列目录", listing.call_count, flush=True)
    assert listing.call_count == 1


def test_workspace_change(tmp_path, kind, monkeypatch):
    home = history._home(tmp_path, kind)
    history._seed(home, 1000)
    monkeypatch.setattr(rebuild.cache_freshness, "cache_entry_trustworthy", lambda ns: True)
    check = rebuild._check_workspace
    def publish(scoped, phase, row, location, *args):
        ok = check(scoped, phase, row, location, *args)
        if phase == 0 and row["task_id"] == "t0":
            path = location.path
            draft = path.with_suffix(".new")
            draft.write_text(json.dumps(dict(json.loads(path.read_bytes()), run_status="failed")))
            draft.replace(path)
        return ok

    monkeypatch.setattr(rebuild, "_check_workspace", publish)
    with step_looks.one_step(), patch.object(rebuild, "read_bytes_beneath", wraps=rebuild.read_bytes_beneath) as read:
        assert history._page(home, {}, limit=6000)["complete"]
    assert history._status(home, "t0", 1) == "failed"
    assert read.call_count == 1002


def test_bad_manifest(tmp_path, kind):
    _, store = _event_store(tmp_path, kind, 177000)
    lines = [segments._line(f"gone-{i}", 9) for i in range(2400)]
    first = segments._seal(store, "2026-10-01.jsonl", lines)
    meta = event_segment_proofs.event_segment_manifest_path(first)
    for i, value in enumerate(("e-00177000", "\ud800"), 2):
        second = segments._seal(store, f"2026-10-0{i}.jsonl", lines)
        meta.write_text(json.dumps(dict(json.loads(meta.read_bytes()), last_event_id=value)))
        maintenance._expire_event_segments(store, 8388608)
        assert first.exists() and not second.exists()
    tail = segments._seal(store, "2026-10-04.jsonl", lines + [segments._line("e-00177000", 9)])
    with patch.object(event_segment_proofs, "_first_live_row", wraps=event_segment_proofs._first_live_row) as scan:
        maintenance._expire_event_segments(store, 8388608)
    assert tail.exists() and sum(len(c.args[1]) for c in scan.call_args_list) == 1
