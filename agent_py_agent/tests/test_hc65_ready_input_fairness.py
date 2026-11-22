"""Gateway 等待代次与探针车道的确定性交错回归。"""

import json
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event, current_thread
from types import SimpleNamespace

from agent_py_agent.agent.concurrency.work_item_pool import ParkedFutureGroup
from agent_py_agent.agent.gateway_parts.queue_service import GatewayClaim
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations

_WAIT = 8


def _claim(root, name):
    path = root / name
    path.write_text(json.dumps({
        "id": name, "status": "processing", "execution_attempt_id": "attempt",
        "lease_epoch": 1, "lease_owner": "worker",
    }))
    return GatewayClaim(path, name, "attempt", 1, "worker")


class _HeldStart:
    """测试可控的模型启动片，保留真实调度器及物理完成通知。"""

    deadline = None
    model_call_id = "held-call"

    def __init__(self, entered, release):
        self.entered, self.release = entered, release
        self.worker = Future()
        self.started = False
        self.start_threads = []

    def start(self):
        self.start_threads.append(current_thread().name)
        self.entered.set()
        assert self.release.wait(_WAIT)
        self.started = True

    def notify_when_ready(self, wake):
        self.worker.add_done_callback(lambda _: wake())

    def try_result(self):
        return SimpleNamespace(guard_outcome=None) if self.worker.done() else None

    def exited(self):
        return self.worker.done()


def test_blocked_physical_start_uses_dedicated_probe_and_leaves_other_owner_runnable(tmp_path, monkeypatch):
    # 真实入口的持久 prepared 记录另有生产集成测试，此处只控制模型启动时序。
    from agent_py_agent.agent.gateway_parts import request_continuation

    monkeypatch.setattr(request_continuation, "_record_model_wait", lambda *_args, **_kwargs: "recorded")
    entered, release = Event(), Event()
    first = _HeldStart(entered, release)
    second = _HeldStart(Event(), Event())
    second.release.set()
    third = _HeldStart(Event(), Event())
    third.release.set()

    def steps(parked):
        return (yield parked)

    with (ThreadPoolExecutor(max_workers=1, thread_name_prefix="actual-body") as body,
          ThreadPoolExecutor(max_workers=2, thread_name_prefix="actual-ready") as ready):
        scheduler = GatewayRequestContinuations(body, max_running=1, ready_executor=ready, max_ready_running=2)
        claim = _claim(tmp_path, "first")
        result = scheduler.submit(claim, lambda: steps(first), owner_key="A")
        try:
            assert entered.wait(_WAIT)
            duplicate = scheduler.submit(claim, lambda: steps(third), owner_key="A")
            assert duplicate is result
            same_owner = scheduler.submit(_claim(tmp_path, "third"), lambda: steps(third), owner_key="A")
            independent = scheduler.submit(_claim(tmp_path, "second"), lambda: steps(second), owner_key="B")
            assert second.entered.wait(_WAIT)
            assert not third.entered.is_set()
            second.worker.set_result(None)
            assert independent.result(_WAIT).guard_outcome is None
            assert body.submit(lambda: 42).result(_WAIT) == 42
            assert not result.done()
        finally:
            release.set()
            for parked in (first, second, third):
                if not parked.worker.done():
                    parked.worker.set_result(None)
        assert result.result(_WAIT).guard_outcome is None
        assert same_owner.result(_WAIT).guard_outcome is None
        assert scheduler.drain().result(_WAIT) is None
    assert len(first.start_threads) == len(second.start_threads) == len(third.start_threads) == 1
    assert all(parked.start_threads[0].startswith("actual-ready") for parked in (first, second, third))


