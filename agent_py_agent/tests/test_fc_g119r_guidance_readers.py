"""119r: 插话与观察迁入 runtime.db 后的外围读者切换、跨进程可见性、坏行容错与 1208 回退验证。"""
from __future__ import annotations

import contextvars
import json
import subprocess
import sys
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.capability_request_tool import CapabilityRequestTool
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.tool_loop import tool_wait_input as tool_wait
from agent_py_agent.agent.conversation import auxiliary_model_call
from agent_py_agent.agent.conversation.control_commands import (
    parse_conversation_command,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.subagents.capability_scope import (
    DIRECT_PARENT_TOOL_AUTHORITY_ATTR,
    creation_tool_authority_snapshot,
)
from agent_py_agent.agent.user_space.approval_mode import execute_approval_mode_operation
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli.chat_parts.control_runtime import (
    ChatControlExecution,
    ChatControlState,
    execute_chat_control,
)


def _make_agent(tmp_path: Path, channel: str) -> tuple[SimpleAgent, Path]:
    identity = (
        OwnerIdentity.local_main()
        if channel == "local"
        else OwnerIdentity.provider_user("feishu", "ou_119r_worker")
    )
    home = tmp_path / "home"
    owner = resolve_owner_home(home, identity).home_dir
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            enable_plugins=False,
            my_agent_home=str(home),
            my_agent_owner_provider=identity.provider,
            my_agent_owner_kind=identity.owner_kind,
            my_agent_owner_id=identity.owner_id,
            access_mode="full-access" if channel == "local" else "workspace-write",
        ),
        owner,
    )
    execute_approval_mode_operation(
        agent.home_paths, "set", "full-access" if channel == "local" else "auto"
    )
    return agent, home


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_p2_3_tool_wait_wakes_on_real_steer_and_cross_process_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    monkeypatch.setattr(tool_wait, "_WATERMARK_INTERVAL", 0.05)
    monkeypatch.setattr(tool_wait, "_input_watermarks", tool_wait._InputWatermarks())
    agent, home = _make_agent(tmp_path, channel)
    agent.config.gateway_event_fallback_poll_seconds = 0.05
    store = agent.conversation_store
    thread = store.threads.get_or_create(
        {
            "canonical_user_id": "u-119r",
            "channel": channel,
            "owner_id": agent.home_paths.owner_id,
            "channel_conversation_id": "conv-119r",
            "channel_user_id": "u-119r",
        }
    )
    req_id = f"req-119r-{channel}"
    task_id = f"task-119r-{channel}"
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": task_id, "goal": "长工具任务", "status": "active"})

    tool_entered = Event()
    release_tool = Event()
    item = SimpleNamespace(
        captured_context=contextvars.copy_context(),
        run=lambda: (tool_entered.set(), release_tool.wait(10.0), "tool-finished")[2],
    )
    future = tool_wait.submit_wait_item(item)
    assert tool_entered.wait(5.0)

    params = SimpleNamespace(
        request_id=req_id,
        run_id=task_id,
        task_id=task_id,
        attempt_id="att-1",
        task_attributes={"conversation_thread_id": thread.thread_id},
        cancellation_token=None,
    )
    request = SimpleNamespace(agent=agent, params=params)
    probes: list[list[str]] = []

    def observe_pending(req) -> None:
        msgs = [e.message for e in req.agent.conversation_store.guidance.pending("request", req_id)]
        msgs.extend(e.message for e in req.agent.conversation_store.guidance.pending("thread", thread.thread_id))
        probes.append(msgs)

    steps = tool_wait.await_tool_futures_steps(request, [future], input_reply=observe_pending)
    try:
        first_park = next(steps)
        init_ready = Event()
        first_park.notify_when_ready(init_ready.set)
        assert init_ready.wait(2.0)
        parked = next(steps)
        assert probes == [[]]

        # 1) 本进程真实 /btw 插话入口（execute_chat_control -> store.guidance.append）
        ready = Event()
        parked.notify_when_ready(ready.set)
        ctrl_exec = ChatControlExecution(
            agent=agent,
            use_gateway=False,
            state=ChatControlState(
                running=True,
                queued_count=0,
                prompt="执行长耗时命令",
                started_at=100.0,
                session_id=thread.thread_id,
                request_id=req_id,
            ),
        )
        cmd = parse_conversation_command("/btw 请先汇报进度")
        assert cmd is not None
        res = execute_chat_control(ctrl_exec, cmd)
        assert res.ok is True
        assert ready.wait(1.5), "waiting tool loop was not woken by real /btw steer"
        assert not parked.exited()
        parked = next(steps)
        assert probes[-1] == ["请先汇报进度"]

        # 2) 跨进程真实插话入口（独立子进程写入同一会话库的 thread 引导）
        ready2 = Event()
        parked.notify_when_ready(ready2.set)
        repo_root = str(Path(__file__).resolve().parents[2])
        code = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from agent_py_agent.agent.user_space import kept_files\n"
            "kept_files.declare_writable_process()\n"
            "from agent_py_agent.agent.conversation.store import ConversationStore\n"
            "store = ConversationStore(Path(sys.argv[2]))\n"
            "store.guidance.append_once("
            "{'target_type': 'thread', 'target_id': sys.argv[3], 'message': '跨进程插话'},"
            " dedupe_key='dk-cross-119r')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code, repo_root, str(store.storage.root), thread.thread_id],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, proc.stderr
        assert ready2.wait(1.5), "waiting tool loop was not woken by cross-process guidance write"
        assert not parked.exited()
        parked = next(steps)
        assert probes[-1] == ["请先汇报进度", "跨进程插话"]

        done_event = Event()
        parked.notify_when_ready(done_event.set)
        release_tool.set()
        assert done_event.wait(5.0)
        with pytest.raises(StopIteration) as stopped:
            next(steps)
        assert stopped.value.value == ["tool-finished"]
    finally:
        release_tool.set()
        steps.close()


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_p2_3_capability_review_wakes_and_reviews_second_child_on_db_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    monkeypatch.setattr(tool_wait, "_WATERMARK_INTERVAL", 0.05)
    monkeypatch.setattr(tool_wait, "_input_watermarks", tool_wait._InputWatermarks())
    agent, _ = _make_agent(tmp_path, channel)
    agent.config.gateway_event_fallback_poll_seconds = 0.05
    store = agent.conversation_store
    target = agent.home_paths.owner_home_dir / "workspace" / "result"
    thread = store.threads.get_or_create(
        {
            "canonical_user_id": "u-cap",
            "channel": channel,
            "owner_id": agent.home_paths.owner_id,
            "channel_conversation_id": "conv-cap",
            "channel_user_id": "u-cap",
        }
    )
    parent = "main-parent"
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": parent, "goal": "父任务", "status": "active"})
    agent._current_run_params = RunParams(request_id=parent, run_id=parent, task_id=parent)

    def spawn_and_request() -> str:
        snap = agent.tools.runtime_snapshot(run_id=parent, wait_for_mcp=False)
        child = agent.subagents.create_run(
            goal="写结果",
            thought="申请写权限",
            plan=["写文件"],
            parent_id=parent,
            root_id=parent,
            depth=1,
            allowed_tools=["read_file"],
            parent_access_mode=agent.config.access_mode,
            attributes={DIRECT_PARENT_TOOL_AUTHORITY_ATTR: creation_tool_authority_snapshot(snap)},
        )
        store.tasks.bind({"thread_id": thread.thread_id, "task_id": child.id, "goal": "子任务", "status": "active"})
        out = CapabilityRequestTool(agent).execute(
            {
                "run_id": child.id,
                "problem": "高风险写入审批",
                "requested_tools": ["write_file"],
                "path_scope": [str(target)],
                "risk_level": "high",
            }
        )
        assert json.loads(out.output)["status"] == "OPEN"
        return child.id

    child1 = spawn_and_request()
    calls: list[int] = []

    def grant_all(req):
        count = len(json.loads(req.prompt)["requests"])
        calls.append(count)
        if req.on_submitted:
            req.on_submitted(f"aux-call-{len(calls)}")
        return SimpleNamespace(
            text=json.dumps(
                {"decisions": [{"index": i, "decision": "grant", "reason": "批准"} for i in range(count)]}
            )
        )

    monkeypatch.setattr(auxiliary_model_call, "generate_auxiliary_model_response", grant_all)

    release_tool = Event()
    item = SimpleNamespace(
        captured_context=contextvars.copy_context(),
        run=lambda: (release_tool.wait(10.0), "parent-tool-done")[1],
    )
    future = tool_wait.submit_wait_item(item)
    params = SimpleNamespace(
        request_id=parent,
        run_id=parent,
        task_id=parent,
        attempt_id="att-cap",
        tool_runtime_snapshot=agent.tools.runtime_snapshot(run_id=parent, wait_for_mcp=False),
        task_attributes={"conversation_thread_id": thread.thread_id},
        live_archive_state={},
        tool_context=[],
        cancellation_token=None,
    )
    request = SimpleNamespace(agent=agent, params=params)
    steps = tool_wait.await_tool_futures_steps(request, [future])
    try:
        first_park = next(steps)
        init_ready = Event()
        first_park.notify_when_ready(init_ready.set)
        assert init_ready.wait(2.0)
        parked = next(steps)
        assert calls == [1]
        assert agent.subagents.load(child1).capability_requests[0].status == "GRANTED"

        # 父工具仍在等待时，第 2 个子代理发起新能力申请（观察只进 runtime.db）
        ready2 = Event()
        parked.notify_when_ready(ready2.set)
        child2 = spawn_and_request()
        assert ready2.wait(1.5), "waiting parent was not woken by second child capability observation in runtime.db"
        parked = next(steps)
        assert calls == [1, 1]
        assert agent.subagents.load(child2).capability_requests[0].status == "GRANTED"

        done_event = Event()
        parked.notify_when_ready(done_event.set)
        release_tool.set()
        assert done_event.wait(5.0)
        with pytest.raises(StopIteration) as stopped:
            next(steps)
        assert stopped.value.value == ["parent-tool-done"]
    finally:
        release_tool.set()
        steps.close()
