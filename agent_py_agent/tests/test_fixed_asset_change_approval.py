# LLM: 真实SimpleAgent注册的scripts/workflows/schedule工具与真实调度账本，TUI(local/main)与飞书owner同测；不调用模型。
# 模块用途: 守住12-11用户决定：前台轮改已有固定脚本/工作流直接改、不要求引用用户原话；删除正被工作流或监控使用的
#   资产时第一次只告诉模型谁在用、不删，用户回答后的下一轮再删；无人值守轮次一律不能改，监控allow_self_repair全覆盖时
#   可自修；描述同步与新建不受影响；已取消的change_basis传了明确拒绝。
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.host_turn_scope import host_turn_scope
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.backends.tool_schema import tool_model_spec_to_anthropic_tool
from agent_py_agent.agent.contracts.tool_input_schema import validate_tool_input
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.monitor_state import MonitorAssetChange
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_scheduler_tool import _Snapshot

IDENTITIES = [("local", "main", "main"), ("feishu", "user", "ou_p14probe")]
USER_TEXT = "邮箱巡检一直报错。\n你直接把 check_mail 脚本改好吧，改完告诉我"
CODE_V1 = "import json\nprint(json.dumps({'ok': True}))\n"
CODE_V2 = "import json\nprint(json.dumps({'ok': True, 'v': 2}))\n"


def _descriptor(asset_id, kind="script"):
    return {"id": asset_id, "kind": kind, "name": asset_id, "access_targets": [], "data_sources": [],
            "credential_refs": [], "io_contract": {"inputs": [], "outputs": ["ok"] if kind == "script" else []}}


def _definition(changed=False):
    steps = [{"step_id": "check", "name": "检查邮箱", "mode": "deterministic_script", "script_id": "check_mail"}]
    if changed:
        # 多一步才是逻辑改动（步骤名属展示，不算）。
        steps.append({"step_id": "recheck", "name": "复查", "mode": "deterministic_script", "script_id": "check_mail"})
    return {"descriptor": _descriptor("mail_flow", "workflow"), "steps": steps}


# LLM: 宿主侧建好固定脚本、工作流与一个用到工作流的监控（不经模型批准门，代表用户早先建好的资产）。
# 函数用途: 构造指定owner的代理并种下资产，返回(agent, job_id)。
def _seeded(tmp_path, monkeypatch, identity, *, self_repair=False):
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    provider, kind, owner = identity
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), enable_plugins=False,
                                    enable_tools=True, my_agent_owner_provider=provider, my_agent_owner_kind=kind,
                                    my_agent_owner_id=owner), tmp_path / "ws")
    seed = RunParams(run_id="seed", request_id="seed", attempt_id="seed", save=False, source="gateway",
                     root_user_prompt="建好邮箱巡检：脚本、工作流和监控")
    with host_turn_scope(agent, "", seed, reason="seed", tool_rounds=1) as turn:
        _ok(_tool(agent, "scripts", action="register", effects="external", script_id="check_mail", descriptor=_descriptor("check_mail"),
                  code=CODE_V1, description="检查邮箱是否可用"))
        _ok(_tool(agent, "workflows", action="save", workflow_id="mail_flow", definition=_definition(),
                  description="跑 check_mail 检查邮箱"))
        turn.runtime_status = "ok"
    request = SchedulerJobCreateRequest(
        name="邮箱巡检", prompt="检查邮箱", thread_id="tui-thread", source_thread_id="tui-thread", creator={"local": True},
        schedule={"kind": "every", "every_seconds": 1800, "timezone": "UTC", "anchor_at": 1000}, now=1000.0,
        precheck={"tool_name": "read_file", "arguments": {"path": "inbox.txt"}},
        asset_change=MonitorAssetChange(description="每 30 分钟跑 mail_flow", uses=[{"kind": "workflow", "id": "mail_flow"}],
                                        allow_self_repair=True if self_repair else None))
    job = agent.scheduler_repository.create_job(request)[0]
    return agent, job["job_id"]


def _tool(agent, name, **params):
    result = agent.tools.tools[name].execute(params)
    return result, json.loads(result.output)


def _ok(pair):
    result, payload = pair
    assert result.ok, payload
    return payload


def _refused(pair, *, unattended):
    result, payload = pair
    assert not result.ok and result.error_code == "ASSET_CHANGE_APPROVAL_REQUIRED", payload
    assert payload["unattended"] is unattended and payload["error"] and payload["next_action"]
    return payload


