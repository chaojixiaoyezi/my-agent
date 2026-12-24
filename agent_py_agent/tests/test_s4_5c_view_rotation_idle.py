"""S4-5c：读视图维护的 owner 轮转空载退避。

空载诊断（6 个 owner 预热后无客户端 240 s）里 gateway-lock-sidecar-sweep 线程每 0.5 s 访问一个 owner：解析 owner home、
打开会话库、两片列表投影刷新（各一次写事务 + 2 条身份抽查），约 270 次 Python 文件系统调用/s，空载 syscall 的最大来源。

锁定：
- 一次访问只有在跑过的每一片都返回 coverage=complete、且投影标记与上次访问同一 owner 时相同才算无事；首访、外部写者
  改动、写穿发布、片失败/提交被拒/忙锁、拿不到结果、被要求停止都算有活；
- 停顿按整轮取证：连续无事的步数达到一整轮（磁盘发现至少绕回一次）才停顿一次，停顿从 0.5 s 倍增到 30 s 封顶，
  每次停顿都要重新走完一整轮；任一步有活清零；
- 只有 owner 轮转被门控，读视图维护仍每拍执行；
- 本进程定位投影发布失败立即唤醒退避中的轮转；车道线程退出时注销钩子。
"""
from __future__ import annotations

import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import session_list_index as list_index
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
from agent_py_agent.agent.gateway_parts import owner_conversation_store, read_views
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    resolve_owner_home_location,
)
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loop_backoff import (
    GATEWAY_IDLE_BACKOFF_CAP_SECONDS,
    GATEWAY_IDLE_BACKOFF_JITTER_PERCENT,
)

CADENCE = gateway_loops._LOCK_SIDECAR_SLICE_PAUSE_SECONDS
LOW = 1.0 - GATEWAY_IDLE_BACKOFF_JITTER_PERCENT / 100.0


def _store(home, identity):
    owner = resolve_owner_home_location(home.root, identity)
    return ConversationStore(runtime_paths_for_agent(None, owner.owner_home_dir, owner)["conversation_workspace"])


def _maintenance(tmp_path):
    home = home_paths(tmp_path / "home")
    base = _store(home, OwnerIdentity.local_main())
    agent = SimpleNamespace(home_paths=home, conversation_store=base,
                            config=SimpleNamespace(retention_scan_slice_ms=250))
    views = gateway_loops._GatewayViewMaintenance(SimpleNamespace(agent=agent),
                                                  gateway_paths_from_root(tmp_path / "gateway"))
    return views, base


def _task(store, prompt):
    return store.session_tasks.create(SessionTaskDraft("source", "target", prompt))


def _settle(views, store, owner, stop, attempts=8):
    for _ in range(attempts):
        if views._refresh_store(store, owner, stop):
            return True
    return False


def test_visit_is_idle_only_when_complete_and_unchanged(tmp_path):
    views, store = _maintenance(tmp_path)
    stop = threading.Event()
    owner = "local/main"
    first = _task(store, "first")
    assert views._refresh_store(store, owner, stop) is False, "首访没有上次标记：有活"
    assert _settle(views, store, owner, stop), "投影追平且两次访问之间无变化：无事"
    assert views._refresh_store(store, owner, stop) is True
    _task(store, "second")
    assert views._refresh_store(store, owner, stop) is False, "写穿发布推进了投影水位：本步算有活"
    assert _settle(views, store, owner, stop)
    store.session_tasks._path(first.task_id).unlink()
    assert views._refresh_store(store, owner, stop) is False, "外部写者直达规范记录：目录戳变化"
    assert _settle(views, store, owner, stop)
    stop.set()
    assert views._refresh_store(store, owner, stop) is False, "被要求停止：没跑完，不是证明"


