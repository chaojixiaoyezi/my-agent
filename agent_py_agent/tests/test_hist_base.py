"""长期运行的同一户，核对孤儿、唤醒发现和固定脚本的实际工作量。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.tests import test_hist_sweep as wakes
from agent_py_agent.tests import test_hist_tidy as tidy
from agent_py_agent.tests.support.slice_clock import slice_clock


# 函数用途: 同样一页关联只算一遍条数和实读字节，读中换代不能挤掉同页的独立任务。
@pytest.mark.parametrize("owner", wakes._OWNERS)
def test_changed_source_slice(tmp_path, monkeypatch, owner):
    slice_clock(monkeypatch, discovery)
    costs = []
    for count in wakes._COUNTS:
        home = tmp_path / str(count) / "owners" / owner
        agent = tidy._finished_runs(home, owner, count)
        scheduler = wakes._scheduler(home, owner)
        for index in range(200):
            task_id = f"old-{index}"
            agent.conversation_store.storage.task_path(task_id).write_text(
                json.dumps({"task_id": task_id, "status": "completed"}))
        _, changing = wakes._files(scheduler, "changing", "active")
        wakes._files(scheduler, "open", "active")
        read = discovery.read_bytes_beneath
        steps = discovery._unfinished_task_scan_steps
        cursors = []

        # 函数用途: 在读取与复核之间发表另一代账本。
        def replace(root, parts, *, max_bytes=None):
            data = read(root, parts, max_bytes=max_bytes)
            if root.joinpath(*parts) == changing:
                new = changing.with_suffix(".new")
                new.write_text('{"task_id":"changing","status":"DONE"}')
                new.replace(changing)
            return data

        # 函数用途: 记录实际扣掉的条数，包含目录分页。
        def observe(cursor, queue):
            cursors.append(cursor)
            return steps(cursor, queue)

        with monkeypatch.context() as patch:
            patch.setattr(discovery, "read_bytes_beneath", replace)
            patch.setattr(discovery, "_unfinished_task_scan_steps", observe)
            scan = discovery.unfinished_task_ids_slice(home, entry_limit=1024, time_budget=5)
        assert scan.cursor is None and scan.stop_reason == "source_changed"
        assert scan.task_ids == ("open",) and scan.deferred_task_ids == ("changing",)
        costs.append(1024 - cursors[0].remaining)
    print(owner, "changed-link-steps", costs)
    assert costs[0] == costs[1] <= 440


# 函数用途: 给同一个线程加两档已完成历史，按正式分页和成员格式保存。
def _thread_history(store, thread_id, count):
    from dataclasses import replace

    from agent_py_agent.agent.conversation import task_history
    from agent_py_agent.agent.conversation.models import ThreadTaskLink

    thread = store.threads.require(thread_id)
    ids = tuple(f"old-link-{i}" for i in range(count))
    for key in ids:
        link = ThreadTaskLink(thread_id, key, "旧任务", status="completed")
        store.storage.task_path(key).write_text(json.dumps(link.to_dict()))
    path = store.storage.thread_path(thread_id)
    task_history.initialize(path, replace(thread, task_ids=ids))
    store.threads.write(replace(thread, task_ids=ids[-task_history.PAGE_SIZE:], task_history_version=1))


# 函数用途: 批量复制同一类已结束的真实失败，不给旧索引预写新版筛选结果。
def _failed_helpers(manager, count):
    from dataclasses import replace
    from pathlib import Path

    from agent_py_agent.tests.test_rf_w2_provider_supply_redispatch import _settled

    task = _settled(manager, failure="model_error")
    locator = (manager.workspace / task.id / "task.json").read_text()
    source = Path(json.loads(locator)["canonical_state_ref"])
    body = source.read_text()
    keys = [f"subagent-old-{i}" for i in range(count)]
    for key in keys:
        target = Path(str(source).replace(task.id, key))
        target.parent.mkdir(parents=True)
        target.write_text(body.replace(task.id, key))
        folder = manager.workspace / key
        folder.mkdir()
        (folder / "task.json").write_text(locator.replace(task.id, key))
    index = manager.persistence.run_index
    with index.connect(write=True) as db:
        for key in keys:
            projection = index._prepare_projection(replace(task, id=key, root_id=key))
            index._write_projection(db, projection, watch=False)
        db.execute("DELETE FROM membership WHERE kind='supply_excluded'")
    assert manager.load(keys[-1]).failure_type == "model_error"


# 函数用途: 启动核过失败类型后，新来一轮主执行，只应处理仍在等待的孩子和它的父关联。
@pytest.mark.parametrize("kind", ["main", "user"])
def test_orphan_after_change(tmp_path, monkeypatch, kind):
    import time

    from agent_py_agent.agent.subagents.services.persistence import service
    from agent_py_agent.tests.test_fc_owner_idle_calls import _make_owner_scheduler
    from agent_py_agent.tests.test_gateway_orphan_reconciler import _context

    monkeypatch.setattr(service, "_now", lambda: time.time() + 10)
    costs = []
    for count in wakes._COUNTS:
        base, agent, _, _, thread = _make_owner_scheduler(tmp_path / str(count), kind)
        home = agent.home_paths.owner_home_dir
        store = agent.conversation_store
        _thread_history(store, thread, count)
        _failed_helpers(agent.subagents, count)
        task = agent.subagents.create_run(goal="待核对", thought="检查", plan=["检查"], depth=1)
        task.status = "PAUSED"
        task.attributes.update(conversation_thread_id=thread, conversation_task_id="parent")
        agent.subagents.save(task)
        store.tasks.bind({"thread_id": thread, "task_id": task.id, "goal": "等待", "status": "active"})
        label = "base" if kind == "main" else "owner"
        controller = wakes.loops._GatewayOrphanReconciler(_context(agent, base))
        try:
            initial = controller._sweep_and_check(agent, label)
            assert initial["parent_recovery_held"] == 1 and not initial["canonical_row_load_errors"]
            wakes._other_writer(home, agent.home_paths.owner_id)
            store.tasks.bind({"thread_id": thread, "task_id": "parent", "goal": "恢复", "status": "active"})
            with wakes._measure(monkeypatch, home) as (calls, _):
                result = controller._sweep_and_check(agent, label)
            assert not result["parent_recovery_held"] and not result["orphan_idle"]
            costs.append(calls["total"])
            print(kind, "orphan", count, calls, flush=True)
        finally:
            controller._shutdown_executors()
    assert max(costs) < 100 and costs[1] <= costs[0] + 4


# 函数用途: 运行一轮真实固定脚本，记录领取、监控池执行和静默收口期间的文件调用与成员读取。
@pytest.mark.parametrize("kind", ["main", "user"])
def test_fixed_monitor(tmp_path, monkeypatch, kind):
    import time

    from agent_py_agent.agent.conversation import task_history
    from agent_py_agent.agent.scheduler.repository import _terminal_misfire_run
    from agent_py_agent.tests import test_monitor_pre_script_e2e as monitor

    costs = []
    for count in wakes._COUNTS:
        space = monitor.P._space(tmp_path / str(count), kind)
        agent = space.agent
        monitor._save_script(space, "check", "assert sum(range(1000)) == 499500\n", effects="read_only")
        job_id = monitor._create_monitor(space, "check")
        repo = agent.scheduler_repository
        job = repo.get_job(job_id)
        now = int(time.time())
        with repo.history_path.open("a") as stream:
            for number in range(count, 0, -1):
                at = now - number * 600
                stream.write(json.dumps(_terminal_misfire_run(job, scheduled_for=at, now=at + 1)) + "\n")
        for _ in range(64):
            if repo.maintain_history_index()["complete"]:
                break
        else:
            pytest.fail("调度历史索引未完成")
        store = agent.conversation_store
        thread = store.threads.require(job["thread_id"])
        path = store.storage.thread_path(thread.thread_id)
        for number in range(count):
            task_history.add(path, thread, f"old-{number}")
        members = []
        read = task_history._read

        # 函数用途: 单列历史成员读取，防止其它文件的固定开销掩盖重复翻页。
        def observe(root, parts, *, once_per_step=False):
            if root == task_history.history_root(path) and parts[0] == "members":
                members.append(parts)
            return read(root, parts, once_per_step=once_per_step)

        with monkeypatch.context() as patch:
            patch.setattr(task_history, "_read", observe)
            with wakes._measure(monkeypatch, agent.home_paths.owner_home_dir) as (calls, _):
                done = monitor._round(space, job_id)
        print(kind, "monitor", count, calls, len(members), flush=True)
        assert not done.model
        rows, errors = repo.history(job_id=job_id)
        assert not errors
        row = next(item for item in rows if item["run_id"] == done.run_id)
        assert row["status"] == "done" and row["delivery_reason"] == "pre_script_quiet"
        costs.append((calls["total"], len(members)))
    assert costs[1][0] <= costs[0][0] + 12
    assert costs[1][1] == costs[0][1] <= 2 * task_history.PAGE_SIZE


# 函数用途: 旧具名目录中账本已结束而关联还活着，常规轮和重启都只查未结项。
@pytest.mark.parametrize("owner", wakes._OWNERS)
def test_old_ledger_revisit(tmp_path, monkeypatch, owner):
    import time

    from agent_py_agent.agent.common import cache_freshness
    from agent_py_agent.tests.support.slice_clock import module_clock
    from agent_py_agent.tests.test_hist_wake_places import _discovery_round, _restart

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    costs = []
    for count in wakes._COUNTS:
        home = tmp_path / str(count) / "owners" / owner
        agent = tidy._finished_runs(home, owner, count)
        scheduler = wakes._scheduler(home, owner)
        day = home / "tasks/2026-12-08"
        for i in range(count):
            key = f"legacy-{i}"
            work = day / f"named-{i}" / "work"
            work.mkdir(parents=True)
            (work / "state.json").write_text(json.dumps({"task_id": key, "status": "DONE"}))
            scheduler.store.storage.task_path(key).write_text(json.dumps({"task_id": key, "status": "active"}))
        bad = day / "broken/work"
        bad.mkdir(parents=True)
        (bad / "state.json").write_text("{")
        wakes._files(scheduler, "waiting", "active")
        assert _discovery_round(scheduler, 1000) == {"waiting"}
        agent.subagents.runtime_db.upsert_wake(root_task_id="waiting", root_thread_id="thread", next_due_at=1500)
        with wakes._measure(monkeypatch, home) as (warm, _):
            assert _discovery_round(scheduler, 1300) == {"waiting"}
        scheduler = _restart(home, owner)
        with wakes._measure(monkeypatch, home) as (restart, _):
            assert _discovery_round(scheduler, 1600) == {"waiting"}
        print(owner, "wake", count, warm, restart, flush=True)
        costs.append((warm["total"], restart["total"]))
    assert all(larger <= smaller + 8 and larger < 100 for smaller, larger in zip(*costs))


# 函数用途: 一页待重派的失败里有一个刚被重新派出，其余照常交给重派，它自己不签收。
def test_restarted_run_does_not_hold_the_other_failures(tmp_path):
    from agent_py_agent.agent.subagents.manager import SubAgentManager
    from agent_py_agent.agent.subagents.models import TaskStatus
    from agent_py_agent.tests.test_rf_w2_provider_supply_redispatch import _settled

    manager = SubAgentManager(tmp_path / "subagents")
    tasks = [_settled(manager, failure="provider_timeout") for _ in range(3)]
    persistence = manager.persistence
    assert {task.id for task in persistence.supply_failures_report().runs} == {task.id for task in tasks}
    page = persistence.run_index.supply_review_page

    # 函数用途: 页读完、规范记录还没读的那一刻，把其中一个改成运行中。
    def restarted(after, limit):
        result = page(after, limit)
        if not after:
            current = manager.load(tasks[1].id)
            current.status = TaskStatus.RUNNING.value
            manager.save(current)
        return result

    persistence.run_index.supply_review_page = restarted
    try:
        report = persistence.supply_failures_report()
    finally:
        del persistence.run_index.supply_review_page
    assert {task.id for task in report.runs} == {tasks[0].id, tasks[2].id}
    assert [error["run_id"] for error in report.load_errors] == [tasks[1].id]


# 函数用途: 同一页里删掉第一份到期备份以后管理员改成保留，后面的到期备份一份都不能再删。
def test_retention_turned_on_in_the_middle_of_a_page(tmp_path):
    import os

    from agent_py_agent.agent.local_storage import shadow_rebuild

    db = tmp_path / "local.db"
    db.touch()
    backups = [tmp_path / f"local.db.bak-{i}-{i:032x}" for i in (1, 2, 3)]
    for path in backups:
        path.write_bytes(b"old")
        os.utime(path, (1, 1))
    asked = []

    # 函数用途: 第一份删除前还允许，之后都不允许。
    def may_delete():
        asked.append(sum(path.exists() for path in backups))
        return asked[-1] == 3

    result = shadow_rebuild.prune_expired_shadow_backups(db, may_delete=may_delete)
    assert (result["removed"], result["deferred"]) == (1, 2)
    assert sum(path.exists() for path in backups) == 2 and asked[0] == 3
