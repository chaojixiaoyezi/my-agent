# LLM: 驱动真实 SubAgentManager.save / create_run 与持久化服务的准备入口；观察器一律透传原函数，只记录调用时
#   canonical guard 是否空闲。故障注入只替换“派生投影同步”这一步，模拟进程在 canonical 提交后、发表前中断。
# 模块用途: 验证子代理派生投影在 canonical guard 之外按版本栅栏发表、崩溃或失败遗留的登记由重放收敛、
#   重放不重复同步已发表版本，且发表路径不会重建已移除的 run 目录。
from __future__ import annotations

import json
import shutil
import threading
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.services.persistence import projections
from agent_py_agent.agent.subagents.services.persistence import service as service_module
from agent_py_agent.agent.user_space import home_indexes
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.tests.support.home_records import index_rows


class _SimulatedCrash(RuntimeError):
    pass


# 函数用途: 在 tmp_path 下建一个带 owner 主目录与全局索引的真实子代理管理器；传入 home 时模拟同一 owner 重启。
def _manager(tmp_path, home=None):
    home = home or ensure_my_agent_home(tmp_path / "home")
    manager = SubAgentManager(tmp_path / "runs", owner_home_dir=str(tmp_path / "owner"))
    manager.home_paths = home
    return manager, home


# 函数用途: 返回某 run 的 canonical guard 路径。
def _guard(manager, task):
    return service_module._canonical_state_guard_path(manager.workspace, task)


# LLM: 另起线程非阻塞试取同一 guard；当前线程正持有时线程锁层即拒绝。只观察，不改变被测流程。
# 函数用途: 判断此刻 canonical guard 是否无人持有。
def _guard_free(path) -> bool:
    result = []

    # 函数用途: 在独立线程内非阻塞试取 guard。
    def probe():
        try:
            with json_io.locked_json_path(path, blocking=False):
                result.append(True)
        except BlockingIOError:
            result.append(False)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join(10)
    return result == [True]


# 函数用途: 读取 owner 级子代理投影。
def _owner_projection(tmp_path, run_id):
    return json.loads((tmp_path / "owner" / "agents" / run_id / "state.json").read_text(encoding="utf-8"))


# 函数用途: 读取某 run 已发表水位。
def _published(manager, run_id):
    path = manager.workspace / run_id / projections.PROJECTION_PUBLICATION_FILE_NAME
    return json.loads(path.read_text(encoding="utf-8"))["published_revision"]


# 函数用途: 等待服务安排的投影重放作业结束并返回其报告；未安排作业时返回 None。
def _wait_replay(persistence):
    future = getattr(persistence, "_projection_replay", None)
    return None if future is None else future.result(timeout=60)


# 函数用途: 透传观察派生投影同步，记录被同步的 (版本, 状态, 进度)。
def _spy_sync(monkeypatch):
    synced = []
    original = projections.sync_derived_projections

    # 函数用途: 记录后调用原同步。
    def spy(manager, task, *args, **kwargs):
        synced.append((task.state_revision, task.status, task.progress))
        return original(manager, task, *args, **kwargs)

    monkeypatch.setattr(projections, "sync_derived_projections", spy)
    return synced


# 函数用途: 模拟进程在 canonical 提交之后、派生投影发表之前中断。
def _crash(*_args, **_kwargs):
    raise _SimulatedCrash("derived projection publication interrupted")


# LLM: 跨 owner 共享的全局索引追加锁是 guard 持有被拉长的主因；提交返回前追加照常完成，但不再处于 guard 内。
# 函数用途: 验证子代理提交在释放 canonical guard 之后才追加全局索引。
def test_subagent_commit_appends_global_index_after_releasing_canonical_guard(tmp_path, monkeypatch):
    manager, home = _manager(tmp_path)
    task = manager.create_run(goal="guard scope", thought="t", plan=["a"])
    guard = _guard(manager, task)
    observed = []
    original = home_indexes._append_changed_index_record

    # 函数用途: 记录追加时 guard 是否空闲后透传。
    def observe(*args, **kwargs):
        observed.append(_guard_free(guard))
        return original(*args, **kwargs)

    monkeypatch.setattr(home_indexes, "_append_changed_index_record", observe)
    task.status = "RUNNING"
    manager.save(task)
    assert observed and all(observed)
    assert index_rows(home.global_index_active_runs_jsonl, owner_id=home.owner_id)[0]["status"] == "RUNNING"
    assert _owner_projection(tmp_path, task.id)["status"] == "RUNNING"


