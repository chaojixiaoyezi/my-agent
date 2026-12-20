# LLM: 独立评审 P2-1..P2-4 的回归：驱动真实 SubAgentManager.save / create_run 与持久化服务入口；故障注入只替换
#   单个底层步骤（首个 locator 写入、提交尾部回调、派生投影同步、栅栏簿记 I/O、维护池提交），观察器一律透传原函数。
# 模块用途: 验证重放不抢在途提交、不先于 run_index 发表、让路 pending 提交直到索引恢复，提交中途失败重新武装，
#   同一坏登记不让每个入口重跑整轮重放，且发表栅栏簿记或安排重放失败不让已提交的保存报错。
from __future__ import annotations

import errno
import json
import threading
from pathlib import Path

import pytest

from agent_py_agent.agent.subagents import capability_updates
from agent_py_agent.agent.subagents.services.persistence import projections
from agent_py_agent.agent.subagents.services.persistence import service as service_module
from agent_py_agent.tests.support.home_records import index_rows
from agent_py_agent.tests.test_wave_b_p4_projection_publication import (
    _manager,
    _owner_projection,
    _published,
)


class _SimulatedCrash(RuntimeError):
    pass


class _InGuardFailure(RuntimeError):
    pass


# 函数用途: 等待服务的重放作业链结束（作业结束时若本服务已被重新武装会再安排一次），返回最后一个作业的报告。
def _settle(persistence):
    report = None
    while True:
        future = persistence._projection_replay
        if future is None:
            return report
        report = future.result(timeout=60)
        if persistence._projection_replay is future:
            return report


# 函数用途: 列出工作区内的待发表登记。
def _markers(manager):
    return projections.pending_projection_names(manager.workspace)


# 函数用途: 判断服务当前是否已闩住（不再列举登记）。
def _latched(persistence) -> bool:
    return persistence._projection_replay_clean_epoch == persistence._projection_replay_epoch


# 函数用途: 返回 owner 全局索引中的 run 编号。
def _run_ref_ids(home):
    return [ref.get("run_id") for ref in index_rows(home.global_index_active_runs_jsonl, owner_id=home.owner_id)]


# 函数用途: 读取 owner 级子代理投影，尚未发表时返回 None。
def _projection_or_none(tmp_path, run_id):
    path = tmp_path / "owner" / "agents" / run_id / "state.json"
    return _owner_projection(tmp_path, run_id) if path.exists() else None


# 首版目录已经原子发表，投影登记也已落盘；在真正的索引提交边界模拟一次崩溃。
def _crash_initial_index_commit(manager, monkeypatch):
    def crash_index(task):
        assert manager.persistence.run_index.pending_record(task.id) is not None
        assert (manager.workspace / task.id / "task.json").is_file()
        raise _SimulatedCrash("process died before the first run-index commit")

    with monkeypatch.context() as patch:
        patch.setattr(manager.persistence.run_index, "upsert", crash_index)
        with pytest.raises(_SimulatedCrash):
            manager.create_run(goal="crashes before initial index commit", thought="t", plan=["a"])
    [marker] = _markers(manager)
    return marker, marker.rpartition(".")[0]


