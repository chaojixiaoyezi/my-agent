"""ag18：前台请求组装单次读取 Goal JSON 并按 task_id 复用已加载任务。"""
from __future__ import annotations

import json
import logging
from collections import Counter
from pathlib import Path

from agent_py_agent.agent.conversation import store_io
from agent_py_agent.agent.conversation.models import ThreadGoal, ThreadTaskLink
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.request_context import (
    GatewayConversationLoadRequest,
    gateway_conversation_context,
)
from agent_py_agent.agent.gateway_parts.request_prompt import gateway_injections
from agent_py_agent.agent.settings import AgentConfig

COMPLETED_GOAL_COUNT = 400
UNFINISHED_GOAL_COUNT = 100
SHARED_UNFINISHED_GOAL_COUNT = 30
SHARED_TASK_ID = "task-shared-unfinished"
FOREGROUND_GOAL_ID = "goal-foreground-current"
FOREGROUND_TASK_ID = "task-foreground-current"
FOREGROUND_OBJECTIVE = "把前台请求的目标读取收敛为单次并按 task_id 复用已加载任务"


def _seed_500_goals_conversation(tmp_path: Path):
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(tmp_path / "home"),
            auto_save_memory=False,
        ),
        tmp_path,
    )
    store = agent.conversation_store
    thread = store.threads.get_or_create(
        {
            "canonical_user_id": "goals-once-user",
            "channel": "chat",
            "cwd": str(tmp_path),
            "owner_id": agent.home_paths.owner_id,
            "owner_home": str(agent.home_paths.owner_home_dir),
        }
    )
    store.messages.append(
        {"thread_id": thread.thread_id, "role": "user", "content": "上一轮进展核对"}
    )

    workspace = Path(agent.home_paths.owner_home_dir) / "tasks" / FOREGROUND_TASK_ID
    workspace.mkdir(parents=True, exist_ok=True)
    store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": FOREGROUND_TASK_ID,
            "goal": FOREGROUND_OBJECTIVE,
            "status": "active",
            "cancellation_scope": "foreground",
            "task_path": str(workspace),
        }
    )

    store.storage.tasks_dir.mkdir(parents=True, exist_ok=True)
    detached_task_ids = [SHARED_TASK_ID] + [
        f"task-detached-{index:02d}"
        for index in range(UNFINISHED_GOAL_COUNT - SHARED_UNFINISHED_GOAL_COUNT - 1)
    ]
    for index, task_id in enumerate(detached_task_ids):
        detached_link = ThreadTaskLink(
            thread_id=thread.thread_id,
            task_id=task_id,
            goal=f"后台命名任务 {task_id}",
            status="active",
            created_at=1700001000.0 + index,
            cancellation_scope="detached",
        )
        store.storage.task_path(task_id).write_text(
            json.dumps(detached_link.to_dict(), ensure_ascii=False),
            encoding="utf-8",
        )

    goals: list[ThreadGoal] = []
    for index in range(COMPLETED_GOAL_COUNT):
        goals.append(
            ThreadGoal(
                goal_id=f"goal-done-{index:03d}",
                thread_id=thread.thread_id,
                objective=f"已完成历史目标 {index:03d}",
                task_id=f"task-done-{index % 50:02d}",
                name=f"历史完成-{index:03d}" if index % 2 == 0 else "",
                status="complete",
                revision=1 + (index % 3),
                created_at=1700000000.0 + index,
                updated_at=1700000500.0 + index,
            )
        )

    unfinished_statuses = ("active", "paused", "blocked", "usage_limited", "budget_limited")
    for index in range(SHARED_UNFINISHED_GOAL_COUNT):
        goals.append(
            ThreadGoal(
                goal_id=f"goal-shared-{index:02d}",
                thread_id=thread.thread_id,
                objective=f"共享任务未完成目标 {index:02d}",
                task_id=SHARED_TASK_ID,
                name=f"共享巡检-{index:02d}" if index < 3 else "",
                status=unfinished_statuses[index % len(unfinished_statuses)],
                revision=2 + (index % 4),
                created_at=1700001000.0 + index,
                updated_at=1700001500.0 + index,
            )
        )

    detached_only_statuses = ("paused", "blocked", "usage_limited", "budget_limited")
    for index in range(UNFINISHED_GOAL_COUNT - SHARED_UNFINISHED_GOAL_COUNT - 1):
        goals.append(
            ThreadGoal(
                goal_id=f"goal-detached-{index:02d}",
                thread_id=thread.thread_id,
                objective=f"独立后台未完成目标 {index:02d}",
                task_id=f"task-detached-{index:02d}",
                name=f"独立巡检-{index:02d}" if index < 2 else "",
                status=detached_only_statuses[index % len(detached_only_statuses)],
                revision=1 + (index % 5),
                created_at=1700002000.0 + index,
                updated_at=1700002500.0 + index,
            )
        )

    goals.append(
        ThreadGoal(
            goal_id=FOREGROUND_GOAL_ID,
            thread_id=thread.thread_id,
            objective=FOREGROUND_OBJECTIVE,
            task_id=FOREGROUND_TASK_ID,
            name="前台主目标",
            status="active",
            token_budget=80000,
            duration_seconds=3600,
            tokens_used=4200,
            time_used_seconds=125,
            revision=5,
            created_at=1700003000.0,
            updated_at=1700003500.0,
        )
    )

    assert len(goals) == 500
    assert sum(1 for item in goals if item.status == "complete") == 400
    unfinished = [item for item in goals if item.status != "complete"]
    assert len(unfinished) == 100
    assert sum(1 for item in unfinished if item.task_id == SHARED_TASK_ID) == 30

    goal_path = store.storage.goal_path(thread.thread_id)
    goal_path.parent.mkdir(parents=True, exist_ok=True)
    goal_path.write_text(
        json.dumps(
            {"schema_version": 2, "goals": [item.to_dict() for item in goals]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    request = {
        "working_dir": str(tmp_path),
        "conversation": {"thread_id": thread.thread_id},
    }
    expected_task_ids = {FOREGROUND_TASK_ID, *detached_task_ids}
    return agent, store, thread, goal_path, request, expected_task_ids


def _install_goal_and_task_counters(monkeypatch, store, goal_path: Path):
    counters = {"goal_reads": 0}
    task_loads: Counter[str] = Counter()
    in_path_read = False
    orig_read_text = Path.read_text
    orig_read_bytes = Path.read_bytes
    orig_open = Path.open
    orig_private = store_io.read_private_text
    orig_task_load = store.tasks.load

    def counted_private(path):
        counters["goal_reads"] += path == goal_path
        return orig_private(path)

    def counted_read_text(self, *args, **kwargs):
        nonlocal in_path_read
        if self == goal_path:
            counters["goal_reads"] += 1
        previous = in_path_read
        in_path_read = True
        try:
            return orig_read_text(self, *args, **kwargs)
        finally:
            in_path_read = previous

    def counted_read_bytes(self):
        nonlocal in_path_read
        if self == goal_path:
            counters["goal_reads"] += 1
        previous = in_path_read
        in_path_read = True
        try:
            return orig_read_bytes(self)
        finally:
            in_path_read = previous

    def counted_open(self, *args, **kwargs):
        mode = args[0] if args else kwargs.get("mode", "r")
        if not in_path_read and self == goal_path and "r" in str(mode):
            counters["goal_reads"] += 1
        return orig_open(self, *args, **kwargs)

    def counted_task_load(task_id: str):
        task_loads[task_id] += 1
        return orig_task_load(task_id)

    monkeypatch.setattr(Path, "read_text", counted_read_text)
    monkeypatch.setattr(Path, "read_bytes", counted_read_bytes)
    monkeypatch.setattr(Path, "open", counted_open)
    monkeypatch.setattr(store_io, "read_private_text", counted_private)
    monkeypatch.setattr(store.tasks, "load", counted_task_load)
    return counters, task_loads


def _assemble_foreground_request(agent, request: dict, request_id: str = "req-goals-once"):
    context = gateway_conversation_context(
        GatewayConversationLoadRequest(
            agent,
            request,
            request_id,
            "继续推进当前目标",
            defer_compact=True,
        )
    )
    sections = gateway_injections(request, context)
    return context, sections


def test_foreground_request_reads_goal_file_once_and_loads_each_task_once(tmp_path, monkeypatch):
    agent, store, _thread, goal_path, request, expected_task_ids = _seed_500_goals_conversation(tmp_path)
    counters, task_loads = _install_goal_and_task_counters(monkeypatch, store, goal_path)

    context, sections = _assemble_foreground_request(agent, request, "req-1")
    assert context.thread_goal is not None
    assert len(sections) == 1

    max_loads = max(task_loads.values(), default=0)
    assert counters["goal_reads"] == 1 and max_loads <= 1, (
        f"goal_reads={counters['goal_reads']}, max_task_loads={max_loads}, "
        f"shared_task_loads={task_loads[SHARED_TASK_ID]}, total_task_loads={sum(task_loads.values())}"
    )
    assert task_loads[SHARED_TASK_ID] == 1
    assert set(task_loads) == expected_task_ids
    assert sum(task_loads.values()) == len(expected_task_ids)

    # 只在单次请求内部复用，不跨请求缓存：下一轮请求必须读到磁盘上的最新 revision 与取消范围变更。
    document = json.loads(goal_path.read_text(encoding="utf-8"))
    document["goals"][-1]["revision"] = 6
    document["goals"][-1]["objective"] = FOREGROUND_OBJECTIVE + "（第二轮更新）"
    goal_path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

    counters["goal_reads"] = 0
    task_loads.clear()
    next_context, _ = _assemble_foreground_request(agent, request, "req-2")
    assert counters["goal_reads"] == 1
    assert task_loads[SHARED_TASK_ID] == 1
    assert next_context.thread_goal is not None
    assert next_context.thread_goal["revision"] == 6
    assert next_context.thread_goal["objective"] == FOREGROUND_OBJECTIVE + "（第二轮更新）"


def test_foreground_request_goal_and_named_work_fragments_verbatim(tmp_path):
    agent, _store, thread, _goal_path, request, _expected_task_ids = _seed_500_goals_conversation(tmp_path)
    context, sections = _assemble_foreground_request(agent, request, "")

    expected_goal = {
        "goal_id": FOREGROUND_GOAL_ID,
        "revision": 5,
        "task_id": FOREGROUND_TASK_ID,
        "name": "前台主目标",
        "objective": FOREGROUND_OBJECTIVE,
        "status": "active",
        "token_budget": 80000,
        "tokens_used": 4200,
        "time_used_seconds": 125,
    }
    expected_named_work = tuple(
        sorted(
            (
                {"kind": "goal", "name": "共享巡检-00", "status": "active"},
                {"kind": "goal", "name": "共享巡检-01", "status": "paused"},
                {"kind": "goal", "name": "共享巡检-02", "status": "blocked"},
                {"kind": "goal", "name": "独立巡检-00", "status": "paused"},
                {"kind": "goal", "name": "独立巡检-01", "status": "blocked"},
                {"kind": "goal", "name": "前台主目标", "status": "active"},
            ),
            key=lambda item: (item["kind"], item["name"].casefold()),
        )
    )
    assert context.load_errors == ()
    assert context.thread_goal == expected_goal
    assert context.named_work == expected_named_work

    expected_section = "\n".join(
        [
            "# Conversation Context",
            f"- thread_id: {thread.thread_id}",
            "## Current Task Runtime",
            "- 这是该 thread 跨轮继承的任务状态；实际 cwd 以 Workspace Context 的唯一值为准。",
            "- 普通聊天、代码修改和其他工作都在同一个会话历史里；当前 User Task 直接决定本轮做什么。",
            "- 不要要求用户选择、开始、完成或关闭历史任务。task_progress 只是可选进度笔记，不控制后续轮次。",
            "- 当前任务没有执行者；若本轮需要工作，直接按当前 User Task 调用工具。",
            "- execution_running=false execution_state_available=true",
            "## Named Persistent Work",
            "- 下面 JSON 是当前会话仍未结束的命名 Goal，只提供名称与状态，不指定本轮要继续哪一项。",
            "- 用户明确要求停止其中一个精确名称时，调用 stop_named_work；不要改用普通任务列表或定时任务工具。",
            "- /stop 暂停前台任务及其 Goal；Esc 只中断当前轮。",
            json.dumps(
                list(expected_named_work),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
            "## Persistent Goal",
            "- 这是当前会话的目标状态；后续用户消息可能是纠偏、补充要求或临时提问，请结合历史理解并回应。",
            "- 相关纠偏不必写入 Goal 才生效；需求实质变化可用 update_goal 更新正文。不要要求用户必须用 /btw 才能纠偏。",
            "- 暂停、恢复、清除仍由显式 /goal 控制；普通聊天和目标正文编辑不改变暂停状态。",
            f"- {json.dumps(expected_goal, ensure_ascii=False, sort_keys=True)}",
        ]
    )
    assert sections == [expected_section]


def test_corrupt_goal_file_reports_same_error(tmp_path, caplog):
    agent, _store, thread, goal_path, request, _expected_task_ids = _seed_500_goals_conversation(tmp_path)
    goal_path.write_text("{CORRUPT_GOAL_JSON", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        context, sections = _assemble_foreground_request(agent, request, "req-corrupt")

    assert context.thread_goal is None
    assert context.named_work == ()
    assert context.load_errors == ()
    assert context.coverage == "partial"
    assert context.partial_reasons == (
        {
            "source": "conversation.goal.read",
            "code": "data_parse",
            "error_type": "JSONDecodeError",
            "coverage": "partial",
        },
    )
    expected_warning = {
        "category": "data_parse",
        "error_type": "JSONDecodeError",
        "message": "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
        "recoverable": True,
        "model_message": "本地状态或路径读取失败；请检查路径、权限、编码或刷新状态后继续。",
        "operator_message": "local read/parse failure",
        "context": "conversation.goal.read",
        "path": str(goal_path),
    }
    assert context.load_warnings == (expected_warning, expected_warning)
    degraded_logs = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("GATEWAY_CONTEXT_DEGRADED ")
    ]
    assert degraded_logs == [
        f"GATEWAY_CONTEXT_DEGRADED thread={thread.thread_id} request=req-corrupt "
        "sources=conversation.goal.read reasons=conversation.goal.read:JSONDecodeError"
    ]
    assert sections == [
        "\n".join(
            [
                "# Conversation Context",
                f"- thread_id: {thread.thread_id}",
                "## Current Task Runtime",
                "- 这是该 thread 跨轮继承的任务状态；实际 cwd 以 Workspace Context 的唯一值为准。",
                "- 普通聊天、代码修改和其他工作都在同一个会话历史里；当前 User Task 直接决定本轮做什么。",
                "- 不要要求用户选择、开始、完成或关闭历史任务。task_progress 只是可选进度笔记，不控制后续轮次。",
                "- 当前任务没有执行者；若本轮需要工作，直接按当前 User Task 调用工具。",
                "- execution_running=false execution_state_available=true",
            ]
        )
    ]
