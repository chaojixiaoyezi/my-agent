"""工具未获准启动时，监控与预检应由原调度器保留原因，不能触发业务。"""
import json
import time
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.tooling.models import (
    BaseTool,
    EffectResolverPolicy,
    ToolAvailability,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from agent_py_agent.tests.test_scheduler_run_budget import OWNERS, _case
from agent_py_agent.tests.test_scheduler_runtime import _Backend


class _Probe(BaseTool):
    model_spec = ToolModelSpec("monitor_probe", "合成检查", {"type": "object", "properties": {}})

    def __init__(self, cause):
        self.cause = cause
        effect = "mutating" if cause == "write" else "read_only"
        self.runtime_policy = ToolRuntimePolicy(effect_resolver=EffectResolverPolicy(effect))
        self.execute = Mock(side_effect=AssertionError("拒绝后不应进入工具"))

    def availability(self):
        if self.cause in {"hidden", "unavailable"}:
            # 文案不是开关事实，既不能据此分类，也不能将它外发。
            return ToolAvailability.unavailable("disabled by synthetic_private_reason")
        return ToolAvailability.ready()


class _HiddenProbe(_Probe):
    hidden_when_unavailable = True


def _prepare(tmp_path, owner, *, precheck, cause, notices=True):
    agent, repo, job = _case(tmp_path, owner)
    agent.backend = _Backend()
    agent.config.enable_tools = False
    store = agent.conversation_store
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=agent.delivery_service)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store,
                                              "scheduler_service": agent.scheduler_service})
    name = "web_fetch" if cause == "network" else "monitor_probe"
    args = {"url": "https://synthetic.invalid/test"} if cause == "network" else {}
    rule = {"id": "check", "name": "合成检查", "schedule": job["schedule"], "use_llm": precheck}
    if precheck:
        rule.update(prompt="检查合成数据", precheck={"tool_name": name, "arguments": args})
    else:
        rule.update(tool={"name": name, "arguments": args})
    repo.update_job(job["job_id"], patch={"rules": [rule], "delivery": {"mode": "local"},
                                          "notice_policy": {"notify_on_failure": notices}},
                    expected_version=job["version"])
    if cause == "network":
        probe = agent.tools.tools[name]
        probe.resolver = Mock(side_effect=AssertionError("不应解析域名"))
        probe.raw_fetcher = Mock(side_effect=AssertionError("不应发送请求"))
        probe.execute = Mock(side_effect=AssertionError("不应进入工具"))
        path = agent.home_paths.owner_permissions_json
        data = json.loads(path.read_text())
        data["network"]["enabled"] = False
        path.write_text(json.dumps(data))
    else:
        probe = (_HiddenProbe if cause == "hidden" else _Probe)(cause)
        if cause != "absent":
            agent.tools.register(probe, live_gate="enable_plugins" if cause == "switch" else None)
        if cause == "policy":
            agent.tools.disabled_tool_names.add(name)
    return agent, scheduler, job["job_id"], probe


def _tick(agent, scheduler, job_id):
    repo, store = agent.scheduler_repository, agent.conversation_store
    run = repo.reserve_manual_run(job_id)
    now = max(time.time(), run["dispatch_after"]) + 1
    agent.scheduler_service.enqueue_ready_runs(now=now)
    wake = next(w for w in store.wakes.pending() if w.root_task_id == run["run_id"])
    scheduler.tick_thread(wake.thread_id, now=now)
    assert store.wakes.pending_one(wake.wake_signal_id) is None
    assert store.tasks.load(run["run_id"]).status == "abandoned"
    history, errors = repo.history(job_id=job_id)
    assert not errors and repo.get_active_run(run["run_id"]) is None
    updated = repo.get_job(job_id)
    assert updated["status"] == "active" and "precheck_checkpoint" not in updated["rules"][0]
    return next(row for row in history if row["run_id"] == run["run_id"])


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("precheck", [False, True], ids=["rule", "precheck"])
@pytest.mark.parametrize(("cause", "code", "why"), [
    ("network", "NETWORK_ACCESS_DISABLED", "重新开启"),
    ("absent", "TOOL_NOT_REGISTERED", "未登记"),
    ("hidden", "TOOL_NOT_REGISTERED", "未登记"),
    ("policy", "TOOL_NOT_ALLOWED", "权限"),
    ("switch", "TOOL_DISABLED", "开关"),
    ("unavailable", "TOOL_UNAVAILABLE", "不可用"),
])
def test_denial_closes_wake_with_scoped_reason(tmp_path, owner, precheck, cause, code, why):
    agent, scheduler, job_id, probe = _prepare(tmp_path, owner, precheck=precheck, cause=cause)
    row = _tick(agent, scheduler, job_id)
    assert (row["status"], row["error_code"]) == ("failed", code)
    assert why in row["error_message"] and "未执行" in row["error_message"]
    if precheck:
        observation = row["precheck_observation"]
        assert observation["tool_error_code"] == code and observation["effect_outcome"] == "not_started"
    if cause == "network":
        # 同因第二次不重复打扰，监控仍然活跃。
        assert _tick(agent, scheduler, job_id)["error_code"] == code
        probe.resolver.assert_not_called()
        probe.raw_fetcher.assert_not_called()
    probe.execute.assert_not_called()
    assert not agent.backend.prompts
    notice, = agent.delivery_service.sent
    assert why in notice and "暂停" in notice
    assert "synthetic_private_reason" not in str(row) + notice


@pytest.mark.parametrize("owner", OWNERS)
def test_precheck_never_runs_writing_action_even_with_notices_off(tmp_path, owner):
    agent, scheduler, job_id, probe = _prepare(tmp_path, owner, precheck=True, cause="write", notices=False)
    row = _tick(agent, scheduler, job_id)
    assert (row["status"], row["error_code"]) == ("failed", "WRITE_FORBIDDEN")
    assert "只读" in row["error_message"] and "未执行" in row["error_message"]
    assert not agent.backend.prompts and not agent.delivery_service.sent
    probe.execute.assert_not_called()


@pytest.mark.parametrize("owner", OWNERS)
def test_disabled_switch_does_not_mask_snapshot_errors(tmp_path, monkeypatch, owner):
    agent, scheduler, job_id, probe = _prepare(tmp_path, owner, precheck=False, cause="switch")
    assert _tick(agent, scheduler, job_id)["error_code"] == "TOOL_DISABLED"
    snapshot = agent.tools.runtime_snapshot

    def broken(**kwargs):
        if kwargs.get("allowed_tools") == ["monitor_probe"]:
            raise ValueError("synthetic snapshot failure")
        return snapshot(**kwargs)

    monkeypatch.setattr(agent.tools, "runtime_snapshot", broken)
    with pytest.raises(ValueError, match="synthetic snapshot failure"):
        _tick(agent, scheduler, job_id)
    probe.execute.assert_not_called()