# 新版首存先发表两个目录，再在 canonical guard 内登记投影并提交 run_index。
# 即使 locator 已可读，重放仍须让路；不能抢在提交者之前发表或撤销登记。
def test_replay_yields_to_inflight_first_commit_and_keeps_its_marker(tmp_path, monkeypatch):
    manager, home = _manager(tmp_path)
    seed = manager.create_run(goal="seed", thought="t", plan=["a"])
    other, _ = _manager(tmp_path, home)
    other_task = other.create_run(goal="unrelated", thought="t", plan=["a"])
    other.persistence._rearm_projection_replay()
    paused, release = threading.Event(), threading.Event()
    seen = {}
    original_note = service_module.note_projection_pending

    # 函数用途: 新 run 的首个登记写入后记录 locator 状态并停住，等待放行。
    def gated_note(workspace, key, revision):
        original_note(workspace, key, revision)
        if key not in (seed.id, other_task.id) and "key" not in seen:
            seen.update(key=key, revision=revision, locator=(manager.workspace / key / "task.json").exists())
            paused.set()
            assert release.wait(30)

    monkeypatch.setattr(service_module, "note_projection_pending", gated_note)
    created, errors = [], []

    # 函数用途: 在后台线程首存一个新 run。
    def create():
        try:
            created.append(manager.create_run(goal="first save", thought="t", plan=["a"]))
        except BaseException as exc:  # noqa: BLE001 - 交给主线程断言。
            errors.append(exc)

    thread = threading.Thread(target=create)
    thread.start()
    try:
        assert paused.wait(30)
        other_task.status = "RUNNING"
        other.save(other_task)
        report = _settle(other.persistence)
        markers_during = _markers(manager)
    finally:
        release.set()
        thread.join(30)
    run_id = seen["key"]
    assert seen["locator"] is True
    assert report == {"replayed": 0, "skipped": 0, "cleared": 0, "busy": 1, "errors": 0}
    assert f"{run_id}.{seen['revision']}" in markers_during
    assert errors == []
    assert _owner_projection(tmp_path, run_id)["status"] == created[0].status
    assert run_id in _run_ref_ids(home)
    assert _markers(manager) == []


# LLM: 评审 P2-2：非首存提交停在 guard 内（canonical 与登记已写、run_index 未更新）时触发的重放不能在维护池线程
#   上抢先发表该版本；它让路，提交者释放 guard 后自己在 run_index 已反映新状态时发表。
# 函数用途: 验证重放不会先于在途提交的 run_index 更新发表其派生投影。
def test_replay_does_not_publish_inflight_commit_before_its_run_index_update(tmp_path, monkeypatch):
    manager, home = _manager(tmp_path)
    task = manager.create_run(goal="in flight", thought="t", plan=["a"])
    task.status = "RUNNING"
    manager.save(task)
    other, _ = _manager(tmp_path, home)
    other_task = other.create_run(goal="unrelated", thought="t", plan=["a"])
    other.persistence._rearm_projection_replay()
    paused, release = threading.Event(), threading.Event()
    gate = {"on": False}
    original_note = service_module.note_projection_pending

    # 函数用途: 目标 run 的登记写入后停住，等待放行。
    def gated_note(workspace, key, revision):
        original_note(workspace, key, revision)
        if gate["on"] and key == task.id:
            paused.set()
            assert release.wait(30)

    synced = []
    original_sync = projections.sync_derived_projections

    # 函数用途: 记录目标 run 每次同步的线程、状态以及此刻 run_index 是否已反映该状态，然后透传。
    def spy_sync(mgr, current, *args, **kwargs):
        if current.id == task.id:
            try:
                indexed = task.id in manager.persistence.run_index.candidate_ids(
                    statuses=(current.status,), limit=10)[0]
            except Exception as exc:  # noqa: BLE001 - 只记录观察结果。
                indexed = type(exc).__name__
            synced.append((threading.current_thread().name, current.status, indexed))
        return original_sync(mgr, current, *args, **kwargs)

    monkeypatch.setattr(service_module, "note_projection_pending", gated_note)
    monkeypatch.setattr(projections, "sync_derived_projections", spy_sync)
    gate["on"] = True
    task.status = "BLOCKED"
    errors = []

    # 函数用途: 在后台线程提交目标 run 的新版本。
    def commit():
        try:
            manager.save(task)
        except BaseException as exc:  # noqa: BLE001 - 交给主线程断言。
            errors.append(exc)

    thread = threading.Thread(target=commit, name="committer")
    thread.start()
    try:
        assert paused.wait(30)
        other_task.status = "RUNNING"
        other.save(other_task)
        report = _settle(other.persistence)
        status_while_inside_guard = _owner_projection(tmp_path, task.id)["status"]
    finally:
        release.set()
        thread.join(30)
    assert errors == []
    assert report == {"replayed": 0, "skipped": 0, "cleared": 0, "busy": 1, "errors": 0}
    assert status_while_inside_guard == "RUNNING"
    assert synced == [("committer", "BLOCKED", True)]
    assert _owner_projection(tmp_path, task.id)["status"] == "BLOCKED"
    assert _markers(manager) == []


