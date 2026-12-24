"""B5A-S4：终态投影车道的本进程终态写前唤醒、派发出错时按退避等待、控制车道参数说明归位。

- T5A-11：终态投影车道像输入对账车道（T4-15）一样登记 record_canonical_change 的终态唤醒。事件中心关闭（ring=0）时，
  空载退避中的车道不再盲等到封顶（最长 30 秒）；事件中心开启时，没有另发 hub("terminal") 的本进程终态写入也能唤醒它。
  停止时一并叫醒在终态唤醒事件上等待的车道，车道退出后注销钩子。
- T5A-30：事件中心开启时，派发持续出错仍按退避等待（max(兜底间隔, 退避)），不再每个兜底间隔重试一次。
- 随包 YAML 里控制车道的说明被 gateway_worker_idle_retire_seconds 隔开，参数中心把它算进了空闲退出秒数的说明。
"""
from __future__ import annotations

import threading
import time

import pytest

from agent_py_agent.agent.gateway_parts import recovery_pending_index as pending
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_event_hub import (
    RequestEventHub,
    bind_hub,
    unbind_hub,
)
from agent_py_agent.agent.settings.parameter_registry import _yaml_descriptions
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loop_backoff import IdleBackoff, LaneIdle

# 车道一步返回的推迟秒数：远长于用例等待，车道只能靠唤醒提前跑下一步。
_LONG_LANE_WAIT_SECONDS = 30.0
# 事件中心兜底轮询间隔（秒），与 D-5 的 auto 上限一致。
_FALLBACK_POLL_SECONDS = 2.0


def _paths(tmp_path):
    paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    paths.root.mkdir(parents=True)
    return paths


def _hub(**kwargs):
    return RequestEventHub(ring_events=64, topic_capacity=8, subscribers_per_topic=4, idle_seconds=60, **kwargs)


def _until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


# LLM: 派发器只装终态投影段的空载档位（已退避四档）；终态在库里，唤醒只让车道立刻跑一步，档位由那一步自己决定。
# 函数用途: 跑一条终态投影车道，断言本进程终态写前登记唤醒它、停止及时、退出后注销钩子。
def _assert_terminal_write_wakes_projection_lane(paths):
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher.paths = paths
    dispatcher._projection_idle_backoff = idle = IdleBackoff()
    for _ in range(4):
        idle.next_wait(LaneIdle(0.75))
    lanes = gateway_loops._DispatcherMaintenanceLanes(dispatcher)
    steps = []
    worker = threading.Thread(target=lanes._run, daemon=True, args=(
        gateway_loops._PROJECTION_SITE, lambda: steps.append(time.monotonic()) or _LONG_LANE_WAIT_SECONDS))
    worker.start()
    try:
        assert _until(lambda: len(steps) == 1)
        time.sleep(0.3)
        assert idle.idle_streak == 4
        written = time.monotonic()
        pending.record_canonical_change(paths.root / "requests" / "terminal" / "fresh.json")
        assert _until(lambda: len(steps) >= 2), "本进程终态写前登记应唤醒退避中的终态投影车道"
        assert steps[1] - written < 2.0
        assert idle.idle_streak == 4, "有没有新欠账由这一步自己判断，档位不凭提示复位"
    finally:
        stopped = time.monotonic()
        lanes.stop(5)
        worker.join(5)
    assert not worker.is_alive() and time.monotonic() - stopped < 2.0, "停止要叫醒正在等待的终态投影车道"
    assert not pending._CHANGE_WAKERS.get((str(paths.root), "terminal")), "车道退出后注销唤醒钩子"


def test_terminal_write_wakes_the_backed_off_projection_lane_without_an_event_hub(tmp_path):
    _assert_terminal_write_wakes_projection_lane(_paths(tmp_path))


def test_terminal_write_without_a_hub_publish_still_wakes_the_projection_lane(tmp_path):
    paths = _paths(tmp_path)
    hub = _hub()
    bind_hub(paths, hub)
    try:
        _assert_terminal_write_wakes_projection_lane(paths)
    finally:
        unbind_hub(paths, hub)
        hub.close()


# 类用途: 记录每次等待时长的停止事件替身：等够 limit 次就置位，不真的睡。
class _RecordingStop:
    def __init__(self, limit):
        self.waits = []
        self.limit = limit

    def is_set(self):
        return len(self.waits) >= self.limit

    def wait(self, seconds):
        self.waits.append(round(float(seconds), 6))
        return self.is_set()


# 类用途: 每次 tick 都抛错的派发者替身，带真实的出错退避。
class _FailingDispatcher:
    def __init__(self, paths):
        self.paths = paths
        self.backoff = gateway_loops.LoopErrorBackoff()
        self.tick_failed = False

    def tick(self):
        raise RuntimeError("fixture: dispatch keeps failing")


def test_dispatch_failures_keep_backing_off_with_an_event_hub(tmp_path, capsys):
    paths = _paths(tmp_path)
    hub = _hub(fallback_poll_seconds=_FALLBACK_POLL_SECONDS)
    bind_hub(paths, hub)
    stop = _RecordingStop(limit=8)
    try:
        gateway_loops._run_request_dispatch(_FailingDispatcher(paths), stop)
    finally:
        unbind_hub(paths, hub)
        hub.close()
    # 退避 0.2 起翻倍；兜底间隔只作下限。撤修复：全是 2.0。
    assert stop.waits == [2.0, 2.0, 2.0, 2.0, 3.2, 6.4, 12.8, 25.6]


@pytest.mark.parametrize("key,starts", [
    ("gateway_worker_idle_retire_seconds", "Gateway 的 HTTP、模型、工具及请求执行线程空闲"),
    ("gateway_http_control_lane_workers", "控制请求的VIP快速车道"),
], ids=["idle_retire", "control_lane"])
def test_control_lane_description_sits_with_its_own_key(key, starts):
    description = _yaml_descriptions()[key]
    assert description.startswith(starts), description
    if key == "gateway_http_control_lane_workers":
        assert "/stop" in description and "范围0..128" in description
    else:
        assert "快速车道" not in description
