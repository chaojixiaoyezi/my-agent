"""rel/20261208 F2 第 1 部分：定时续接派生编号还原原定时运行身份，后台目标按结构排除本次调度请求号。

全部走原 Agent/ConversationStore/SchedulerRepository/后台目标解析入口；模型 backend 为 echo，零网络、零模型调用。
派生编号用原 task_promotion._terminal_successor_task_id 在真实 Store 上生成。
local/main（TUI 线程）、飞书用户与飞书群 scoped owner 用同一断言。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.runtime import BackgroundRunRequest, _goal_runtime_context
from agent_py_agent.agent.conversation.task_promotion import _terminal_successor_task_id
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.scheduler.execution import execution_run, scheduled_local_delivery
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.settings import AgentConfig

_OWNERS = {
    "local_main": {},
    "feishu_user": {"my_agent_owner_provider": "feishu", "my_agent_owner_kind": "user",
                    "my_agent_owner_id": "ou_5a1c7f0e9d2b4c6a8e3f1d0b7c9a2e4f"},
    "feishu_group": {"my_agent_owner_provider": "feishu", "my_agent_owner_kind": "group",
                     "my_agent_owner_id": "oc_3b9e1d7a5c2f4e6b8a0d1c3e5f7a9b2d"},
}
_PROMPT = "核验合成资料"


# LLM: 每个 owner 建自己的来源线程：local/main 是 TUI 会话，飞书用户/群沿各自 scoped owner 的飞书会话。
# 函数用途: 建立定时任务并领取一次运行，返回运行线程与原根编号；派生 TaskLink 按原规则另建。
def _case(tmp_path, owner, *, mode="isolated", delivery=None):
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), enable_tools=False,
        memory_path="memory.jsonl", orphan_supervision_interval_seconds=0, **_OWNERS[owner]), tmp_path)
    store = agent.conversation_store
    owner_fields = {"owner_id": agent.home_paths.owner_id, "owner_home": str(agent.home_paths.owner_home_dir),
                    "cwd": str(tmp_path), "now": 900}
    if owner == "local_main":
        origin = {"canonical_user_id": "local-user", "channel": "tui", "channel_conversation_id": "session-main",
                  "channel_user_id": "local-user"}
    else:
        actor = _OWNERS[owner]["my_agent_owner_id"] if owner == "feishu_user" else "ou_a"
        chat = _OWNERS[owner]["my_agent_owner_id"] if owner == "feishu_group" else "oc_a"
        origin = {"canonical_user_id": actor, "channel": "feishu", "channel_user_id": actor,
                  "channel_conversation_id": chat}
    thread = store.threads.get_or_create({**origin, **owner_fields})
    other = store.threads.get_or_create({**origin, **owner_fields, "channel_conversation_id": "session-other"})
    job = agent.scheduler_repository.create_job(SchedulerJobCreateRequest(
        name="派生续接合成检查", prompt=_PROMPT, thread_id=thread.thread_id,
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": 1000, "timezone": "UTC"},
        execution={"mode": mode}, delivery=delivery, now=900,
    ))[0]
    agent.scheduler_service.enqueue_ready_runs(now=1000)
    claim = agent.scheduler_service.claim_wake(store.wakes.pending()[0], now=1000).claim
    assert claim is not None and claim.run_id.startswith("srun_")
    run_thread = str(claim.run["thread_id"])
    assert run_thread != other.thread_id
    return SimpleNamespace(agent=agent, store=store, job=job, root=claim.run_id, thread_id=run_thread,
                           other_thread_id=other.thread_id)


# LLM: 原根 TaskLink 已占当前目录，换目录续作时原规则派生 {根}-continue-<8hex>；同请求回访另得 -visit-2。
# 函数用途: 在真实运行线程上登记一个仍为 active 的派生续接 TaskLink，返回其编号。
def _bind_derived(case, *, visit=False):
    derived = _terminal_successor_task_id(case.store, case.thread_id, base_id=case.root, source_id="om_event",
                                          task_path="/owner/tasks/earlier")
    assert derived.startswith(f"{case.root}-continue-") and derived != case.root
    if visit:
        derived = f"{derived}-visit-2"
    case.store.tasks.bind({"thread_id": case.thread_id, "task_id": derived, "goal": _PROMPT, "status": "active"})
    return derived


# LLM: 首个请求号放唤醒信封本身，其余按批量事件 metadata 携带，与 _background_active_turn_request_ids 的来源一致。
# 函数用途: 构造一条子代理生命周期唤醒请求，默认落在运行线程。
def _request(case, task_id, *request_ids, thread_id=""):
    metadata = {"conversation_request_id": request_ids[0]} if request_ids else {}
    if len(request_ids) > 1:
        metadata["events"] = [{"metadata": {"conversation_request_id": item}} for item in request_ids[1:]]
    return BackgroundRunRequest(thread_id=thread_id or case.thread_id, task_id=task_id,
                                reason="subagent_runner_finished", wake_signal={"metadata": metadata})


# LLM: 只计数原 MessageStore 分页读取，不改变返回值；(d) 用同一计数器做正向对照，证明计数器真实生效。
# 函数用途: 统计后台目标解析翻聊天记录的页数。
def _spy_pages(monkeypatch, case):
    pages = []
    original = type(case.store.messages).history_page_report
    monkeypatch.setattr(type(case.store.messages), "history_page_report",
                        lambda self, *args, **kwargs: pages.append(args) or original(self, *args, **kwargs))
    return pages


# (a) 派生编号、原根在同一线程：返回原根运行。
@pytest.mark.parametrize("owner", list(_OWNERS))
@pytest.mark.parametrize("mode", ["isolated", "followup"])
@pytest.mark.parametrize("visit", [False, True])
def test_derived_id_resolves_active_root_run_on_same_thread(tmp_path, owner, mode, visit):
    case = _case(tmp_path, owner, mode=mode)
    derived = _bind_derived(case, visit=visit)
    run = execution_run(case.agent, _request(case, derived, derived))
    assert run is not None and run["run_id"] == case.root and run["thread_id"] == case.thread_id
    assert run["prompt"] == _PROMPT


# (b) 派生编号、原根在别的线程：照旧不是本线程的定时身份，返回 None 且不报错；(e) 精确根跨线程仍报错。
@pytest.mark.parametrize("owner", list(_OWNERS))
def test_derived_id_with_root_on_other_thread_is_not_scheduled_and_exact_root_still_raises(tmp_path, owner):
    case = _case(tmp_path, owner)
    derived = _bind_derived(case)
    assert execution_run(case.agent, _request(case, derived, derived, thread_id=case.other_thread_id)) is None
    with pytest.raises(ValueError, match="定时执行线程与任务不匹配"):
        execution_run(case.agent, _request(case, case.root, case.root, thread_id=case.other_thread_id))


# (e) 精确根与非定时编号的行为不变。
@pytest.mark.parametrize("owner", list(_OWNERS))
def test_exact_root_and_ordinary_ids_keep_existing_resolution(tmp_path, owner):
    case = _case(tmp_path, owner)
    run = execution_run(case.agent, _request(case, case.root, case.root))
    assert run is not None and run["run_id"] == case.root
    assert execution_run(case.agent, _request(case, "ordinary-request-continue-0badc0de")) is None
    assert execution_run(case.agent, _request(case, "srun_missing-continue-0badc0de")) is None
    context = _goal_runtime_context(case.agent, case.store, _request(case, case.root, case.root))
    assert (context.task_objective, context.durable_task_id, context.durable_task_objective) == (
        _PROMPT, case.root, _PROMPT)


# (f) 多层派生不认：精确查不到，也不还原成原根。
@pytest.mark.parametrize("owner", list(_OWNERS))
def test_multi_level_derived_id_stays_unrecognised(tmp_path, owner):
    case = _case(tmp_path, owner, delivery={"mode": "local"})
    derived = _bind_derived(case)
    nested = f"{derived}-continue-0badc0de"
    assert execution_run(case.agent, _request(case, nested, nested)) is None
    assert scheduled_local_delivery(case.agent, _request(case, nested, nested)) is False


# (c) 生命周期唤醒的待解析编号只有本次定时运行的根号/派生号：目标按原定时来源解析，不翻聊天记录、不报数据损坏。
@pytest.mark.parametrize("owner", list(_OWNERS))
@pytest.mark.parametrize("mode", ["isolated", "followup"])
@pytest.mark.parametrize("pending", ["root+derived", "derived", "root"])
def test_lifecycle_wake_with_scheduler_request_ids_resolves_without_data_corruption(
        tmp_path, monkeypatch, owner, mode, pending):
    case = _case(tmp_path, owner, mode=mode)
    derived = _bind_derived(case)
    ids = {"root+derived": (case.root, derived), "derived": (derived,), "root": (case.root,)}[pending]
    pages = _spy_pages(monkeypatch, case)
    context = _goal_runtime_context(case.agent, case.store, _request(case, derived, *ids))
    assert (context.task_objective, context.durable_task_id, context.durable_task_objective) == (
        _PROMPT, case.root, _PROMPT)
    assert pages == [], "调度器生成的请求号不应触发聊天记录分页"


# (d) 真正的聊天请求号仍逐条核对：存在则取原话，缺失（含别的定时运行编号）照旧报数据损坏。
@pytest.mark.parametrize("owner", list(_OWNERS))
@pytest.mark.parametrize("mode", ["isolated", "followup"])
@pytest.mark.parametrize("extra", ["chat-present", "chat-missing", "other-srun-missing"])
def test_ordinary_request_ids_beside_scheduler_ids_are_still_checked(tmp_path, monkeypatch, owner, mode, extra):
    case = _case(tmp_path, owner, mode=mode)
    pages = _spy_pages(monkeypatch, case)
    derived = _bind_derived(case)
    other = "srun_0123456789abcdef0123456789abcdef"
    if extra == "chat-present":
        case.store.messages.append({"thread_id": case.thread_id, "role": "user", "content": "补充报告格式",
                                    "metadata": {"conversation_request_id": "ordinary-request"}})
    extra_id = other if extra == "other-srun-missing" else "ordinary-request"
    request = _request(case, derived, derived, case.root, extra_id)
    if extra != "chat-present":
        with pytest.raises(DataCorruptionError, match="background request input is missing from its conversation"):
            _goal_runtime_context(case.agent, case.store, request)
        assert pages, "缺失的普通请求号必须真实翻过聊天记录"
        return
    context = _goal_runtime_context(case.agent, case.store, request)
    assert context.task_objective == "补充报告格式" and context.durable_task_id == case.root
    assert pages, "普通请求号必须从聊天记录取原话"


# (g) 下游调用点对派生续接回合与原根回合同一结论：local/none 任务不外发。
@pytest.mark.parametrize("owner", list(_OWNERS))
@pytest.mark.parametrize("delivery_mode", ["local", "none"])
def test_downstream_local_delivery_policy_applies_to_derived_continuation_turn(tmp_path, owner, delivery_mode):
    case = _case(tmp_path, owner, delivery={"mode": delivery_mode})
    derived = _bind_derived(case)
    assert scheduled_local_delivery(case.agent, _request(case, case.root, case.root)) is True
    assert scheduled_local_delivery(case.agent, _request(case, derived, derived)) is True
    assert scheduled_local_delivery(case.agent, _request(case, derived, derived,
                                                         thread_id=case.other_thread_id)) is False


# (h) 生命周期宿主事件：本次定时运行的根号/派生号是已核实的任务来源，不能列为"历史里有用户消息的请求"，
#   原任务正文随事件附上；真正的聊天请求号仍照旧列出。
@pytest.mark.parametrize("owner", list(_OWNERS))
@pytest.mark.parametrize("pending", ["derived", "root+derived", "derived+chat"])
def test_lifecycle_trigger_treats_scheduler_ids_as_task_origin(tmp_path, owner, pending):
    import json

    from agent_py_agent.agent.conversation.runtime import _background_model_inputs

    case = _case(tmp_path, owner, mode="followup")
    derived = _bind_derived(case)
    ids = {"derived": (derived,), "root+derived": (case.root, derived),
           "derived+chat": (derived, case.root, "ordinary-request")}[pending]
    if pending == "derived+chat":
        case.store.messages.append({"thread_id": case.thread_id, "role": "user", "content": "补充报告格式",
                                    "metadata": {"conversation_request_id": "ordinary-request"}})
    request = _request(case, derived, *ids)
    context = _goal_runtime_context(case.agent, case.store, request)
    assert context.durable_task_id == case.root
    _prompt, _injection, trigger = _background_model_inputs(
        request, task_objective=context.task_objective, wake_prompt="wake",
        task_origin=(context.durable_task_id, context.durable_task_objective))
    expected = ("ordinary-request",) if pending == "derived+chat" else ()
    assert trigger.origin_request_ids == expected
    assert trigger.origin_task_attached is True
    assert json.loads(trigger.event_facts)["origin_task"] == _PROMPT