def test_owner_rotation_keeps_distinct_bounded_proofs(tmp_path, monkeypatch):
    views, local = _maintenance(tmp_path)
    feishu_user = _store(views.home, OwnerIdentity.provider_user("feishu", "main"))
    feishu_group = _store(views.home, OwnerIdentity.provider_group("feishu", "main"))
    monkeypatch.setattr(gateway_loops, "_GATEWAY_VIEW_MARKS_MAX_COUNT", 2)
    stop = threading.Event()

    assert _settle(views, local, "main", stop)
    assert _settle(views, feishu_user, "main", stop)
    for _ in range(3):
        assert views._refresh_store(local, "main", stop)
        assert views._refresh_store(feishu_user, "main", stop)
    assert _settle(views, feishu_group, "main", stop)
    assert len(views._view_marks) == 2
    assert views._refresh_store(feishu_user, "main", stop)
    assert not views._refresh_store(local, "main", stop)


@pytest.mark.parametrize("failure", ["refused", "blocking", "busy", "error", "no-result"])
def test_failed_or_unprovable_slice_is_not_idle(tmp_path, monkeypatch, failure):
    views, store = _maintenance(tmp_path)
    stop = threading.Event()
    owner = "local/main"
    _task(store, "seed")
    assert _settle(views, store, owner, stop)

    def commit(_control, operation, **_kwargs):
        if failure == "refused":
            raise gateway_loops.BackgroundCommitRefused("handoff")
        if failure == "blocking":
            raise BlockingIOError("lock busy")
        if failure == "busy":
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
        if failure == "error":
            raise OSError("boom")
        operation()
        return None

    monkeypatch.setattr(gateway_loops, "_commit_gateway_background", commit)
    assert views._refresh_store(store, owner, stop) is False
    assert views._refresh_store(store, owner, stop) is False, "失败不会因为与上次失败相同而变成无事"


def test_refresh_owner_errors_are_work_and_missing_root_is_nothing_to_do(tmp_path, monkeypatch):
    views, _store_ = _maintenance(tmp_path)
    stop = threading.Event()
    ghost = OwnerIdentity.local_user("ghost")
    assert views._refresh_owner(ghost, stop) is True, "会话库根不存在：原本就不维护，算无事"

    def broken(*_args, **_kwargs):
        raise PermissionError("owner quarantined")

    monkeypatch.setattr(gateway_loops, "resolve_owner_home_location", broken)
    assert views._refresh_owner(ghost, stop) is False, "解析/准入抛错算有活"


def test_pause_needs_a_whole_verified_rotation_and_resets_on_work(tmp_path):
    views, _ = _maintenance(tmp_path)
    views._active_cycle, views._discovered_cycle = 2, 3
    rotation = 9
    assert all(views._owner_pause(True) == 0.0 for _ in range(rotation - 1)), "一整轮取证之前不停顿"
    assert views._owner_pause(True) == pytest.approx(CADENCE), "第一次停顿等于平常节拍"
    pauses = []
    for _ in range(8):
        assert all(views._owner_pause(True) == 0.0 for _ in range(rotation - 1)), "每次停顿后都要重新走完一整轮"
        pauses.append(views._owner_pause(True))
    assert CADENCE * 2 * LOW - 1e-9 <= pauses[0] <= CADENCE * 2 + 1e-9
    assert all(later >= earlier * LOW for earlier, later in zip(pauses, pauses[1:]))
    assert max(pauses) <= GATEWAY_IDLE_BACKOFF_CAP_SECONDS + 1e-9
    assert pauses[-1] >= GATEWAY_IDLE_BACKOFF_CAP_SECONDS * LOW - 1e-9
    for _ in range(rotation - 1):
        views._owner_pause(True)
    assert views._owner_pause(False) == 0.0, "有活：清零证明与退避"
    assert all(views._owner_pause(True) == 0.0 for _ in range(rotation - 1))
    assert views._owner_pause(True) == pytest.approx(CADENCE), "有活之后从平常节拍重新倍增"
    views._discovered_cycle = None
    assert all(views._owner_pause(True) == 0.0 for _ in range(60)), "磁盘发现没绕回过：轮长未知，不停顿"