# LLM: 用参数构造本轮运行事实：gateway用户轮带原话；后台唤醒轮是无人值守。
# 函数用途: 在指定运行事实下执行一组工具调用。
def _in_run(agent, source, prompt, calls, *, run_id=None, request_id=None):
    run_id = run_id or f"run-{source}"
    params = RunParams(run_id=run_id, request_id=request_id or f"req-{run_id}", attempt_id=f"att-{run_id}", save=False,
                       source=source, root_user_prompt=prompt, task_attributes={"conversation_thread_id": "thread-1"})
    with host_turn_scope(agent, "", params, reason="p14", tool_rounds=1) as turn:
        results = [call() for call in calls]
        turn.runtime_status = "ok"
    return results


@pytest.mark.parametrize("identity", IDENTITIES)
def test_unattended_round_cannot_change_fixed_assets(tmp_path, monkeypatch, identity):
    agent, job_id = _seeded(tmp_path, monkeypatch, identity)
    script_update, wf_save, wf_delete, wf_bind, script_delete, describe_only, new_script = _in_run(
        agent, "background_main_agent", "资产需要修复", [
            lambda: _tool(agent, "scripts", action="update", effects="external", script_id="check_mail", expected_revision=1, code=CODE_V2,
                          description="检查邮箱是否可用（v2）"),
            lambda: _tool(agent, "workflows", action="save", workflow_id="mail_flow", definition=_definition(changed=True),
                          description="跑改过的 check_mail", expected_revision=1),
            lambda: _tool(agent, "workflows", action="delete", workflow_id="mail_flow"),
            lambda: _tool(agent, "workflows", action="bind_skill", workflow_id="mail_flow", step_id="check", skill_id="x"),
            lambda: _tool(agent, "scripts", action="delete", script_id="check_mail"),
            lambda: _tool(agent, "scripts", action="update", script_id="check_mail", expected_revision=1, description="只改描述：检查邮箱"),
            lambda: _tool(agent, "scripts", action="register", effects="external", script_id="probe_new", descriptor=_descriptor("probe_new"),
                          code=CODE_V1, description="新建的临时探针"),
        ])
    for pair in (script_update, wf_save, wf_delete, wf_bind, script_delete):
        payload = _refused(pair, unattended=True)
        assert payload["monitors"] == [job_id] and payload["monitors_without_self_repair"] == [job_id]
        assert "allow_self_repair" in payload["next_action"]
    _ok(describe_only)
    _ok(new_script)
    stored = _ok(_tool(agent, "scripts", action="get", script_id="check_mail"))
    assert stored["code"] == CODE_V1 and stored["description"] == "只改描述：检查邮箱"


@pytest.mark.parametrize("identity", IDENTITIES)
def test_user_turn_changes_directly_and_deleting_what_is_in_use_waits_for_the_answer(tmp_path, monkeypatch, identity):
    agent, job_id = _seeded(tmp_path, monkeypatch, identity)
    changed, quoted, held, held_again, scratch, scratch_delete = _in_run(agent, "gateway", USER_TEXT, [
        lambda: _tool(agent, "scripts", action="update", effects="external", script_id="check_mail", expected_revision=1,
                      code=CODE_V2, description="v2"),
        lambda: _tool(agent, "scripts", action="update", effects="external", script_id="check_mail", code=CODE_V1,
                      description="v1", change_basis="你直接把 check_mail 脚本改好吧"),
        lambda: _tool(agent, "workflows", action="delete", workflow_id="mail_flow"),
        lambda: _tool(agent, "workflows", action="delete", workflow_id="mail_flow"),
        lambda: _tool(agent, "scripts", action="register", effects="external", script_id="scratch", descriptor=_descriptor("scratch"),
                      code=CODE_V1, description="没人用的临时脚本"),
        lambda: _tool(agent, "scripts", action="delete", script_id="scratch"),
    ], run_id="turn-1")
    assert "邮箱巡检" in _ok(changed)["monitor_usage_note"]
    # change_basis 已取消：工具参数里不再有它，传了按未声明字段明确拒绝。
    result, payload = quoted
    assert not result.ok and result.error_code == "TOOL_INVALID_ARGUMENTS", payload
    assert [issue["path"] for issue in payload["issues"]] == ["$.change_basis"]
    for result, payload in (held, held_again):
        # 同一轮重试也不删：用户还没回答。
        assert not result.ok and result.error_code == "ASSET_IN_USE_ASK_USER", payload
        assert payload["monitors"] == [job_id] and "邮箱巡检" in payload["error"] and "下一轮" in payload["next_action"]
    _ok(scratch)
    assert _ok(scratch_delete)["deleted"] is True
    assert _ok(_tool(agent, "workflows", action="get", workflow_id="mail_flow"))["descriptor"]["id"] == "mail_flow"
    # 同一会话任务的下一条消息沿用同一 run_id（宿主按 task 续挂），只有 request_id 换新。
    (answered,) = _in_run(agent, "gateway", "删吧，监控我自己处理", [
        lambda: _tool(agent, "workflows", action="delete", workflow_id="mail_flow"),
    ], run_id="turn-1", request_id="req-turn-2")
    assert _ok(answered)["deleted"] is True
    assert _ok(_tool(agent, "scripts", action="get", script_id="check_mail"))["code"] == CODE_V2


