"""119r: 插话与观察迁入 runtime.db 后的外围读者切换、跨进程可见性、坏行容错与 1208 回退验证。"""
from __future__ import annotations

import contextvars
import json
import subprocess
import sys
from dataclasses import replace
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
from agent_py_agent.tests.kept_helpers import drop_kept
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


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_p1_3_cross_process_writes_visible_in_same_turn_scope_within_file_call_budget(
    tmp_path: Path, channel: str
) -> None:
    import os
    from collections import Counter

    from agent_py_agent.agent.conversation.observation_index import (
        query_conv_turn_flags,
        resolve_conv_db_scope,
    )
    from agent_py_agent.agent.io.sqlite_scope import (
        release_idle_scope_connections,
        sqlite_connection_scope,
    )
    from agent_py_agent.agent.runtime_db.recovery_guard import (
        long_sqlite_request,
        sqlite_wakeup,
    )

    agent, home = _make_agent(tmp_path, channel)
    store = agent.conversation_store
    thread = store.threads.get_or_create(
        {
            "canonical_user_id": "u-p13",
            "channel": channel,
            "owner_id": agent.home_paths.owner_id,
            "channel_conversation_id": "conv-p13",
            "channel_user_id": "u-p13",
        }
    )
    tid = thread.thread_id
    resolved = resolve_conv_db_scope(store.storage.root)
    assert resolved is not None
    owner_root, conv_scope = resolved
    repo_root = str(Path(__file__).resolve().parents[2])

    pindex = store.guidance.ledger.pending_index()
    with sqlite_wakeup(True), long_sqlite_request(), sqlite_connection_scope(True):
        assert store.guidance.pending("thread", tid) == []
        assert pindex.has_pending("thread", tid) is False
        assert pindex.pending_presence("thread", tid) is False
        assert store.observations.planning_pending_page(limit=16) == ([], None)

        # 量度同一回合作用域内连续 8 次重复检查产生的文件调用数（必须 <= 5，实际应为 0）
        home_prefix = str(home.resolve())
        tracked = {"os.stat", "os.lstat", "open", "os.scandir", "sqlite3.connect"}
        calls = Counter()
        counting = True

        def audit_hook(event: str, args: tuple) -> None:
            if not counting or event not in tracked or not args:
                return
            arg0 = args[0]
            if not isinstance(arg0, (str, bytes, os.PathLike)):
                return
            text = os.fsdecode(arg0)
            if text.startswith("file://"):
                text = text[7:]
            if text.startswith(home_prefix):
                calls[event] += 1

        sys.addaudithook(audit_hook)
        try:
            for _ in range(8):
                flags = query_conv_turn_flags(owner_root, conv_scope, storage=store.storage)
                assert not flags.has_pending_guidance
                assert not flags.has_unhandled_observations
        finally:
            counting = False
        assert sum(calls.values()) <= 5, f"expected <= 5 extra file calls, got {dict(calls)}"

        # 另一进程向同一 runtime.db 提交新插话与新观察，当前连接作用域不退出就必须立即可见
        writer_code = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from agent_py_agent.agent.user_space import kept_files\n"
            "kept_files.declare_writable_process()\n"
            "from agent_py_agent.agent.conversation.store import ConversationStore\n"
            "s = ConversationStore(Path(sys.argv[2]))\n"
            "s.guidance.append_once("
            "{'target_type': 'thread', 'target_id': sys.argv[3], 'message': sys.argv[4]},"
            " dedupe_key=sys.argv[5])\n"
            "s.observations.append("
            "{'thread_id': sys.argv[3], 'requires_main_agent': True, 'summary': sys.argv[6]})\n"
        )
        proc1 = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                writer_code,
                repo_root,
                str(store.storage.root),
                tid,
                "同回合跨进程插话-1",
                "dk-p13-1",
                "同回合跨进程观察-1",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc1.returncode == 0, proc1.stderr

        assert pindex.has_pending("thread", tid) is True
        assert pindex.pending_presence("thread", tid) is True
        assert [e.message for e in store.guidance.pending("thread", tid)] == ["同回合跨进程插话-1"]
        obs_events, _ = store.observations.planning_pending_page(limit=16)
        assert [e.summary for e in obs_events] == ["同回合跨进程观察-1"]

        # 消费掉第 1 条后释放当前空闲连接（模拟模型调用/等待导致连接换了一条），另一进程再写第 2 条也必须重查可见
        store.guidance.mark_status("dk-p13-1", "rejected")
        store.observations.mark_handled([obs_events[0].observation_id])
        assert pindex.has_pending("thread", tid) is False
        release_idle_scope_connections()

        proc2 = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                writer_code,
                repo_root,
                str(store.storage.root),
                tid,
                "换连接后跨进程插话-2",
                "dk-p13-2",
                "换连接后跨进程观察-2",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc2.returncode == 0, proc2.stderr
        assert [e.message for e in store.guidance.pending("thread", tid)] == ["换连接后跨进程插话-2"]
        obs_events2, _ = store.observations.planning_pending_page(limit=16)
        assert [e.summary for e in obs_events2] == ["换连接后跨进程观察-2"]


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_p2_4_compact_runtime_handoff_reads_migrated_store_guidance(
    tmp_path: Path, channel: str
) -> None:
    from agent_py_agent.agent.memory_archive.compact import MemoryCompactPlanOptions
    from agent_py_agent.agent.memory_archive.compact_apply import (
        MemoryCompactApplyOptions,
        apply_memory_compact,
    )
    from agent_py_agent.agent.memory_archive.compact_resume import (
        MemoryCompactResumeOptions,
        build_memory_compact_resume,
    )
    from agent_py_agent.agent.memory_archive.compact_runtime_handoff import (
        build_runtime_handoff,
    )
    from agent_py_agent.tests.memory_compact_support import write_compact_fixture

    agent, _ = _make_agent(tmp_path, channel)
    owner = agent.home_paths.owner_home_dir
    write_compact_fixture(owner)
    store = agent.conversation_store
    thread = store.threads.get_or_create(
        {
            "canonical_user_id": "u-p24",
            "channel": channel,
            "owner_id": agent.home_paths.owner_id,
            "channel_conversation_id": "conv-p24",
            "channel_user_id": "u-p24",
        }
    )
    tid = thread.thread_id
    req_id = "request-compact"
    task_id = "run-compact"

    g_consumed = store.guidance.append_once(
        {
            "target_type": "thread",
            "target_id": tid,
            "message": "已消费约束：输出表格保留前后对比列。",
            "sender": "user",
            "priority": "normal",
            "now": 10.0,
            "metadata": {"thread_id": tid, "expected_turn_id": req_id},
        },
        dedupe_key="dk-p24-consumed",
    )
    assert store.guidance.claim_for_turn(g_consumed, expected_turn_id=req_id, attempt_id="att-p24")
    store.guidance.submissions.mark_submitted(req_id, [g_consumed], attempt_id="att-p24", provider_call_id="c-p24")
    store.guidance.acknowledgements.consume_submitted(req_id, [g_consumed], provider_call_id="c-p24")

    g_pending = store.guidance.append_once(
        {
            "target_type": "task",
            "target_id": task_id,
            "message": "最新未消费插话：写报告时逐项核对。",
            "sender": "user",
            "priority": "high",
            "now": 20.0,
            "metadata": {"thread_id": tid, "expected_turn_id": req_id},
        },
        dedupe_key="dk-p24-pending",
    )
    assert not list(store.storage.guidance_dir.glob("*.jsonl")) if store.storage.guidance_dir.exists() else True

    # 1) 非当轮通用 build_runtime_handoff
    direct_handoff = build_runtime_handoff(owner, [tid, req_id, task_id])
    assert [row["message"] for row in direct_handoff["recent_guidance"][:2]] == [
        g_pending.message,
        g_consumed.message,
    ]
    assert direct_handoff["recent_guidance"][0] == {
        "guidance_id": g_pending.guidance_id,
        "target_type": "task",
        "target_id": task_id,
        "message": g_pending.message,
        "sender": "user",
        "priority": "high",
        "created_at": float(g_pending.created_at),
    }

    # 2) 当轮 scoped compact -> work_state -> compact resume 全链路
    result = apply_memory_compact(
        owner,
        MemoryCompactApplyOptions(
            plan_options=MemoryCompactPlanOptions(
                source_mode="current_turn",
                session_id=tid,
                request_id=req_id,
                run_id=task_id,
                task_id=task_id,
                scope_refs={
                    "thread_id": tid,
                    "guidance_dir": str(store.storage.guidance_dir),
                },
            )
        ),
    )
    work_state = json.loads(Path(result["refs"]["work_state_snapshot"]).read_text(encoding="utf-8"))
    scoped_handoff = work_state["runtime_handoff"]
    assert [row["message"] for row in scoped_handoff["recent_guidance"][:2]] == [
        g_pending.message,
        g_consumed.message,
    ]
    assert scoped_handoff["source_coverage"]["guidance"] == "scoped"
    resume = build_memory_compact_resume(owner, MemoryCompactResumeOptions(apply_ref=result["apply_id"]))
    assert "最新未消费插话：写报告时逐项核对。" in resume["context_block"]
    assert "已消费约束：输出表格保留前后对比列。" in resume["context_block"]


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_p2_2_settlement_checks_migrated_db_and_treats_query_errors_as_unsettled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    import os

    from agent_py_agent.agent.conversation import ledger_gc
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.user_space import owner_maintenance

    import time

    agent, _ = _make_agent(tmp_path, channel)
    store = agent.conversation_store
    base_now = time.time()
    later_now = base_now + ledger_gc.THREAD_SETTLE_GRACE_SECONDS + 600.0
    thread = store.threads.get_or_create(
        {
            "canonical_user_id": "u-p22",
            "channel": channel,
            "owner_id": agent.home_paths.owner_id,
            "channel_conversation_id": "conv-p22",
            "channel_user_id": "u-p22",
            "now": base_now,
        }
    )
    tid = thread.thread_id
    claim_path = store.storage.background_claim_path(tid)
    write_json_file_atomic(
        claim_path,
        {
            "thread_id": tid,
            "claim_scope_id": tid,
            "status": "finished",
            "reason": "observation_followup",
            "finished_at": base_now,
        },
    )

    # 1) 仅在 runtime.db 中有未处理观察（磁盘无 observations/<tid>.jsonl）时，claim 不能被误判为可退役
    obs = store.observations.append(
        {"thread_id": tid, "requires_main_agent": True, "summary": "待处理观察", "now": base_now}
    )
    store.threads.update_atomic(tid, lambda t: replace(t, updated_at=base_now))
    assert not store.storage.observation_path(tid).exists()
    assert ledger_gc.settled_claim(store, claim_path, later_now) is None

    store.observations.mark_handled([obs.observation_id], now=base_now)
    assert ledger_gc.settled_claim(store, claim_path, later_now) is not None

    # 2) 仅在 runtime.db 中有未办 thread 插话（磁盘无 guidance/thread.<tid>.jsonl）时，claim 不能退役
    g_thread = store.guidance.append_once(
        {"target_type": "thread", "target_id": tid, "message": "未办插话", "now": base_now},
        dedupe_key="dk-p22-thread",
    )
    assert not store.storage.guidance_path("thread", tid).exists()
    assert ledger_gc.settled_claim(store, claim_path, later_now) is None

    # 查询抛错时也一律当“有未办”，不清
    store.guidance.mark_status("dk-p22-thread", "rejected")
    assert ledger_gc.settled_claim(store, claim_path, later_now) is not None
    with monkeypatch.context() as patch:
        patch.setattr(
            store.guidance,
            "pending_report",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("db read failed")),
        )
        assert ledger_gc.settled_claim(store, claim_path, later_now) is None

    # 3) owner_maintenance._run_task_unsettled 对仅在 runtime.db 中的 task/request 插话与查询异常同样拦住
    task_id = f"task-p22-{channel}"
    store.tasks.bind({"thread_id": tid, "task_id": task_id, "goal": "后台任务", "status": "completed"})
    store.tasks.update_status({"task_id": task_id, "status": "completed"})
    tpath = store.storage.task_path(task_id)
    os.utime(tpath, (base_now, base_now))
    store.threads.update_atomic(
        tid,
        lambda t: replace(t, active_task_ids=(), updated_at=base_now),
    )
    drop_kept(claim_path)
    cutoff = base_now + 60.0
    assert owner_maintenance._run_task_unsettled(store, task_id, cutoff) == ""

    store.guidance.append_once(
        {"target_type": "task", "target_id": task_id, "message": "任务未办插话", "now": base_now},
        dedupe_key="dk-p22-task",
    )
    assert not store.storage.guidance_path("task", task_id).exists()
    assert owner_maintenance._run_task_unsettled(store, task_id, cutoff) == "guidance_pending"
    store.guidance.mark_status("dk-p22-task", "rejected")
    assert owner_maintenance._run_task_unsettled(store, task_id, cutoff) == ""

    store.guidance.append_once(
        {"target_type": "request", "target_id": task_id, "message": "请求未办插话", "now": base_now},
        dedupe_key="dk-p22-req",
    )
    assert not store.storage.guidance_path("request", task_id).exists()
    assert owner_maintenance._run_task_unsettled(store, task_id, cutoff) == "guidance_pending"
    store.guidance.mark_status("dk-p22-req", "rejected")
    assert owner_maintenance._run_task_unsettled(store, task_id, cutoff) == ""

    with monkeypatch.context() as patch:
        patch.setattr(
            store.guidance,
            "pending_report",
            lambda *_a, **_kw: (_ for _ in ()).throw(OSError("guidance db busy")),
        )
        assert owner_maintenance._run_task_unsettled(store, task_id, cutoff) == "guidance_pending"