# LLM: 较旧提交 A 释放 guard 后停在发表前；此时 run_index 已能读到 A 的状态（读己之写），较新提交 B 可以进入 guard
#   并先完成发表。放行 A 后它必须按水位跳过，不能覆盖 B 的投影或在其后追加。
# 函数用途: 验证版本栅栏：旧版本在新版本之后发表时被跳过，且发表在途时 run_index 已反映提交。
def test_older_revision_publication_is_skipped_after_newer_revision_published(tmp_path, monkeypatch):
    manager, home = _manager(tmp_path)
    task = manager.create_run(goal="fence", thought="t", plan=["a"])
    task.status = "RUNNING"
    task.progress = 0.1
    manager.save(task)
    synced = _spy_sync(monkeypatch)
    original_publish = service_module.publish_derived_projections
    first_paused = threading.Event()
    release_first = threading.Event()
    calls = []

    # 函数用途: 第一次发表停住等待放行，其余透传。
    def gated_publish(*args, **kwargs):
        calls.append(args[1].state_revision)
        if len(calls) == 1:
            first_paused.set()
            assert release_first.wait(30)
        return original_publish(*args, **kwargs)

    monkeypatch.setattr(service_module, "publish_derived_projections", gated_publish)
    older = manager.load(task.id)
    older.status = "BLOCKED"
    older.progress = 0.4
    errors = []

    # 函数用途: 在后台线程提交较旧版本。
    def commit_older():
        try:
            manager.save(older)
        except BaseException as exc:  # noqa: BLE001 - 交给主线程断言。
            errors.append(exc)

    thread = threading.Thread(target=commit_older)
    thread.start()
    try:
        assert first_paused.wait(30)
        assert _guard_free(_guard(manager, task))
        assert manager.persistence.run_index.candidate_ids(statuses=("BLOCKED",), limit=10)[0] == [task.id]
        newer = manager.load(task.id)
        assert newer.state_revision == older.state_revision
        newer.status = "RUNNING"
        newer.progress = 0.8
        manager.save(newer)
    finally:
        release_first.set()
        thread.join(30)
    assert errors == []
    assert calls == [older.state_revision, newer.state_revision]
    assert synced == [(newer.state_revision, "RUNNING", 0.8)]
    projection = _owner_projection(tmp_path, task.id)
    assert (projection["status"], projection["progress"]) == ("RUNNING", 0.8)
    assert index_rows(home.global_index_active_runs_jsonl, owner_id=home.owner_id)[0]["status"] == "RUNNING"
    assert _published(manager, task.id) == newer.state_revision
    assert projections.pending_projection_names(manager.workspace) == []


# LLM: 进程在 canonical 已提交、派生投影未发表时中断；同一 owner 重启后的服务在首次准备索引时安排重放，
#   从 canonical 收敛 owner 投影与全局索引，并撤销登记。
# 函数用途: 验证 canonical 提交后发表前中断能经重放收敛。
def test_crash_after_canonical_commit_converges_through_replay_after_restart(tmp_path, monkeypatch):
    manager, home = _manager(tmp_path)
    task = manager.create_run(goal="crash convergence", thought="t", plan=["a"])
    task.status = "RUNNING"
    manager.save(task)
    assert _owner_projection(tmp_path, task.id)["status"] == "RUNNING"
    with monkeypatch.context() as patch:
        patch.setattr(projections, "sync_derived_projections", _crash)
        patch.setattr(service_module, "sync_derived_projections", _crash, raising=False)
        task.status = "BLOCKED"
        with pytest.raises(_SimulatedCrash):
            manager.save(task)
    committed = manager.load(task.id)
    assert committed.status == "BLOCKED"
    assert _owner_projection(tmp_path, task.id)["status"] == "RUNNING"

    restarted, _ = _manager(tmp_path, home)
    restarted.persistence.prepare_run_index()
    report = _wait_replay(restarted.persistence)

    assert _owner_projection(tmp_path, task.id)["status"] == "BLOCKED"
    assert index_rows(home.global_index_active_runs_jsonl, owner_id=home.owner_id)[0]["status"] == "BLOCKED"
    assert report == {"replayed": 1, "skipped": 0, "cleared": 1, "busy": 0, "errors": 0}
    assert projections.pending_projection_names(restarted.workspace) == []
    assert _published(restarted, task.id) == committed.state_revision


# LLM: 确认当前 canonical 仍在水位内后撤销遗留登记，避免重复的全局索引追加。
# 函数用途: 验证重放跳过已发表版本且只撤销不高于水位的登记。
def test_replay_clears_markers_covered_by_watermark_without_resync(tmp_path, monkeypatch):
    manager, home = _manager(tmp_path)
    task = manager.create_run(goal="covered", thought="t", plan=["a"])
    task.status = "RUNNING"
    manager.save(task)
    revision = task.state_revision
    assert _published(manager, task.id) == revision
    pending_dir = manager.workspace / projections.PROJECTION_PENDING_DIR_NAME
    (pending_dir / f"{task.id}.{revision}").touch()
    (pending_dir / f"{task.id}.{revision - 1}").touch()
    synced = _spy_sync(monkeypatch)

    restarted, _ = _manager(tmp_path, home)
    restarted.persistence.prepare_run_index()
    report = _wait_replay(restarted.persistence)

    assert report == {"replayed": 0, "skipped": 1, "cleared": 2, "busy": 0, "errors": 0}
    assert synced == []
    assert projections.pending_projection_names(restarted.workspace) == []
    assert restarted.persistence._projection_replay_clean_epoch == restarted.persistence._projection_replay_epoch