# 新版首存在索引提交前崩溃、旧版在首个 locator 前崩溃，都保留 pending。恢复前均须让路。
# 函数用途: 验证重放对待恢复的 pending 首存让路，恢复后收敛。
@pytest.mark.parametrize("legacy_missing_locator", [False, True])
def test_replay_defers_first_commit_awaiting_index_recovery_until_recovered(tmp_path, monkeypatch, legacy_missing_locator):
    manager, home = _manager(tmp_path)
    persistence = manager.persistence
    manager.create_run(goal="seed", thought="t", plan=["a"])
    marker, run_id = _crash_initial_index_commit(manager, monkeypatch)
    locators = [(manager.workspace / run_id / name) for name in ("task.json", "run.json")]
    if legacy_missing_locator:
        # 同一合成首版的旧落盘切点：原有 canonical/登记保留，仅 locator 尚未发表。
        for path in locators:
            assert json.loads(path.read_bytes())["run_id"] == run_id
            path.unlink()
    assert persistence.run_index.pending_record(run_id) is not None
    # 持创建门：期间任何索引恢复都要等待，重放一定先于恢复运行。
    with manager.creation_guard():
        persistence._rearm_projection_replay()
        persistence._ensure_projection_replay()
        deferred = _settle(persistence)
    assert deferred == {"replayed": 0, "skipped": 0, "cleared": 0, "busy": 1, "errors": 0}
    assert _markers(manager) == [marker]

    persistence.prepare_run_index()
    report = _settle(persistence)
    assert report == {"replayed": 1, "skipped": 0, "cleared": 1, "busy": 0, "errors": 0}
    assert _markers(manager) == []
    assert all(json.loads(path.read_bytes())["run_id"] == run_id for path in locators)
    assert _projection_or_none(tmp_path, run_id) is not None
    assert run_id in _run_ref_ids(home)


# LLM: 评审 P2-1 修复的顺序部分：重启后 prepare_run_index 先恢复 pending 提交、再检查登记。即使把任何先行重放都
#   等到结束才进入恢复（最坏顺序），这一次准备就要让该首存的派生投影收敛。
# 函数用途: 验证 prepare_run_index 在索引恢复之后才安排重放。
def test_restart_prepare_recovers_first_commit_before_replaying_it(tmp_path, monkeypatch):
    manager, home = _manager(tmp_path)
    manager.create_run(goal="seed", thought="t", plan=["a"])
    _marker, run_id = _crash_initial_index_commit(manager, monkeypatch)
    # 持创建门：重启服务的启动维护等待，索引恢复只在本线程的 prepare_run_index 内发生。
    with manager.creation_guard():
        restarted, _ = _manager(tmp_path, home)
        persistence = restarted.persistence
        original_recover = persistence.recover_pending_run_index

        # 函数用途: 先等已安排的重放结束再恢复，让先行的重放必然先于恢复完成。
        def recover_after_replay(*args, **kwargs):
            _settle(persistence)
            return original_recover(*args, **kwargs)

        monkeypatch.setattr(persistence, "recover_pending_run_index", recover_after_replay)
        persistence.prepare_run_index()
        report = _settle(persistence)
    assert report == {"replayed": 1, "skipped": 0, "cleared": 1, "busy": 0, "errors": 0}
    assert _markers(restarted) == []
    assert _projection_or_none(tmp_path, run_id) is not None
    assert run_id in _run_ref_ids(home)


