"""后台唤醒的原生工具表按线程状态（regime）组成：同一状态下连续唤醒逐字相同，状态变化才增减状态工具。

Qwen 类模板把 tools 渲染在提示最前面；后台唤醒的工具表若随唤醒原因变化，每次唤醒都从第 0 个 token 起错过前缀缓存。
这里走真实 BackgroundMainAgentRuntime（唤醒信封与生产同形），只把供应商传输换成记录请求的替身。
"""
from __future__ import annotations

import itertools
import json
import re
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import http
from agent_py_agent.agent.conversation import FakeDeliveryService, tool_discovery
from agent_py_agent.agent.conversation.background_tool_policy import (
    BackgroundToolPolicyRequest,
    background_initially_presented_tools,
    background_tool_policy_decision,
)
from agent_py_agent.agent.conversation.goal_runtime import raise_goal_continuation_wake
from agent_py_agent.agent.conversation.runtime import (
    BackgroundMainAgentRuntime,
    _progress_policy_run_reason,
    _progress_policy_wake_payload,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.subagents.role_templates import DIRECT_CHILD_CONTROL_TOOLS
from agent_py_agent.tests.test_cache_prefix_regression import CROSS_TURN_HIT_FLOOR, _environment
from agent_py_agent.tests.test_session_task_real_chain import _agent_config, _select_scripted_model

_TASK_ID = "task-regime"
_GOAL_TOOLS = frozenset({"get_goal", "update_goal"})
_CHILD_TOOLS = frozenset({*DIRECT_CHILD_CONTROL_TOOLS, "manage_handoff_board"})


# 类用途: 供应商传输替身：照实回答原生工具能力探针，其余请求记下 payload 后用一段文本收尾。
class _RecordingWire:
    def __init__(self) -> None:
        self.payloads: list[dict] = []
        self._ids = itertools.count(1)

    # 函数用途: 替换 backends.http.post_json；探针回同一 nonce 的工具调用，普通请求回 stop。
    def __call__(self, request) -> dict:
        payload = json.loads(json.dumps(request.payload))
        names = [str((row.get("function") or {}).get("name") or "") for row in payload.get("tools") or []]
        if names == ["my_agent_capability_probe"]:
            nonce = re.search(r"nonce ([0-9a-f]+)", json.dumps(payload, ensure_ascii=False))
            call = {"id": f"probe-{next(self._ids)}", "type": "function", "function": {
                "name": "my_agent_capability_probe", "arguments": json.dumps({"nonce": nonce.group(1) if nonce else ""})}}
            message = {"role": "assistant", "content": None, "tool_calls": [call]}
            return {"id": "probe", "object": "chat.completion", "created": 1, "model": payload.get("model"),
                    "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11}}
        self.payloads.append(payload)
        return {"id": f"turn-{len(self.payloads)}", "object": "chat.completion", "created": 1,
                "model": payload.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "已处理。"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 5, "total_tokens": 1005}}


# 类用途: 一个真实 owner 的单线程后台环境：真实 SimpleAgent、会话存储、子代理账本与后台运行时。
class _Case:
    def __init__(self, tmp_path, monkeypatch) -> None:
        self.wire = _RecordingWire()
        monkeypatch.setattr(http, "post_json", self.wire)
        config = _agent_config(tmp_path)
        self.agent = SimpleAgent(config, tmp_path / "root")
        _select_scripted_model(self.agent, config)
        self.store = self.agent.conversation_store
        self.owner = self.agent.home_paths.owner_id
        self.thread = self.store.threads.get_or_create({
            "canonical_user_id": self.owner, "channel": "chat", "channel_conversation_id": "regime",
            "channel_user_id": self.owner,
        })
        self.store.tasks.bind({"thread_id": self.thread.thread_id, "task_id": _TASK_ID, "goal": "资料整理",
                               "status": "active"})
        self.runtime = BackgroundMainAgentRuntime(agent=self.agent, store=self.store, channels=FakeDeliveryService())
        self.goal = None

    # 函数用途: 为根任务设立 active goal（线程状态变化：目标设立）。
    def set_goal(self) -> None:
        self.goal = self.store.goals.create({"thread_id": self.thread.thread_id, "objective": "持续推进资料整理",
                                             "task_id": _TASK_ID})

    # 函数用途: 结束 goal（线程状态变化：目标结束）。
    def complete_goal(self) -> None:
        self.store.goals.update({"thread_id": self.thread.thread_id, "goal_id": self.goal.goal_id,
                                 "status": "complete"})
        self.goal = None

    # 函数用途: 在根任务下登记一个真实子代理运行（线程状态变化：出现子代理）。
    def add_child(self) -> str:
        repo = self.agent.subagents.runtime_db
        task = repo.create_task(owner_id=self.owner, thread_id=self.thread.thread_id, conversation_task_id=_TASK_ID)
        task_run = repo.create_task_run(task_id=task["task_id"])
        repo.create_agent_run(task_run_id=task_run["task_run_id"], run_id=_TASK_ID, role="main")
        child = self.agent.subagents.create_run(goal="整理一份子资料", thought="", plan=["整理"], parent_id=_TASK_ID,
                                                root_id=_TASK_ID, depth=1, allowed_tools=["read_file"])
        return child.id

    # LLM: 唤醒参数与生产同形：wake 队列信封按 _run_wake_signal 的字段与原因映射，进度续跑片按进度策略同一构造函数。
    # 函数用途: 执行一次后台唤醒，返回本次运行第一次模型请求的 payload。
    def wake(self, reason: str, *, summary: str = "需要主代理处理的事件。", source_agent_id: str = "") -> dict:
        current = time.time()
        if reason == "scheduled_progress_report":
            policy = self.store.progress.create({"thread_id": self.thread.thread_id, "task_id": _TASK_ID,
                                                 "interval_seconds": 600, "now": current})
            kwargs = {"thread_id": policy.thread_id, "task_id": policy.task_id,
                      "reason": _progress_policy_run_reason(policy), "route_channel": policy.route_channel,
                      "route_target": policy.route_target, "now": current,
                      "wake_signal": _progress_policy_wake_payload(policy)}
        else:
            if reason == "thread_goal_continue":
                signal = raise_goal_continuation_wake(self.store, self.goal, now=current)
            else:
                urgent = reason == "urgent_wake_signal"
                signal = self.store.wakes.raise_signal({
                    "thread_id": self.thread.thread_id, "root_task_id": _TASK_ID,
                    "reason": "" if urgent else reason, "urgency": "urgent" if urgent else "normal",
                    "summary": summary, "source_agent_id": source_agent_id,
                    "dedupe_key": f"regime:{reason}:{current}", "now": current,
                })
            run_reason = signal.reason or ("urgent_wake_signal" if signal.urgency == "urgent" else "wake_signal")
            kwargs = {"thread_id": signal.thread_id, "task_id": signal.root_task_id, "reason": run_reason,
                      "route_channel": "internal", "route_target": "", "now": current, "wake_signal": signal}
        start = len(self.wire.payloads)
        self.runtime.run_once(kwargs)
        assert len(self.wire.payloads) > start, reason
        return self.wire.payloads[start]


# 函数用途: 原生 tools 的逐字序列化（成员、顺序、schema 全部计入）。
def _tools_json(payload: dict) -> str:
    return json.dumps(payload.get("tools") or [], ensure_ascii=False)


# 函数用途: 系统消息的逐字序列化（含"另有 N 个工具未展开"目录提示），它与 tools 一起构成稳定前缀。
def _system_json(payload: dict) -> str:
    return json.dumps([message for message in payload.get("messages") or [] if message.get("role") == "system"],
                      ensure_ascii=False)


# 函数用途: 按名索引本次请求的工具定义。
def _tools_by_name(payload: dict) -> dict[str, str]:
    return {str(row["function"]["name"]): json.dumps(row, ensure_ascii=False) for row in payload.get("tools") or []}


# LLM: 验收不变式：同一线程、同一状态（active goal + 子代理）下，子代理结束→进度续跑→紧急事件→goal 续跑四次唤醒的
#   原生 tools 与系统消息逐字相同；其中一次唤醒正文提到 workflow/脚本，宿主合成的正文不改变工具表。
# 函数用途: 锁住后台工具表只随线程状态而非唤醒原因变化，并核对展示名都在本状态的授权目录内。
def test_one_regime_wake_sequence_presents_identical_tools_and_system(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    case.set_goal()
    child_id = case.add_child()
    payloads = [
        case.wake("subagent_runner_finished", summary="子代理已完成 workflow 与脚本整理，结果待整合。",
                  source_agent_id=child_id),
        case.wake("scheduled_progress_report"),
        case.wake("urgent_wake_signal"),
        case.wake("thread_goal_continue"),
    ]
    assert "workflow 与脚本" in json.dumps(payloads[0]["messages"], ensure_ascii=False)
    tools = [_tools_json(payload) for payload in payloads]
    assert tools[1:] == tools[:1] * 3, [sorted(_tools_by_name(payload)) for payload in payloads]
    assert [_system_json(payload) for payload in payloads[1:]] == [_system_json(payloads[0])] * 3
    names = set(_tools_by_name(payloads[0]))
    assert names >= _GOAL_TOOLS and "list_agents" in names
    allowed = set(background_tool_policy_decision(case.agent.config, BackgroundToolPolicyRequest(
        reason="urgent_wake_signal", active_goal=True, goal_subagent_phase="subagents_active",
    )).allowed_tools)
    assert names <= allowed | {"tool_search"}, sorted(names - allowed)


# LLM: 状态变化才增减成员：无目标无子代理 → 设立目标 → 出现子代理 → 目标结束；每步只增减对应状态工具，
#   其余工具的定义与相对次序不变；同一状态下再唤醒一次逐字相同。
# 函数用途: 锁住状态工具的增减边界，防止唤醒原因或其它事实混入工具表变化。
def test_regime_changes_add_and_remove_exactly_the_regime_tools(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    plain = case.wake("urgent_wake_signal")
    assert _tools_json(case.wake("urgent_wake_signal")) == _tools_json(plain)
    case.set_goal()
    with_goal = case.wake("urgent_wake_signal")
    case.add_child()
    with_child = case.wake("urgent_wake_signal")
    assert _tools_json(case.wake("urgent_wake_signal")) == _tools_json(with_child)
    case.complete_goal()
    goal_closed = case.wake("urgent_wake_signal")

    # 函数用途: 断言 after 相对 before 恰好增加 added、恰好去掉 removed，其余定义与次序不变。
    def assert_step(before: dict, after: dict, *, added=frozenset(), removed=frozenset()) -> None:
        old, new = _tools_by_name(before), _tools_by_name(after)
        assert set(new) - set(old) == set(added), sorted(set(new) ^ set(old))
        assert set(old) - set(new) == set(removed), sorted(set(new) ^ set(old))
        kept = [name for name in old if name in new]
        assert [name for name in new if name in old] == kept
        assert {name: new[name] for name in kept} == {name: old[name] for name in kept}

    assert_step(plain, with_goal, added=_GOAL_TOOLS)
    child_added = (_CHILD_TOOLS - set(_tools_by_name(with_goal))) & set(case.agent.tools.runtime_snapshot().available_tool_names)
    assert child_added
    assert_step(with_goal, with_child, added=child_added)
    assert_step(with_child, goal_closed, removed=_GOAL_TOOLS)


# LLM: 后台展示名不写回线程；某个后台已展示的收起类工具被前台回合写进线程（前台创作预载同一写口）后，
#   后台下一次唤醒成员不变，次序也不能因"已持久/未持久"而改变。
# 函数用途: 锁住后台工具表次序与线程持久化状态无关。
def test_background_order_ignores_whether_a_presented_name_is_persisted(tmp_path, monkeypatch):
    case = _Case(tmp_path, monkeypatch)
    case.set_goal()
    case.add_child()
    before = case.wake("urgent_wake_signal")
    names = list(_tools_by_name(before))
    assert "scripts" in names and names.index("scripts") > names.index("manage_requirement_provenance")
    foreground = SimpleNamespace(context_scope="default",
                                 task_attributes={"conversation_thread_id": case.thread.thread_id})
    tool_discovery.persist_turn_preloaded_tools(case.agent, foreground, {"scripts"})
    assert case.store.threads.require(case.thread.thread_id).loaded_tool_names == ("scripts",)
    after = case.wake("urgent_wake_signal")
    assert _tools_json(after) == _tools_json(before), list(_tools_by_name(after))


# LLM: 同一线程状态下，策略层对每种唤醒原因给出同一授权目录（含次序）与同一首轮展示集合。
# 函数用途: 在不启动模型的情况下锁住目录按状态组成，覆盖与状态一致的各类唤醒原因。
@pytest.mark.parametrize(("active_goal", "phase", "reasons"), [
    (True, "subagents_active",
     ("subagent_runner_finished", "scheduled_progress_report", "urgent_wake_signal", "thread_goal_continue")),
    (True, "subagents_terminal",
     ("subagent_runner_finished", "scheduled_progress_report", "urgent_wake_signal", "thread_goal_continue")),
    (True, "", ("scheduled_progress_report", "urgent_wake_signal", "thread_goal_continue", "wake_signal")),
    (False, "subagents_active", ("subagent_runner_finished", "scheduled_progress_report", "urgent_wake_signal")),
    (False, "", ("scheduled_progress_report", "urgent_wake_signal", "wake_signal")),
])
def test_policy_catalog_depends_on_thread_regime_not_wake_reason(active_goal, phase, reasons):
    decisions = []
    for reason in reasons:
        request = BackgroundToolPolicyRequest(reason=reason, wake_signal={"reason": reason},
                                              active_goal=active_goal, goal_subagent_phase=phase)
        decision = background_tool_policy_decision(request=request)
        decisions.append((decision.allowed_tools, background_initially_presented_tools(request)))
    assert decisions[1:] == decisions[:1] * (len(reasons) - 1), reasons
    allowed = set(decisions[0][0])
    assert (allowed >= _GOAL_TOOLS) is active_goal
    assert (allowed >= _CHILD_TOOLS) is bool(phase)
    assert "schedule" in allowed and "schedule" not in decisions[0][1]


# LLM: 工具发现缓存钉住时，前台提到"脚本"的回合不把创作工具塞进本缓存段的原生工具表：三轮首调 tools 逐字相同、
#   前缀照常命中；名字照记进线程发现史并按版本在下次 Compact 并入。关闭钉住时的粘性行为由 test_cache_sticky_turn_preloads 锁住。
# 函数用途: 锁住前台回合预载遵守 tool_discovery_cache_pin_enabled。
def test_pinned_foreground_authoring_preload_waits_for_compact(tmp_path, monkeypatch):
    from agent_py_agent.tests.test_generic_pin_discovery_wire import _declare_chat_evidence

    _declare_chat_evidence(monkeypatch)
    chain, simulator, scenario = _environment(tmp_path, monkeypatch)
    chain.agent.config.tool_discovery_cache_pin_enabled = True
    starts = []
    for prompt in ("SIM-TURN1 第一条：看一下工作区。", "SIM-TURN2 第二条：帮我写个脚本整理一下。",
                   "SIM-TURN3 第三条：最后确认一次。"):
        starts.append(len(simulator.calls))
        chain.ask("SIM", prompt)
    first = [_tools_json(scenario.payloads[index]) for index in starts]
    assert first[1:] == first[:1] * 2
    record = simulator.calls[starts[1]]
    assert record.hit_tokens >= CROSS_TURN_HIT_FLOOR * record.prompt_tokens, (record.hit_tokens, record.prompt_tokens)
    thread = chain.agent.conversation_store.threads.require(chain.threads["SIM"])
    assert not {"scripts", "skill_search"} & set(thread.loaded_tool_names)
    assert {"scripts", "skill_search"} <= set(thread.metadata["discovered_tool_history"])
    assert {"scripts", "skill_search"} <= set(tool_discovery.active_tools_for_compact(thread))