def test_tick_gates_only_the_owner_rotation_and_wakes_on_event(tmp_path, monkeypatch):
    views, _ = _maintenance(tmp_path)
    calls = {"views": 0, "owner": 0}

    def maintain(_paths, **_kwargs):
        calls["views"] += 1

    def owner_step(_stop):
        calls["owner"] += 1
        return True

    monkeypatch.setattr(read_views, "maintain_gateway_read_views", maintain)
    views._tick_owner = owner_step
    views._discovered_cycle = 1
    stop = threading.Event()

    def tick():
        views._next_tick = 0.0
        views.tick(stop)

    for _ in range(3 * 6):
        tick()
    assert calls["owner"] < 3 * 6, "整轮证明后 owner 轮转进入停顿"
    assert calls["views"] == 3 * 6, "读视图维护仍每拍执行"
    views._owner_next = time.monotonic() + 3600
    before = calls["owner"]
    tick()
    assert calls["owner"] == before, "停顿中不跑 owner 轮转"
    views._owner_wake.set()
    tick()
    assert calls["owner"] == before + 1, "唤醒后立即跑一步"
    assert views._settled_ticks == 1 and views._owner_idle.idle_streak == 0, "唤醒清空证明与退避档位"


def test_rotation_lengths_follow_registry_and_discovery_wrap(tmp_path):
    views, base = _maintenance(tmp_path)
    home = views.home
    for name in ("alice", "bob"):
        _task(_store(home, OwnerIdentity.local_user(name)), "seed")
    stop = threading.Event()
    for _ in range(3 * 4):
        views._tick_owner(stop)
    assert views._active_cycle == 0, "活跃表为空"
    expected, cursor = 0, None
    while True:
        page = gateway_loops.discover_owner_home_page(
            home.owners_dir, limit=gateway_loops._OWNER_MAINTENANCE_PAGE_OWNERS_COUNT, after_cursor=cursor)
        expected += len(page.targets)
        cursor = page.next_cursor
        if cursor is None:
            break
    assert expected >= 2 and views._discovered_cycle == expected, "磁盘发现绕回一次后记下整轮 owner 数"


def test_in_process_publish_failure_wakes_the_backed_off_rotation(tmp_path, monkeypatch):
    views, store = _maintenance(tmp_path)
    task = _task(store, "seed")
    index = store.session_tasks._list_index()
    unregister = views.register_wakers()
    try:
        def broken(self, *_args, **_kwargs):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(list_index.SessionListIndex, "_publish_projection", broken)
        monkeypatch.setattr(list_index.SessionListIndex, "_rt_publish", broken)
        with pytest.raises(sqlite3.OperationalError):
            index.publish(store.session_tasks._path(task.task_id))
        assert views._owner_wake.is_set(), "发布失败（投影没跟上）立即唤醒"
        monkeypatch.undo()
        views._owner_wake.clear()
        index.publish(store.session_tasks._path(task.task_id))
        assert not views._owner_wake.is_set(), "成功的写穿发布不需要维护"
    finally:
        unregister()
    unregister()
    assert views._owner_wake.set not in list_index._PUBLISH_FAILURE_WAKERS


def test_sweeper_thread_registers_and_unregisters_the_waker(tmp_path):
    views, _ = _maintenance(tmp_path)
    paths = views.paths
    paths.root.mkdir(parents=True)
    sweeper = gateway_loops._LockSidecarSweeper(paths)
    stop = threading.Event()
    worker = threading.Thread(target=gateway_loops._run_lock_sidecar_sweeper, args=(stop, sweeper, views), daemon=True)
    worker.start()
    deadline = time.monotonic() + 5
    while views._owner_wake.set not in list_index._PUBLISH_FAILURE_WAKERS and time.monotonic() < deadline:
        time.sleep(0.01)
    assert views._owner_wake.set in list_index._PUBLISH_FAILURE_WAKERS
    stop.set()
    worker.join(5)
    assert not worker.is_alive()
    assert views._owner_wake.set not in list_index._PUBLISH_FAILURE_WAKERS, "线程退出后注销"


def test_refresh_contract_results_are_what_the_proof_reads(tmp_path):
    # 证明读取的是 refresh_page 的原返回值：仅保留的会话任务投影要带 coverage/generation/publication_position。
    views, store = _maintenance(tmp_path)
    _task(store, "seed")
    seen = []
    owner_conversation_store.refresh_owner_conversation_views(
        store, config=views.config, run_slice=lambda operation: seen.append(operation()), stop_requested=lambda: False,
    )
    assert len(seen) == 1
    assert all({"coverage", "generation", "publication_position"} <= set(row) for row in seen)