# LLM: 评审 P2-3(a)：提交在 guard 内写完 canonical 与登记后失败。after_upsert：run_index 已更新，只差发表；
#   before_upsert：locator 写入失败，run_index 仍 pending。两者都要重新武装已闩住的服务；pending 的版本由重放
#   让给索引恢复，恢复后才发表（不先于 run_index）。
# 函数用途: 验证 guard 内写入阶段失败重新武装重放并最终收敛。
@pytest.mark.parametrize("failure", ["after_upsert", "before_upsert"])
def test_commit_failure_after_canonical_write_rearms_replay(tmp_path, monkeypatch, failure):
    manager, _home = _manager(tmp_path)
    persistence = manager.persistence
    task = manager.create_run(goal="in-guard failure", thought="t", plan=["a"])
    other = manager.create_run(goal="other", thought="t", plan=["a"])
    task.status = "RUNNING"
    manager.save(task)
    assert _latched(persistence)
    armed = {"on": True}
    if failure == "after_upsert":
        target, original = capability_updates, capability_updates.observe_capability_updates

        # 函数用途: 目标 run 提交尾部（run_index 已更新之后）失败一次，其余透传。
        def failing(mgr, current):
            if armed["on"] and current.id == task.id:
                armed["on"] = False
                raise _InGuardFailure("commit tail failed after run_index upsert")
            return original(mgr, current)

        name = "observe_capability_updates"
    else:
        target, original = service_module, service_module._write_private_locator_if_changed

        # 函数用途: 第一次 locator 写入失败，其余透传。
        def failing(path, payload):
            if armed["on"]:
                armed["on"] = False
                raise _InGuardFailure("locator write failed after canonical write")
            return original(path, payload)

        name = "_write_private_locator_if_changed"
    with monkeypatch.context() as patch:
        patch.setattr(target, name, failing)
        task.status = "COMPLETED"
        with pytest.raises(_InGuardFailure):
            manager.save(task)
    assert manager.load(task.id).status == "COMPLETED"
    assert _owner_projection(tmp_path, task.id)["status"] == "RUNNING"
    assert not _latched(persistence)
    pending = persistence.run_index.pending_record(task.id) is not None
    assert pending is (failure == "before_upsert")

    other.progress = 0.5
    manager.save(other)
    report = _settle(persistence)
    if pending:
        assert report == {"replayed": 0, "skipped": 0, "cleared": 0, "busy": 1, "errors": 0}
        assert _owner_projection(tmp_path, task.id)["status"] == "RUNNING"
        persistence.prepare_run_index()
        report = _settle(persistence)
    assert report == {"replayed": 1, "skipped": 0, "cleared": 1, "busy": 0, "errors": 0}
    assert _owner_projection(tmp_path, task.id)["status"] == "COMPLETED"
    assert _markers(manager) == []
    assert _latched(persistence)


# LLM: 评审 P2-3(b)：一个无法加载的登记（canonical 损坏）只让重放再试一次，第二次失败集合重复即闩住，之后的提交
#   入口不再列举、不再起整轮重放；再次武装时失败仍只是重复，同样立即闩住。登记保留待人工或后续修复。
# 函数用途: 验证重复失败的登记不会让每个入口都重跑重放。
def test_unloadable_marker_latches_after_one_retry(tmp_path, monkeypatch):
    manager, _home = _manager(tmp_path)
    persistence = manager.persistence
    good = manager.create_run(goal="good", thought="t", plan=["a"])
    bad = manager.create_run(goal="bad", thought="t", plan=["a"])
    bad.status = "RUNNING"
    manager.save(bad)
    Path(bad.agent_run_workspace_dir, "canonical_state.json").write_text("{not json", encoding="utf-8")
    stuck = f"{bad.id}.{bad.state_revision + 1}"
    (manager.workspace / projections.PROJECTION_PENDING_DIR_NAME / stuck).touch()
    persistence._rearm_projection_replay()
    jobs = []
    original_replay = service_module.replay_pending_projections

    # 函数用途: 记录每个重放作业的报告后透传。
    def counting_replay(mgr, **kwargs):
        report = original_replay(mgr, **kwargs)
        jobs.append(report)
        return report

    monkeypatch.setattr(service_module, "replay_pending_projections", counting_replay)
    for step in range(10):
        good.progress = step / 10
        manager.save(good)
        _settle(persistence)
    assert len(jobs) == 2 and all(job["errors"] == 1 for job in jobs)
    assert _latched(persistence)
    assert _markers(manager) == [stuck]

    persistence._rearm_projection_replay()
    good.progress = 1.0
    manager.save(good)
    _settle(persistence)
    assert len(jobs) == 3 and jobs[-1]["errors"] == 1
    assert _latched(persistence)