def test_p2_1_existing_runtime_db_migrates_raw_bytes_column_on_guidance_errors(
    tmp_path: Path,
) -> None:
    import sqlite3
    from contextlib import closing

    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    db_path = tmp_path / "legacy_owner" / "runtime.db"
    db_path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            """CREATE TABLE conversation_guidance_errors (
                   conv_scope TEXT NOT NULL,
                   queue_name TEXT NOT NULL,
                   byte_offset INTEGER NOT NULL,
                   error_text TEXT NOT NULL,
                   PRIMARY KEY(conv_scope, queue_name, byte_offset)
               )"""
        )
        conn.execute(
            "INSERT INTO conversation_guidance_errors VALUES ('conversations', 'thread.t0.jsonl', 12, 'old err')"
        )
        conn.commit()

    repo = RuntimeRepository(db_path)
    with repo._runtime_connection() as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(conversation_guidance_errors)").fetchall()}
        assert "raw_bytes" in cols
        old_row = conn.execute(
            "SELECT queue_name, byte_offset, error_text, raw_bytes FROM conversation_guidance_errors"
        ).fetchone()
        assert (old_row[0], int(old_row[1]), old_row[2], bytes(old_row[3])) == (
            "thread.t0.jsonl",
            12,
            "old err",
            b"",
        )


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_p1_5_and_p2_1_corrupt_or_incomplete_legacy_jsonl_imports_chats_and_exports_back(
    tmp_path: Path, channel: str
) -> None:
    import sqlite3
    from contextlib import closing

    from dataclasses import replace as dc_replace

    from agent_py_agent.agent.backends import get_backend
    from agent_py_agent.agent.conversation.models import GuidanceEntry
    from agent_py_agent.agent.conversation.store import ConversationStore
    from agent_py_agent.agent.conversation.store_observations import observation_from_request
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.cli.kept_export import export_person

    identity = (
        OwnerIdentity.local_main()
        if channel == "local"
        else OwnerIdentity.provider_user("feishu", "ou_119r_p15")
    )
    home = tmp_path / "home"
    owner = resolve_owner_home(home, identity).home_dir
    conv_root = (
        owner / "conversations"
        if channel == "local"
        else owner / "workspace" / "runtime" / "workspaces" / "ws_p15" / "conversations"
    )
    # 先在只读作用域下创建线程但不触发引导/观察表入库切换，以便预置 1208 老流水
    with kept_files.writable_process_scope(False):
        seed_store = ConversationStore(conv_root)
        thread = seed_store.threads.get_or_create(
            {
                "canonical_user_id": "u-p15",
                "channel": channel,
                "owner_id": identity.owner_id,
                "channel_conversation_id": "conv-p15",
                "channel_user_id": "u-p15",
                "now": 100.0,
            }
        )
    tid = thread.thread_id
    storage = seed_store.storage
    storage.guidance_dir.mkdir(parents=True, exist_ok=True)
    storage.observations_dir.mkdir(parents=True, exist_ok=True)

    # 1) guidance/thread.<tid>.jsonl：合法行1 + 非法UTF-8坏行 + 超1MiB合法行2 + 断电未换行残尾坏行
    g1 = GuidanceEntry(
        guidance_id="g-valid-1",
        target_type="thread",
        target_id=tid,
        message="断电前第一条有效插话",
        created_at=101.0,
    )
    g2_large = GuidanceEntry(
        guidance_id="g-valid-large",
        target_type="thread",
        target_id=tid,
        message="长插话-" + ("甲" * 360000),  # UTF-8 > 1 MiB
        created_at=102.0,
    )
    g1_bytes = (json.dumps(g1.to_dict(), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    g_mid_bad = b"\xff\xfe{\"broken_mid_guidance\": true}\n"
    g2_bytes = (json.dumps(g2_large.to_dict(), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    g_tail_cut = b'{"guidance_id":"g-cut-power-loss","target_type":"thread"'  # 无换行符残尾
    q_thread_path = storage.guidance_path("thread", tid)
    q_thread_original = g1_bytes + g_mid_bad + g2_bytes + g_tail_cut
    q_thread_path.write_bytes(q_thread_original)

    # 另建一个末尾无换行符但 JSON 完整的队列文件：能解析，应照常导入
    g_nonl = GuidanceEntry(
        guidance_id="g-valid-no-newline",
        target_type="task",
        target_id="task-nonl",
        message="无换行但完整可解析的插话",
        created_at=103.0,
    )
    q_task_path = storage.guidance_path("task", "task-nonl")
    q_task_path.write_bytes(json.dumps(g_nonl.to_dict(), ensure_ascii=False, sort_keys=True).encode("utf-8"))

    # 2) .guidance-delivered.jsonl：有效送达 + 坏行 + 超64KiB有效送达 + 断电残尾
    d1_bytes = (json.dumps({"id": "g-valid-1", "at": 105.0}, ensure_ascii=False) + "\n").encode("utf-8")
    d_bad = b"{corrupt_delivered_line\n"
    d_large_valid = (
        b'{"id": "g-other-deliv", "at": 106.0' + (b" " * 70000) + b"}"  # >64KiB 且无末尾换行但能解析
    )
    j_guidance_path = conv_root / ".guidance-delivered.jsonl"
    j_guidance_path.write_bytes(d1_bytes + d_bad + d_large_valid)

    # 3) .<conv>-observation-acks.jsonl：有效确认 + 坏行 + 断电残尾
    a1_bytes = (json.dumps({"id": "obs-acked-1", "at": 110.0}, ensure_ascii=False) + "\n").encode("utf-8")
    a_bad = b"\x80{corrupt_obs_ack\n"
    a_tail_cut = b'{"id":"obs-cut-ack","at":'
    j_obs_ack_path = conv_root.parent / f".{conv_root.name}-observation-acks.jsonl"
    j_obs_ack_path.write_bytes(a1_bytes + a_bad + a_tail_cut)

    # 4) observations/<tid>.jsonl：已确认有效观察1 + 非法UTF-8坏行 + 未处理有效观察2 + 断电残尾
    o1 = dc_replace(
        observation_from_request(
            tid, {"thread_id": tid, "requires_main_agent": True, "summary": "已确认观察", "now": 108.0}
        )[0],
        observation_id="obs-acked-1",
    )
    o2 = dc_replace(
        observation_from_request(
            tid, {"thread_id": tid, "requires_main_agent": True, "summary": "待处理观察", "now": 109.0}
        )[0],
        observation_id="obs-pending-2",
    )
    o1_bytes = (json.dumps(o1.to_dict(), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    o_mid_bad = b"\xff\xfe{corrupt_observation_row}\n"
    o2_bytes = (json.dumps(o2.to_dict(), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    o_tail_cut = b'{"observation_id":"obs-power-cut"'
    obs_path = storage.observation_path(tid)
    obs_original = o1_bytes + o_mid_bad + o2_bytes + o_tail_cut
    obs_path.write_bytes(obs_original)

    # 触发首次搬家：绝不能抛错拦住切换
    live_store = ConversationStore(conv_root)
    pending_thread, thread_errs = live_store.guidance.pending_report("thread", tid)
    assert [e.guidance_id for e in pending_thread] == ["g-valid-large"]  # g-valid-1 已被 d1_bytes 标为 retired
    assert len(thread_errs) == 2
    assert [err["offset"] for err in thread_errs] == [
        len(g1_bytes),
        len(g1_bytes) + len(g_mid_bad) + len(g2_bytes),
    ]
    assert [e.guidance_id for e in live_store.guidance.pending("task", "task-nonl")] == [
        "g-valid-no-newline"
    ]
    assert live_store.guidance.ledger.delivered_at("g-other-deliv") == 106.0

    unhandled_obs, obs_errs = live_store.observations.unhandled_requiring_main_report(tid)
    assert obs_errs == []
    assert [e.observation_id for e in unhandled_obs] == ["obs-pending-2"]

    # 核验 conversation_guidance_errors 存下了原始字节、文件名、偏移与原因
    db_path = owner / "runtime.db"
    with closing(sqlite3.connect(db_path)) as conn:
        err_rows = conn.execute(
            "SELECT queue_name, byte_offset, error_text, raw_bytes "
            "FROM conversation_guidance_errors ORDER BY queue_name, byte_offset"
        ).fetchall()
    by_key = {(r[0], int(r[1])): (str(r[2]), bytes(r[3])) for r in err_rows}
    assert by_key[(q_thread_path.name, len(g1_bytes))][1] == g_mid_bad
    assert by_key[(q_thread_path.name, len(g1_bytes) + len(g_mid_bad) + len(g2_bytes))][1] == g_tail_cut
    assert by_key[(".guidance-delivered.jsonl", len(d1_bytes))][1] == d_bad
    assert by_key[(j_obs_ack_path.name, len(a1_bytes))][1] == a_bad
    assert by_key[(j_obs_ack_path.name, len(a1_bytes) + len(a_bad))][1] == a_tail_cut
    assert all(reason for reason, _raw in by_key.values())

    # 先对原位导回 1208 做快照验证：原始字节按原位置写回老文件
    export_target = tmp_path / f"rollback_1208_{channel}"
    export_guidance_from_owner = export_person  # 先用 target_root 验证原样字节，再测真实说话+原位 export_person
    from agent_py_agent.agent.conversation.guidance_pending_index import export_guidance_to_files
    from agent_py_agent.agent.conversation.observation_index import export_observations_to_files

    export_guidance_to_files(owner, target_root=export_target)
    export_observations_to_files(owner, target_root=export_target)
    rel_conv = conv_root.relative_to(owner)
    exported_q_thread = export_target / rel_conv / "guidance" / q_thread_path.name
    assert exported_q_thread.read_bytes() == q_thread_original
    exported_obs = export_target / rel_conv / "observations" / obs_path.name
    assert exported_obs.read_bytes() == obs_original
    exported_deliv = export_target / rel_conv / ".guidance-delivered.jsonl"
    assert d_bad in exported_deliv.read_bytes()
    exported_obs_ack = (export_target / rel_conv).parent / j_obs_ack_path.name
    assert exported_obs_ack.read_bytes() == a1_bytes + a_bad + a_tail_cut

    # 搬家完成后，这个人照常在同一会话追加插话并照常说话
    g_after = live_store.guidance.append(
        {"target_type": "thread", "target_id": tid, "message": "搬家后继续发插话"}
    )
    assert g_after.guidance_id in [e.guidance_id for e in live_store.guidance.pending("thread", tid)]
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            enable_plugins=False,
            my_agent_home=str(home),
            my_agent_owner_provider=identity.provider,
            my_agent_owner_kind=identity.owner_kind,
            my_agent_owner_id=identity.owner_id,
        ),
        owner,
    )
    agent.backend = get_backend("echo", agent.config)
    reply = agent.run("断电恢复后照常说话")
    assert reply

    # 正式原位回退 1208 总入口 export_person 清空全部新表并还原老文件
    written = export_guidance_from_owner(owner)
    assert q_thread_path in written and obs_path in written
    assert g_mid_bad in q_thread_path.read_bytes() and g_tail_cut in q_thread_path.read_bytes()
    assert o_mid_bad in obs_path.read_bytes()
    kept_files.close_connections(owner, scope="user")
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM conversation_guidance_errors").fetchone()[0] == 0