@pytest.mark.parametrize("identity", IDENTITIES)
def test_self_repair_monitor_lets_unattended_round_fix(tmp_path, monkeypatch, identity):
    agent, job_id = _seeded(tmp_path, monkeypatch, identity, self_repair=True)
    script_update, wf_save = _in_run(agent, "background_main_agent", "资产需要修复", [
        lambda: _tool(agent, "scripts", action="update", effects="external", script_id="check_mail", expected_revision=1, code=CODE_V2, description="v2"),
        lambda: _tool(agent, "workflows", action="save", workflow_id="mail_flow", definition=_definition(changed=True),
                      description="跑改过的 check_mail", expected_revision=1),
    ])
    _ok(script_update)
    _ok(wf_save)


# LLM: 与 S1 调度工具测试同一轻量宿主：真实 ConversationStore/SchedulerRepository/ScheduleTool，本机 main 与飞书 owner 各一份账本。
# 函数用途: 构造只带调度依赖的宿主替身并在指定运行事实下调用 schedule。
def _schedule_host(tmp_path, owner):
    provider, kind, owner_id = owner
    root = tmp_path / "owner"
    store = ConversationStore(root / "conversation")
    store.threads.write(ConversationThread(thread_id="thread-1", canonical_user_id="user-1"))
    repository = SchedulerRepository(root / "scheduler", owner_provider=provider, owner_kind=kind, owner_id=owner_id,
                                     default_timezone="Asia/Shanghai")
    return SimpleNamespace(scheduler_repository=repository, config=SimpleNamespace(timezone="Asia/Shanghai"),
                           conversation_store=store, current_skill_snapshot=lambda: _Snapshot())


def _schedule(host, source, user_text, **params):
    host._current_run_params = RunParams(request_id=f"req-{source}", task_id="task-1", source=source,
                                         root_user_prompt=user_text, task_attributes={
                                             "conversation_thread_id": "thread-1", "conversation_task_id": "task-1"})
    result = ScheduleTool(host).execute(params)
    return result, json.loads(result.output)


SCHEDULE_OWNERS = [("local", "main", "local/main"), ("feishu", "user", "feishu/users/user-1")]


@pytest.mark.parametrize("owner", SCHEDULE_OWNERS)
def test_allow_self_repair_switch_is_the_users_call(tmp_path, owner):
    host = _schedule_host(tmp_path, owner)
    text = "以后邮箱巡检出错你自己修就行，允许自修"
    created = _ok(_schedule(host, "gateway", "每 30 分钟检查一次邮箱", action="create", name="邮箱巡检", prompt="检查邮箱",
                            description="每 30 分钟检查邮箱", schedule_kind="every", every_seconds=1800,
                            __tool_call_id="c1"))["job"]
    job_id, version = created["job_id"], created["version"]
    assert created.get("allow_self_repair") is False
    refused, _ = _schedule(host, "background_main_agent", text, action="update", job_id=job_id, allow_self_repair=True)
    assert not refused.ok and refused.error_code == "ASSET_CHANGE_APPROVAL_REQUIRED"
    assert host.scheduler_repository.get_job(job_id).get("allow_self_repair") is None
    # 用户在场就直接改，不要求引用原话，也不要求版本号。
    granted = _ok(_schedule(host, "gateway", text, action="update", job_id=job_id, allow_self_repair=True))
    assert granted["job"]["allow_self_repair"] is True
    assert host.scheduler_repository.get_job(job_id)["allow_self_repair"] is True
    turned_off = _ok(_schedule(host, "gateway", "别让它自己修了，关掉自修", action="update", job_id=job_id,
                               allow_self_repair=False))
    assert turned_off["job"]["allow_self_repair"] is False
    assert "allow_self_repair" not in host.scheduler_repository.get_job(job_id)
    assert version < host.scheduler_repository.get_job(job_id)["version"]


def test_schedule_schema_has_no_quote_or_version_fields(tmp_path):
    # 模型的调用先过工具参数校验：引用原话和版本号都已取消，传了按未声明字段明确拒绝。
    surface = tool_model_spec_to_anthropic_tool(ScheduleTool(_schedule_host(tmp_path, SCHEDULE_OWNERS[0])).model_spec)
    for field, value in (("change_basis", "你直接把 check_mail 脚本改好吧"), ("expected_version", 3)):
        check = validate_tool_input({"action": "pause", "job_id": "job_x", field: value}, surface["input_schema"])
        assert not check.ok and [issue.path for issue in check.issues] == [f"$.{field}"]