# LLM: 评审 P2-4：canonical 提交与发表都已完成后，安排重放这一步因维护池无法起作业而失败，保存不能报错；
#   服务保持武装，下一入口照常安排。
# 函数用途: 验证安排重放失败不让已完成的保存抛异常。
def test_save_returns_normally_when_replay_cannot_be_scheduled(tmp_path, monkeypatch):
    manager, _home = _manager(tmp_path)
    persistence = manager.persistence
    task = manager.create_run(goal="submit failure", thought="t", plan=["a"])
    leftover = manager.create_run(goal="leftover", thought="t", plan=["a"])
    stale = f"{leftover.id}.{leftover.state_revision}"
    (manager.workspace / projections.PROJECTION_PENDING_DIR_NAME / stale).touch()
    persistence._rearm_projection_replay()

    # 函数用途: 模拟维护池无法再起作业。
    def failing_submit(*_args, **_kwargs):
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patch:
        patch.setattr(service_module._RUN_INDEX_MAINTENANCE_POOL, "submit", failing_submit)
        task.status = "RUNNING"
        manager.save(task)
    committed = manager.load(task.id)
    assert committed.status == "RUNNING"
    assert _published(manager, task.id) == committed.state_revision
    assert _owner_projection(tmp_path, task.id)["status"] == "RUNNING"
    assert not _latched(persistence)
    assert manager.workspace.absolute() not in service_module._PROJECTION_REPLAY_ACTIVE

    persistence.prepare_run_index()
    assert _settle(persistence) == {"replayed": 0, "skipped": 1, "cleared": 1, "busy": 0, "errors": 0}
    assert _markers(manager) == []
    assert _latched(persistence)


# LLM: 评审 P2-4：发表栅栏簿记的 I/O 失败（发表锁文件打不开、水位写不进）不能让已提交的保存报错：登记保留、服务
#   重新武装，下一入口的重放补发表并推进水位。lock：同步未进行；watermark：同步已完成、只缺水位。
# 函数用途: 验证栅栏簿记 I/O 失败把发表推迟给重放而不是抛给调用方。
@pytest.mark.parametrize("failure", ["lock", "watermark"])
def test_fence_bookkeeping_io_failure_defers_publication_without_failing_save(tmp_path, monkeypatch, failure):
    manager, _home = _manager(tmp_path)
    persistence = manager.persistence
    task = manager.create_run(goal="fence io", thought="t", plan=["a"])
    task.status = "RUNNING"
    manager.save(task)
    before = _published(manager, task.id)
    if failure == "lock":
        name, original = "open_private_lock_beneath_tightened", projections.open_private_lock_beneath_tightened
        lock_name = f"{projections.PROJECTION_PUBLICATION_FILE_NAME}.lock"

        # 函数用途: 发表锁文件打开失败，其余透传。
        def failing(root, relative_parts, *args, **kwargs):
            if tuple(relative_parts) == (lock_name,):
                raise PermissionError(errno.EACCES, "publication lock unavailable")
            return original(root, relative_parts, *args, **kwargs)
    else:
        name = "write_text_atomic_beneath"

        # 函数用途: 水位写入失败。
        def failing(*_args, **_kwargs):
            raise OSError(errno.EIO, "watermark write failed")

    with monkeypatch.context() as patch:
        patch.setattr(projections, name, failing)
        task.status = "BLOCKED"
        manager.save(task)
    committed = manager.load(task.id)
    assert committed.status == "BLOCKED"
    assert _markers(manager) == [f"{task.id}.{committed.state_revision}"]
    assert _published(manager, task.id) == before
    assert _owner_projection(tmp_path, task.id)["status"] == ("RUNNING" if failure == "lock" else "BLOCKED")
    assert not _latched(persistence)

    persistence.prepare_run_index()
    assert _settle(persistence) == {"replayed": 1, "skipped": 0, "cleared": 1, "busy": 0, "errors": 0}
    assert _published(manager, task.id) == committed.state_revision
    assert _owner_projection(tmp_path, task.id)["status"] == "BLOCKED"
    assert _markers(manager) == []


