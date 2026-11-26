"""T7-15：排队中的后台批次在开工前有成员被取消或被新启动接管时，只派工仍属于本次启动的成员，不连坐有效成员。"""
from __future__ import annotations

from types import SimpleNamespace

from agent_py_agent.agent.agent_core.orchestration.background import dispatch as background_dispatch
from agent_py_agent.agent.agent_core.orchestration.dispatch.params import DispatchParams
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.models import TaskStatus
from agent_py_agent.agent.subagents.runner_start import reserve_runner_start

_LAUNCH = "launch-t715"


# 类用途: 记录每次派工收到的成员过滤与预期执行轮，可按需让派工本身失败。
class _Agent:
    def __init__(self, manager, *, fail: bool = False):
        self.subagents = manager
        self.calls: list[DispatchParams] = []
        self.fail = fail

    # 函数用途: 记下派工参数；fail 时模拟派工本身出错。
    def dispatch_subagents(self, _router, _cfg, *, params):
        self.calls.append(params)
        if self.fail:
            raise RuntimeError("dispatch exploded")
        return SimpleNamespace(summary="ok", records=[])


# 函数用途: 建两个已预留执行轮、已标 launching 的同批 run，返回 (manager, agent, request, run_ids, attempts)。
def _queued_batch(tmp_path, *, fail: bool = False):
    manager = SubAgentManager(tmp_path / "runs", owner_home_dir=str(tmp_path / "owner"))
    run_ids = [manager.create_run(goal=f"批内成员 {index}").id for index in range(2)]
    attempts = {run_id: reserve_runner_start(manager, run_id) for run_id in run_ids}
    agent = _Agent(manager, fail=fail)
    request = background_dispatch._BackgroundDispatchRequest(
        agent, list(run_ids), _LAUNCH, object(), object(),
        DispatchParams(include_run_ids=list(run_ids), expected_attempt_ids=dict(attempts)),
    )
    assert background_dispatch.mark_background_start(request, status="launching") == []
    return manager, agent, request, run_ids, attempts


# 函数用途: 读出 run 的后台启动记录。
def _start(manager, run_id):
    return manager.load(run_id).attributes["background_start"]


# 函数用途: 把 run 改成已取消（排队期间被父代理取消）。
def _cancel(manager, run_id):
    manager.mutate(run_id, lambda task: setattr(task, "status", TaskStatus.CANCELLED.value))


# 函数用途: 同批一个成员在排队期间被取消，另一个照常派工并收尾为 finished；被取消的不进派工。
def test_cancelled_member_does_not_fail_its_queued_sibling(tmp_path):
    manager, agent, request, (valid, cancelled), attempts = _queued_batch(tmp_path)
    _cancel(manager, cancelled)
    background_dispatch._background_dispatch_worker(request)
    assert [(call.include_run_ids, call.expected_attempt_ids) for call in agent.calls] == [
        ([valid], {valid: attempts[valid]})]
    assert _start(manager, valid)["status"] == "finished"
    assert manager.load(cancelled).status == TaskStatus.CANCELLED.value
    assert _start(manager, cancelled)["status"] == "launching"


# 函数用途: 某成员已被更新的启动接管时不派工、也不改写那次新启动的记录；其余成员照常派工。
def test_member_taken_by_a_newer_launch_is_left_to_it(tmp_path):
    manager, agent, request, (taken, valid), attempts = _queued_batch(tmp_path)
    manager.mutate(taken, lambda task: task.attributes["background_start"].update(launch_id="launch-newer"))
    background_dispatch._background_dispatch_worker(request)
    assert [call.include_run_ids for call in agent.calls] == [[valid]]
    assert (_start(manager, taken)["launch_id"], _start(manager, taken)["status"]) == ("launch-newer", "launching")
    assert _start(manager, valid)["status"] == "finished"


# 函数用途: 成员的 running 标记因瞬时错误没写进去时不派工，并照原口径把它的启动记为 failed，留给监督重派。
def test_member_whose_running_mark_failed_is_recorded_failed(tmp_path, monkeypatch):
    manager, agent, request, (flaky, valid), _ = _queued_batch(tmp_path)
    real = manager.lifecycle.update_background_start

    # 函数用途: 只让 flaky 的 running 标记抛一次 I/O 错误，其余照常写入。
    def update(run_id, update, **options):
        if run_id == flaky and update.status == "running":
            raise OSError(5, "transient write failure")
        return real(run_id, update, **options)

    monkeypatch.setattr(manager.lifecycle, "update_background_start", update)
    background_dispatch._background_dispatch_worker(request)
    assert [call.include_run_ids for call in agent.calls] == [[valid]]
    assert (_start(manager, flaky)["status"], _start(manager, flaky)["error"]) == ("failed", "后台启动身份未确认，未进入派工")
    assert _start(manager, valid)["status"] == "finished"


# 函数用途: 全部成员都标记失败时不派工，也不改写已关闭成员的启动记录。
def test_batch_with_no_marked_member_is_not_dispatched(tmp_path):
    manager, agent, request, run_ids, _ = _queued_batch(tmp_path)
    for run_id in run_ids:
        _cancel(manager, run_id)
    background_dispatch._background_dispatch_worker(request)
    assert agent.calls == []
    assert [_start(manager, run_id)["status"] for run_id in run_ids] == ["launching", "launching"]


# 函数用途: 收窄后的派工本身出错时，只把真正送去派工的成员记为 failed。
def test_dispatch_failure_marks_only_the_dispatched_members(tmp_path):
    manager, agent, request, (valid, cancelled), _ = _queued_batch(tmp_path, fail=True)
    _cancel(manager, cancelled)
    background_dispatch._background_dispatch_worker(request)
    assert [call.include_run_ids for call in agent.calls] == [[valid]]
    assert _start(manager, valid)["status"] == "failed"
    assert "dispatch exploded" in _start(manager, valid)["error"]
    assert _start(manager, cancelled)["status"] == "launching"


# 函数用途: 收窄不修改原请求，也不改原派工参数对象。
def test_split_leaves_the_original_request_untouched(tmp_path):
    _, _, request, (first, second), attempts = _queued_batch(tmp_path)
    kept, unmarked = background_dispatch._split_unmarked_runs(request, {second})
    assert (kept.run_ids, kept.params.include_run_ids, kept.params.expected_attempt_ids) == (
        [first], [first], {first: attempts[first]})
    assert unmarked.run_ids == [second]
    assert request.run_ids == [first, second]
    assert request.params.include_run_ids == [first, second]
    assert kept.launch_id == unmarked.launch_id == _LAUNCH