def test_replay_publishes_exact_pending_revision_after_canonical_rollback(tmp_path, monkeypatch):
    manager, _home = _manager(tmp_path)
    task = manager.create_run(goal="rollback")
    persistence = manager.persistence
    monkeypatch.setattr(persistence, "_ensure_projection_replay", lambda **_kwargs: None)
    # 1203 规范记录恢复后，曾经发表过的新版水位可能仍在。
    projections._record_published_revision(manager.workspace, task.id, task.state_revision + 3)
    monkeypatch.setattr(service_module, "publish_derived_projections", lambda *_args, **_kwargs: ())
    latest = manager.mutate(task.id, lambda current: setattr(current, "status", "RUNNING"))
    assert _owner_projection(tmp_path, task.id)["status"] == task.status
    assert projections.projection_pending_noted(manager.workspace, task.id, latest.state_revision)

    report = projections.replay_pending_projections(manager)

    assert report == {"replayed": 1, "skipped": 0, "cleared": 1, "busy": 0, "errors": 0}
    assert _published(manager, task.id) == latest.state_revision
    assert _owner_projection(tmp_path, task.id)["status"] == "RUNNING"


# LLM: 同一常驻服务内一次发表失败后重新武装：下一次提交入口安排重放并收敛；收敛后闩住，之后的提交不再起重放作业。
# 函数用途: 验证发表失败重新武装重放检查，且干净重放后不再空转。
def test_failed_publication_rearms_replay_in_same_service(tmp_path, monkeypatch):
    manager, _home = _manager(tmp_path)
    persistence = manager.persistence
    first = manager.create_run(goal="first", thought="t", plan=["a"])
    first.status = "RUNNING"
    manager.save(first)
    assert persistence._projection_replay_clean_epoch == persistence._projection_replay_epoch
    with monkeypatch.context() as patch:
        patch.setattr(projections, "sync_derived_projections", _crash)
        first.status = "BLOCKED"
        with pytest.raises(_SimulatedCrash):
            manager.save(first)
    assert persistence._projection_replay_clean_epoch != persistence._projection_replay_epoch
    assert _owner_projection(tmp_path, first.id)["status"] == "RUNNING"

    second = manager.create_run(goal="second", thought="t", plan=["a"])
    report = _wait_replay(persistence)

    assert report == {"replayed": 1, "skipped": 0, "cleared": 1, "busy": 0, "errors": 0}
    assert _owner_projection(tmp_path, first.id)["status"] == "BLOCKED"
    assert projections.pending_projection_names(manager.workspace) == []
    assert persistence._projection_replay_clean_epoch == persistence._projection_replay_epoch
    job = persistence._projection_replay
    second.status = "RUNNING"
    manager.save(second)
    persistence.prepare_run_index()
    assert persistence._projection_replay is job


