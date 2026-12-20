# LLM: 评审 F1（重放因锁忙跳过 run 仍闩住，持有者不发表时登记搁浅）的回归：驱动真实 SubAgentManager.save / mutate 与持久化
#   服务入口；故障注入只替换单个底层步骤（提交尾部登记回调、guard 外发表、派生投影同步），观察器一律透传原函数，
#   作业、列举与点查都按调用计数断言，不靠睡眠。
# 模块用途: 验证闩住后的锁忙复核：持有者死亡或不发表时重新武装并收敛；持有者存活时不武装、不列举、不起作业；持有者
#   发表后记录清空、此后入口不再点查；让给索引恢复的 run 不记入、不空转。
from __future__ import annotations

import errno
import threading
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.subagents.services.persistence import projections
from agent_py_agent.agent.subagents.services.persistence import service as service_module
from agent_py_agent.tests.test_wave_b_p4_projection_publication import (
    _manager,
    _owner_projection,
    _published,
)
from agent_py_agent.tests.test_wave_b_p4_projection_replay_review import (
    _crash_initial_index_commit,
    _latched,
    _markers,
    _settle,
)


class _HolderDied(RuntimeError):
    pass


# 函数用途: 透传包装服务模块里的一个函数，记录每次调用的位置参数（作业、列举、点查计数用）。
def _spy(monkeypatch, name):
    calls = []
    original = getattr(service_module, name)

    def spy(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(service_module, name, spy)
    return calls


# 函数用途: 以一次进度保存作为服务入口（提交后发表并检查待发表登记）。
def _entry(manager, run_id, progress):
    task = manager.load(run_id)
    task.progress = progress
    manager.save(task)


# LLM: S2 的提交停在 R 的 canonical guard 内（canonical 与登记已写、run_index 未更新），新起的 S1（同工作区，尚未闩住）
#   此时进入一次提交入口：S1 的重放因 guard 被占用跳过 R（锁忙）并闩住。die_before_publish 时 S2 放行后在 run_index
#   更新之后、发表之前退出（与进程在此处死亡同态：不发表，也不重新武装任何服务）。
# 函数用途: 让同工作区的新服务带着一条锁忙记录闩住，返回场景句柄；release() 放行持有者并等它结束。
def _latch_behind_inflight_holder(tmp_path, monkeypatch, *, die_before_publish):
    second, home = _manager(tmp_path)
    run = second.create_run(goal="R", thought="t", plan=["a"])
    mine = second.create_run(goal="mine", thought="t", plan=["a"])
    _settle(second.persistence)
    first, _ = _manager(tmp_path, home)
    paused, release = threading.Event(), threading.Event()
    seen = {}
    original_note = service_module.note_projection_pending
    original_publish = service_module._publish_task_projections

    # 函数用途: R 的下一次提交写完登记后停在 guard 内，等待放行。
    def gated_note(workspace, key, revision):
        original_note(workspace, key, revision)
        if key == run.id and "revision" not in seen:
            seen["revision"] = revision
            paused.set()
            assert release.wait(30)

    # 函数用途: die_before_publish 时 S2 对 R 的发表不发生（持有者死亡）；其余透传。
    def publish(svc, publication):
        if die_before_publish and svc is second.persistence and publication.key == run.id:
            raise _HolderDied("holder exited after its run_index update, before publishing")
        return original_publish(svc, publication)

    monkeypatch.setattr(service_module, "note_projection_pending", gated_note)
    monkeypatch.setattr(service_module, "_publish_task_projections", publish)
    outcome = []

    # 函数用途: 在后台线程由 S2 提交 R 的一次状态变更。
    def commit():
        try:
            task = second.load(run.id)
            task.status = "RUNNING"
            second.save(task)
            outcome.append(None)
        except BaseException as exc:  # noqa: BLE001 - 交给主线程断言。
            outcome.append(exc)

    holder = threading.Thread(target=commit, daemon=True)
    holder.start()

    # 函数用途: 放行持有者并等待其线程结束。
    def finish():
        release.set()
        holder.join(30)
        assert not holder.is_alive()

    try:
        assert paused.wait(30)
        _entry(first, mine.id, 0.1)
        report = _settle(first.persistence)
    except BaseException:
        finish()
        raise
    return SimpleNamespace(first=first, home=home, run=run, mine=mine, report=report,
                           revision=seen["revision"], outcome=outcome, release=finish)


# LLM: 评审 F1 场景一（两个服务共用工作区）：S1 的重放因 S2 的在途提交持有 R 的 guard 而跳过 R 并闩住；S2 在 run_index
#   更新之后、发表之前死亡。S1 的下一次入口点查到 R 的登记仍在、R 的两把锁都已无人持有，重新武装并重放一次，R 收敛到
#   已提交版本，登记撤销；之后不再起作业。
# 函数用途: 验证持有者死亡留下的锁忙登记在下一次入口被重放。
def test_lock_busy_marker_left_by_dead_holder_is_replayed(tmp_path, monkeypatch):
    jobs = _spy(monkeypatch, "replay_pending_projections")
    scene = _latch_behind_inflight_holder(tmp_path, monkeypatch, die_before_publish=True)
    scene.release()
    first, run = scene.first, scene.run
    assert scene.report == {"replayed": 0, "skipped": 0, "cleared": 0, "busy": 1, "errors": 0}
    assert [type(exc) for exc in scene.outcome] == [_HolderDied]
    assert _markers(first) == [f"{run.id}.{scene.revision}"]
    job_count = len(jobs)
    for step in range(3):
        _entry(first, scene.mine.id, 0.5 + step / 10)
        _settle(first.persistence)
    assert first.load(run.id).state_revision == scene.revision
    assert _published(first, run.id) == scene.revision
    assert _owner_projection(tmp_path, run.id)["status"] == "RUNNING"
    assert _markers(first) == []
    assert len(jobs) == job_count + 1
    assert _latched(first.persistence)


# LLM: 评审 F1 场景二（单进程、一次 I/O 错误）：x 的一次发表因派生投影同步的 I/O 错误失败（canonical 已提交、登记保留、
#   服务重新武装）；下一次入口的重放恰逢 mutate(x) 的归约在 guard 内拒绝转换（写入阶段之前失败，不发表也不重新武装），
#   重放跳过 x 并闩住。再下一次入口复核到 x 的登记仍在且锁已空闲，重新武装并重放，x 收敛。
# 函数用途: 验证不发表的 guard 持有者之后，锁忙登记在下一次入口被重放。
def test_lock_busy_marker_behind_nonpublishing_guard_holder_is_replayed(tmp_path, monkeypatch):
    manager, _home = _manager(tmp_path)
    persistence = manager.persistence
    x = manager.create_run(goal="x", thought="t", plan=["a"])
    y = manager.create_run(goal="y", thought="t", plan=["a"])
    _settle(persistence)
    jobs = _spy(monkeypatch, "replay_pending_projections")
    original_sync = projections.sync_derived_projections
    fail = {"on": True}

    # 函数用途: x 的第一次派生投影同步遇到一次 I/O 错误，其余透传。
    def sync_once_failing(mgr, task, task_dir, owner_projection):
        if task.id == x.id and fail["on"]:
            fail["on"] = False
            raise OSError(errno.EIO, "projection ledger write failed")
        return original_sync(mgr, task, task_dir, owner_projection)

    monkeypatch.setattr(projections, "sync_derived_projections", sync_once_failing)
    task = manager.load(x.id)
    task.status = "RUNNING"
    with pytest.raises(OSError):
        manager.save(task)
    revision = manager.load(x.id).state_revision
    assert _markers(manager) == [f"{x.id}.{revision}"]
    entered, release = threading.Event(), threading.Event()
    refused = []

    # 函数用途: 归约在 guard 内等待放行后拒绝转换（写入阶段之前失败）。
    def refusing_reducer(_task):
        entered.set()
        assert release.wait(30)
        raise ValueError("transition refused")

    # 函数用途: 在后台线程持有 x 的 guard 运行拒绝转换的归约。
    def hold():
        try:
            persistence.mutate(x.id, refusing_reducer)
        except ValueError as exc:
            refused.append(exc)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    try:
        assert entered.wait(30)
        _entry(manager, y.id, 0.25)
        during = _settle(persistence)
    finally:
        release.set()
        holder.join(30)
    assert during == {"replayed": 0, "skipped": 0, "cleared": 0, "busy": 1, "errors": 0}
    assert len(refused) == 1 and _latched(persistence)
    _entry(manager, y.id, 0.5)
    _settle(persistence)
    assert _published(manager, x.id) == revision
    assert _owner_projection(tmp_path, x.id)["status"] == "RUNNING"
    assert _markers(manager) == []
    assert len(jobs) == 2


# LLM: 在途提交者持有 R 的 guard 期间，已闩住且带锁忙记录的服务连续收到多次入口：每次只点查登记并非阻塞试锁，发现
#   持有者仍存活，既不重新武装、也不列举登记、也不起重放作业（不抢在途提交的发表）；持有者放行后自己发表收敛。
# 函数用途: 验证存活持有者期间锁忙复核不空转、不抢发表。
def test_live_lock_holder_keeps_latch_without_rearm_listing_or_job(tmp_path, monkeypatch):
    jobs = _spy(monkeypatch, "replay_pending_projections")
    scene = _latch_behind_inflight_holder(tmp_path, monkeypatch, die_before_publish=False)
    first = scene.first
    try:
        assert scene.report == {"replayed": 0, "skipped": 0, "cleared": 0, "busy": 1, "errors": 0}
        assert _latched(first.persistence)
        listings = _spy(monkeypatch, "pending_projection_names")
        epoch, job_count = first.persistence._projection_replay_epoch, len(jobs)
        for step in range(10):
            _entry(first, scene.mine.id, 0.2 + step / 100)
            first.persistence._ensure_projection_replay()
            _settle(first.persistence)
        assert len(jobs) == job_count
        assert listings == []
        assert first.persistence._projection_replay_epoch == epoch
        assert _latched(first.persistence)
    finally:
        scene.release()
    assert scene.outcome == [None]
    assert _published(first, scene.run.id) == scene.revision
    assert _markers(first) == []


# LLM: 持有者放行后自己发表并撤销登记：已闩住服务的下一次入口点查到登记已撤销，清空锁忙记录且不重新武装；此后的入口
#   不再点查、不列举、不起作业（记录为空时热路径不做系统调用）。
# 函数用途: 验证持有者发表后锁忙记录清空，后续入口回到零开销。
def test_lock_busy_record_clears_after_holder_publishes(tmp_path, monkeypatch):
    jobs = _spy(monkeypatch, "replay_pending_projections")
    scene = _latch_behind_inflight_holder(tmp_path, monkeypatch, die_before_publish=False)
    first, run = scene.first, scene.run
    try:
        assert first.persistence._projection_replay_busy == frozenset({(run.id, scene.revision)})
    finally:
        scene.release()
    assert scene.outcome == [None]
    assert _markers(first) == []
    mine_revision = first.load(scene.mine.id).state_revision
    lstats = _spy(monkeypatch, "projection_pending_noted")
    listings = _spy(monkeypatch, "pending_projection_names")
    epoch, job_count = first.persistence._projection_replay_epoch, len(jobs)
    _entry(first, scene.mine.id, 0.5)
    _settle(first.persistence)
    expected = [(scene.mine.id, mine_revision), (run.id, scene.revision)]
    assert [args[1:] for args in lstats] == expected
    assert first.persistence._projection_replay_busy == frozenset()
    for step in range(5):
        _entry(first, scene.mine.id, 0.6 + step / 100)
        first.persistence._ensure_projection_replay()
        _settle(first.persistence)
    # 自身的上版待发表状态每次只读一次；已收敛的其它 run 不再点查。
    expected.extend((scene.mine.id, mine_revision + step + 1) for step in range(5))
    assert [args[1:] for args in lstats] == expected
    assert listings == []
    assert len(jobs) == job_count
    assert first.persistence._projection_replay_epoch == epoch
    assert _latched(first.persistence)


# LLM: 首存在 run_index 提交前中断，它的 pending 仍在：重放让给索引恢复（busy），这不是锁忙，不记入复核
#   记录；持创建门期间（索引恢复不会发生）服务闩住后的多次入口不点查、不列举、不起作业，没有空转。
# 函数用途: 验证让给索引恢复的 run 不进锁忙记录、不让入口空转。
def test_index_recovery_wait_is_not_recorded_and_entries_stay_quiet(tmp_path, monkeypatch):
    manager, _home = _manager(tmp_path)
    persistence = manager.persistence
    manager.create_run(goal="seed", thought="t", plan=["a"])
    marker, _run_id = _crash_initial_index_commit(manager, monkeypatch)
    jobs = _spy(monkeypatch, "replay_pending_projections")
    with manager.creation_guard():
        persistence._rearm_projection_replay()
        persistence._ensure_projection_replay()
        report = _settle(persistence)
        assert report == {"replayed": 0, "skipped": 0, "cleared": 0, "busy": 1, "errors": 0}
        assert _latched(persistence)
        assert getattr(persistence, "_projection_replay_busy", frozenset()) == frozenset()
        lstats = _spy(monkeypatch, "projection_pending_noted")
        listings = _spy(monkeypatch, "pending_projection_names")
        for _ in range(10):
            persistence._ensure_projection_replay()
        assert lstats == []
        assert listings == []
        assert len(jobs) == 1
    assert _markers(manager) == [marker]