# LLM: Astra A2：终态提交的 owner state.json 写入失败（步骤记录为 failed、不抛给调用方）时，发表水位不能越过该版本、
#   登记不能撤销；故障持续时随后安排的重放与公开重建同样不写水位。故障解除后下一入口的重放把 owner 投影补到终态、
#   推进水位并清账。
# 函数用途: 验证必需投影步骤失败不推进发表水位，由既有重放重试收敛。
def test_failed_owner_projection_step_keeps_marker_until_replay_converges(tmp_path, monkeypatch):
    manager, _home = _manager(tmp_path)
    persistence = manager.persistence
    task = manager.create_run(goal="terminal projection", thought="t", plan=["a"])
    task.status = "RUNNING"
    manager.save(task)
    _settle(persistence)
    before = _published(manager, task.id)
    state_path = tmp_path / "owner" / "agents" / task.id / "state.json"
    original = projections.write_private_json_file_atomic
    fault = {"on": True, "hits": 0}

    # 函数用途: 故障开启时 owner state.json 写入报 EIO，其余透传。
    def failing_write(path, *args, **kwargs):
        if fault["on"] and Path(path) == state_path:
            fault["hits"] += 1
            raise OSError(errno.EIO, "owner state write failed")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(projections, "write_private_json_file_atomic", failing_write)
    task.status = "COMPLETED"
    manager.save(task)
    _settle(persistence)
    committed = manager.load(task.id)
    assert committed.status == "COMPLETED"
    assert fault["hits"] == 2
    assert _published(manager, task.id) == before
    assert _markers(manager) == [f"{task.id}.{committed.state_revision}"]
    assert _owner_projection(tmp_path, task.id)["status"] == "RUNNING"
    records = projections.rebuild_derived_projections(manager, task.id)
    assert projections.failed_projection_steps(records) == ("owner_agent_projection",)
    assert _published(manager, task.id) == before

    fault["on"] = False
    persistence.prepare_run_index()
    assert _settle(persistence) == {"replayed": 1, "skipped": 0, "cleared": 1, "busy": 0, "errors": 0}
    assert _published(manager, task.id) == committed.state_revision
    assert _owner_projection(tmp_path, task.id)["status"] == "COMPLETED"
    assert _markers(manager) == []


# LLM: Astra A2 内层吞错：全局 run 引用写入的 OSError 不能被吞成 ok；步骤记为 failed、水位与登记保留，故障解除后
#   重放把引用补到新状态。
# 函数用途: 验证全局索引写错在投影警告中可见并由重放补齐。
def test_global_index_write_error_is_visible_and_replayed(tmp_path, monkeypatch):
    manager, home = _manager(tmp_path)
    persistence = manager.persistence
    task = manager.create_run(goal="index error", thought="t", plan=["a"])
    task.status = "RUNNING"
    manager.save(task)
    _settle(persistence)
    before = _published(manager, task.id)
    original = projections.register_run_ref
    fault = {"on": True}

    # 函数用途: 故障开启时全局 run 引用写入报 EIO，其余透传。
    def failing_register(*args, **kwargs):
        if fault["on"]:
            raise OSError(errno.EIO, "global run index append failed")
        return original(*args, **kwargs)

    monkeypatch.setattr(projections, "register_run_ref", failing_register)
    task.status = "BLOCKED"
    manager.save(task)
    _settle(persistence)
    committed = manager.load(task.id)
    warnings_path = Path(committed.agent_run_workspace_dir) / "projection_warnings.json"
    warnings = json.loads(warnings_path.read_text(encoding="utf-8"))["warnings"]
    assert [(item["step"], item["error_type"]) for item in warnings] == [("owner_runtime_indexes", "OSError")]
    assert _published(manager, task.id) == before
    assert _markers(manager) == [f"{task.id}.{committed.state_revision}"]
    assert index_rows(home.global_index_active_runs_jsonl, owner_id=home.owner_id)[0]["status"] == "RUNNING"

    fault["on"] = False
    persistence.prepare_run_index()
    assert _settle(persistence) == {"replayed": 1, "skipped": 0, "cleared": 1, "busy": 0, "errors": 0}
    assert _published(manager, task.id) == committed.state_revision
    assert index_rows(home.global_index_active_runs_jsonl, owner_id=home.owner_id)[0]["status"] == "BLOCKED"
    assert _markers(manager) == []
    assert not warnings_path.exists()