def test_obsolete_callback_cannot_requeue_current_park_generation(tmp_path, monkeypatch):
    claim = _claim(tmp_path, "recycled")
    parked_first = Future()
    parked_second = Future()
    first_group = ParkedFutureGroup((parked_first,))
    second_group = ParkedFutureGroup((parked_second,))
    wakes = []
    cleaned = []
    subscribed_twice = Event()
    second_probe_seen = Event()
    probe_count = 0

    def subscribe(_claim, group, wake):
        wakes.append(wake)
        if group is second_group:
            subscribed_twice.set()
        return lambda: cleaned.append(group)

    def steps():
        yield first_group
        yield second_group
        return "completed"

    original = second_group.ready

    def observed_ready():
        nonlocal probe_count
        probe_count += 1
        second_probe_seen.set()
        return original()

    monkeypatch.setattr(second_group, "ready", observed_ready)
    with ThreadPoolExecutor(max_workers=1) as body, ThreadPoolExecutor(max_workers=1) as ready:
        scheduler = GatewayRequestContinuations(body, max_running=1, ready_executor=ready,
                                               subscribe_parked=subscribe)
        result = scheduler.submit(claim, steps, owner_key="A")
        try:
            parked_first.set_result(None)
            assert subscribed_twice.wait(_WAIT) and second_probe_seen.wait(_WAIT)
            for _ in range(10):
                wakes[0]()
            # 已完成的旧 park 通知在新代次中既不改队列，也不进入探针。
            with scheduler._gate:
                assert not scheduler._ready
                assert probe_count == 1
            assert not result.done()
        finally:
            parked_second.set_result(None)
        assert result.result(_WAIT) == "completed"
        assert scheduler.drain().result(_WAIT) is None
    assert cleaned == [first_group, second_group]


def test_ready_pages_cover_overlapping_owner_heads_and_queue_without_skipping(tmp_path):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
    from agent_py_agent.agent.gateway_parts.request_ready_index import (
        pending_ready_change,
        select_ready_requests,
    )

    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    names = set()
    for i in range(320):
        # 最老 150 条同 owner。旧实现先拿 128 个 owner 首项，再跳过整页队列。
        user = "first" if i < 150 else f"user-{i}"
        payload = {"id": f"r-{i:03d}", "user_id": user, "channel": "chat", "created_at": i + 1}
        path = paths.inbox / f"{payload['id']}.json"
        names.add(path.name)
        with pending_ready_change(path, payload):
            path.write_text(json.dumps(payload))

    seen = set()
    cursor = None
    for _ in range(8):
        selected = select_ready_requests(paths.inbox, after=cursor)
        assert len(selected.candidates) <= 128
        seen.update(path.name for path, _ in selected.candidates)
        cursor = selected.cursor
        if cursor is None:
            break
    assert cursor is None
    assert seen == names


def test_history_wait_persists_outside_ready_lanes_until_stop_or_rearm(tmp_path):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
    from agent_py_agent.agent.gateway_parts.request_ready_index import (
        pending_ready_change,
        reconcile_ready_slice,
        select_ready_requests,
        waiting_history_page,
    )

    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    payload = {
        "id": "held", "route": {"worker": 3},
        "history_preparation_episode": {
            "schema_version": "gateway_history_preparation_episode.v1",
            "request_id": "held", "thread_id": "thread", "episode_id": "episode",
            "wait_generation": 1, "status": "waiting",
        },
    }
    path = paths.inbox / "held.json"
    projection = paths.root / "request-ready.sqlite3"
    assert waiting_history_page(paths.inbox) == ((), "")
    assert not projection.exists()

    def publish(revision):
        with pending_ready_change(path, revision):
            path.write_text(json.dumps(revision))

    # 旧文件仍由原写侧对账发现，等待观察不创库。
    path.write_text(json.dumps(payload))
    assert waiting_history_page(paths.inbox) == ((), "")
    assert not projection.exists()
    reconcile_ready_slice(paths.inbox)
    assert projection.is_file()
    # 即使原重试时间或审计窗口已过，也只出现在独立的等待页。
    assert not select_ready_requests(paths.inbox, now=10**12).candidates
    assert not select_ready_requests(paths.inbox, worker=3, now=10**12).candidates
    assert waiting_history_page(paths.inbox, limit=1) == (((path, payload),), "")

    publish(dict(payload, cancel_requested=True))
    assert select_ready_requests(paths.inbox).candidates[0][0] == path
    assert not waiting_history_page(paths.inbox)[0]
    active = dict(payload["history_preparation_episode"], status="active")
    publish(dict(payload, history_preparation_episode=active))
    assert select_ready_requests(paths.inbox, worker=3).candidates == ((path, {}),)