# LLM: 别的重放在途、或重放以 errors > 0 结束时都不闩：登记保留，由下一次入口重试；故障消失后的入口收敛并闩住。
# 函数用途: 验证只有干净的列举/重放才视为已检查。
def test_replay_stays_armed_while_another_replay_runs_or_replay_fails(tmp_path, monkeypatch):
    manager, _home = _manager(tmp_path)
    persistence = manager.persistence
    task = manager.create_run(goal="armed", thought="t", plan=["a"])
    task.status = "RUNNING"
    manager.save(task)
    with monkeypatch.context() as patch:
        patch.setattr(projections, "sync_derived_projections", _crash)
        task.status = "BLOCKED"
        with pytest.raises(_SimulatedCrash):
            manager.save(task)

    key = manager.workspace.absolute()
    service_module._PROJECTION_REPLAY_ACTIVE[key] = True
    try:
        persistence.prepare_run_index()
        assert persistence._projection_replay is None
        assert persistence._projection_replay_clean_epoch != persistence._projection_replay_epoch
    finally:
        service_module._PROJECTION_REPLAY_ACTIVE.pop(key, None)

    original_read = projections.read_bytes_snapshot_beneath

    def failing_read(root, parts, **kwargs):
        if Path(root).joinpath(*parts) == Path(task.agent_run_workspace_dir, "canonical_state.json"):
            raise OSError("transient canonical read failure")
        return original_read(root, parts, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(projections, "read_bytes_snapshot_beneath", failing_read)
        persistence.prepare_run_index()
        failed = _wait_replay(persistence)
    assert failed == {"replayed": 0, "skipped": 0, "cleared": 0, "busy": 0, "errors": 1}
    assert persistence._projection_replay_clean_epoch != persistence._projection_replay_epoch
    assert projections.pending_projection_names(manager.workspace) == [f"{task.id}.{task.state_revision}"]

    persistence.prepare_run_index()
    report = _wait_replay(persistence)
    assert report == {"replayed": 1, "skipped": 0, "cleared": 1, "busy": 0, "errors": 0}
    assert _owner_projection(tmp_path, task.id)["status"] == "BLOCKED"
    assert persistence._projection_replay_clean_epoch == persistence._projection_replay_epoch


# LLM: guard 释放后、发表前，run 的系统定位目录或 canonical 运行目录被移除：发表只撤销登记，不同步、不推进水位，
#   也不能把被移除的目录重新建出来。
# 函数用途: 验证发表路径不会重建在 guard 释放与发表之间被移除的 run 目录。
@pytest.mark.parametrize("removed", ["locator", "canonical"])
def test_run_removed_between_guard_release_and_publication_is_not_recreated(tmp_path, monkeypatch, removed):
    manager, _home = _manager(tmp_path)
    task = manager.create_run(goal="removal", thought="t", plan=["a"])
    task.status = "RUNNING"
    manager.save(task)
    published_before = _published(manager, task.id)
    target = manager.workspace / task.id if removed == "locator" else Path(task.agent_run_workspace_dir)
    assert (target / "canonical_state.json").is_file() if removed == "canonical" else target.is_dir()
    synced = _spy_sync(monkeypatch)
    original_publish = service_module.publish_derived_projections
    guard = _guard(manager, task)
    guard_free = []

    # 函数用途: 发表前移除 run 目录后透传。
    def remove_then_publish(*args, **kwargs):
        guard_free.append(_guard_free(guard))
        shutil.rmtree(target)
        return original_publish(*args, **kwargs)

    monkeypatch.setattr(service_module, "publish_derived_projections", remove_then_publish)
    task.status = "BLOCKED"
    manager.save(task)

    assert guard_free == [True]
    assert synced == []
    assert not target.exists()
    assert projections.pending_projection_names(manager.workspace) == []
    assert _owner_projection(tmp_path, task.id)["status"] == "RUNNING"
    if removed == "canonical":
        assert _published(manager, task.id) == published_before


# LLM: 执行轮起止边沿的产物指纹在取 guard 之前按本服务上次提交预判并预取，guard 内复用同一结果，不再在锁内读产物。
# 函数用途: 验证执行轮开始与收口两次提交的进展指纹都在 canonical guard 之外读取。
def test_attempt_edge_progress_fingerprint_is_read_before_taking_canonical_guard(tmp_path, monkeypatch):
    manager, _home = _manager(tmp_path)
    task = manager.create_run(goal="fingerprint", thought="t", plan=["a"])
    task.status = "RUNNING"
    manager.save(task)
    guard = _guard(manager, task)
    observed = []
    original = service_module._recovery_progress_fingerprint

    # 函数用途: 记录读取指纹时 guard 是否空闲后透传。
    def observe(current):
        observed.append(_guard_free(guard))
        return original(current)

    monkeypatch.setattr(service_module, "_recovery_progress_fingerprint", observe)
    task.runner_active_attempt_id = "attempt-1"
    manager.save(task)
    assert task._extra_fields["recovery_progress_baseline_attempt_id"] == "attempt-1"
    assert task._extra_fields["recovery_progress_baseline"] == original(task)
    task.runner_active_attempt_id = ""
    task.runner_attempts = int(task.runner_attempts or 0) + 1
    manager.save(task)
    assert observed == [True, True]


# LLM: 预取后若产物引用集合在锁内合并中改变，预取结果作废并按锁内任务重算；集合不变才复用。
# 函数用途: 验证预取指纹只在输入身份一致时复用。
def test_prefetched_fingerprint_is_recomputed_when_artifact_refs_change(tmp_path, monkeypatch):
    manager, _home = _manager(tmp_path)
    task = manager.create_run(goal="prefetch key", thought="t", plan=["a"])
    task.status = "RUNNING"
    manager.save(task)
    task.runner_active_attempt_id = "attempt-2"
    prefetched = service_module._prefetched_progress_fingerprint(manager.persistence, task)
    assert prefetched is not None
    calls = []
    monkeypatch.setattr(service_module, "_recovery_progress_fingerprint",
                        lambda current: calls.append(current) or {"recomputed": None})
    assert service_module._progress_fingerprint(task, prefetched) == prefetched[1]
    task.artifact_refs = [*list(task.artifact_refs or []), str(Path(task.task_workspace_dir) / "late.txt")]
    assert service_module._progress_fingerprint(task, prefetched) == {"recomputed": None}
    assert calls == [task]
