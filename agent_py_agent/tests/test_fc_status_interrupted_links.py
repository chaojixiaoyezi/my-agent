"""F-C：线程上停放（interrupted）的任务链接超过 32 条时，/status 仍能精确判定空闲；活动集成员含义不变。

线程记录持久保存 interrupted_task_ids（active_task_ids 的有序子集）作为状态查询的跳读提示：停放先写链接再标记，
重开先摘标记再写链接再更新索引；维护巡检补齐旧线程缺失的标记并摘除陈旧标记。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation import store_audits, store_tasks
from agent_py_agent.agent.conversation.audit_lifecycle import resolve_exact_active_audit
from agent_py_agent.agent.conversation.background_idle_evidence import idle_activity_evidence
from agent_py_agent.agent.conversation.background_team_lifecycle import BACKGROUND_IDENTITY_KEY
from agent_py_agent.agent.conversation.business_contracts import BackgroundAgentIdentity
from agent_py_agent.agent.conversation.models import MODEL_HIDDEN_THREAD_FIELDS, ConversationThread
from agent_py_agent.agent.conversation.named_work import _select_named_audit
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_service, request_context
from agent_py_agent.agent.gateway_parts.control_service import execute_gateway_conversation_control
from agent_py_agent.agent.gateway_parts.io import write_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
from agent_py_agent.tests.test_gateway_conversation_control import _command, _request, _scope
from agent_py_agent.tests.test_gateway_delegated_scope_contract import _gateway, _post


# 函数用途: 建一个独立会话库及其中一个线程，返回 (库, 线程 id)。
def _store(tmp_path, conversation="c"):
    owner_home = tmp_path / "owner"
    owner_home.mkdir(exist_ok=True)
    store = ConversationStore(tmp_path / "conversations")
    return store, _thread(store, owner_home, conversation)


# 函数用途: 在已有库里按会话标识取得或新建线程。
def _thread(store, owner_home, conversation):
    return store.threads.get_or_create({
        "canonical_user_id": "u", "channel": "feishu", "channel_user_id": "u",
        "channel_conversation_id": conversation, "owner_id": "local/main", "owner_home": str(owner_home),
    }).thread_id


# 函数用途: 经正式 bind/update_status 入口绑定 count 条主任务并逐条停放为 interrupted，返回按绑定顺序的 id。
def _park(store, thread_id, count, *, prefix="gwreq-fc", **fields):
    ids = tuple(f"{prefix}-{number:04d}" for number in range(1, count + 1))
    for task_id in ids:
        store.tasks.bind({"thread_id": thread_id, "task_id": task_id, "goal": task_id, "status": "active", **fields})
        assert store.tasks.update_status({"task_id": task_id, "status": "interrupted", "expected_status": "active"})
    return ids


# 函数用途: 记录状态视图经 link_report 核读的任务 id（只观察，原样调用）。
def _link_reads(monkeypatch, store):
    reads = []
    original = store.tasks.link_report

    def counting(thread_id, task_id):
        reads.append(task_id)
        return original(thread_id, task_id)

    monkeypatch.setattr(store.tasks, "link_report", counting)
    return reads


# 函数用途: 用最新线程记录调用状态视图的活动链接判定（不读子代理规范状态）。
def _indexed(store, thread_id):
    return control_service._status_view_indexed_tasks(store, store.threads.require(thread_id), subagent_workspace=None)


# 函数用途: 从线程阶段起跑维护巡检分页直到整轮扫描结束。
def _heal(store):
    cursor = {"phase": "threads"}
    for _ in range(64):
        report = store.gc_stale_ledger_records(cursor=cursor)
        assert not report["errors"], report
        if report.get("scan_complete"):
            return report
        cursor = json.loads(json.dumps(report["cursor"]))
    pytest.fail("维护巡检没有在预期页数内结束")


# 函数用途: 记录某个链接文件开始写入时，线程文件里是否仍带该任务的已中断标记。
def _record_mark_at_link_write(monkeypatch, module, store, thread_id, task_id):
    observed = []
    original = module.update_json_file_atomic
    link_path = store.storage.task_path(task_id)
    thread_path = store.storage.thread_path(thread_id)

    def recording(path, updater, **kwargs):
        if path == link_path:
            payload = json.loads(thread_path.read_text(encoding="utf-8"))
            observed.append(task_id in payload.get("interrupted_task_ids", []))
        return original(path, updater, **kwargs)

    monkeypatch.setattr(module, "update_json_file_atomic", recording)
    return observed


# 函数用途: 在测试网关的会话库里为 chat 通道会话取得或新建线程。
def _gateway_thread(agent, session):
    return agent.conversation_store.threads.get_or_create({
        "canonical_user_id": "local-agent", "channel": "chat", "channel_user_id": "local-agent",
        "channel_conversation_id": session, "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir),
    }).thread_id


# 函数用途: 经网关 HTTP 控制入口执行一条会话命令；写类命令须带消息身份。
# 状态视图按会话缓存已发表帧（约 2 秒内复用），所以每个用例对同一会话只在状态改变后发一次 /status。
def _control(server, agent, session, command, *, message_id=""):
    body = {"command": command, "conversation_id": session}
    if message_id:
        body["metadata"] = {"message_id": message_id}
    return _post(server, agent, "/control", body, user="local-agent", channel="chat", conversation=session)


# 设计用例 1：40 条停放的主任务链接下 /status 空闲；成员与标记按序保留，查询不改链接和线程字节。
def test_status_is_idle_with_forty_interrupted_main_links(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch) as (server, agent, _paths):
        session = "fc-forty"
        store = agent.conversation_store
        thread_id = _gateway_thread(agent, session)
        ids = _park(store, thread_id, 40)
        files = [store.storage.thread_path(thread_id), *(store.storage.task_path(task_id) for task_id in ids)]
        before = [path.read_bytes() for path in files]
        code, result = _control(server, agent, session, "/status")
        assert code == 200, result
        assert result["ok"] is True, result
        assert result["task_status"]["state"] == "idle", result
        assert [path.read_bytes() for path in files] == before
        assert {store.tasks.load(task_id).status for task_id in ids} == {"interrupted"}
        thread = store.threads.require(thread_id)
        assert thread.active_task_ids == ids
        assert thread.interrupted_task_ids == ids


# 设计用例 2：已标记链接零读取，上限只作用于其余候选；33 条未停放链接仍按上限直接拒绝且不读。
def test_marked_links_cost_no_reads_and_cap_applies_to_remaining_candidates(tmp_path, monkeypatch):
    store, thread_id = _store(tmp_path)
    _park(store, thread_id, 40)
    live = ("gwreq-fc-live-1", "gwreq-fc-live-2")
    for task_id in live:
        store.tasks.bind({"thread_id": thread_id, "task_id": task_id, "goal": task_id, "status": "active"})
    crowded = _thread(store, tmp_path / "owner", "crowded")
    for number in range(33):
        store.tasks.bind({"thread_id": crowded, "task_id": f"gwreq-fc-busy-{number:04d}", "goal": "g", "status": "active"})
    reads = _link_reads(monkeypatch, store)
    assert len(store.threads.require(thread_id).active_task_ids) == 42
    # 两条活动主任务仍是未结束工作，结果保持未定；关键是只核读这两条。
    assert _indexed(store, thread_id) == (False, ())
    assert reads == list(live)
    reads.clear()
    assert _indexed(store, crowded) == (False, ())
    assert reads == []


# 设计用例 3（直接重开）：重开最早的停放任务先摘标记再写链接；仍在活动集、不再标记，并重新成为状态候选。
def test_resume_oldest_releases_mark_before_link_write(tmp_path, monkeypatch):
    store, thread_id = _store(tmp_path)
    ids = _park(store, thread_id, 40)
    oldest = ids[0]
    parked = json.loads(store.storage.thread_path(thread_id).read_text(encoding="utf-8")).get("interrupted_task_ids")
    observed = _record_mark_at_link_write(monkeypatch, store_tasks, store, thread_id, oldest)
    link = store.tasks.update_status({"task_id": oldest, "status": "active", "expected_status": "interrupted"})
    assert link is not None and link.status == "active"
    reads = _link_reads(monkeypatch, store)
    assert _indexed(store, thread_id) == (False, ())
    assert reads == [oldest]
    assert parked == list(ids)
    assert observed == [False]
    thread = store.threads.require(thread_id)
    assert thread.active_task_ids == ids
    assert thread.interrupted_task_ids == ids[1:]


# 设计用例 3（/goal resume）：沿既有“恢复后首个工作沿用目标目录”流程，40 条停放兄弟任务只让目标任务解除标记。
def test_goal_resume_among_forty_interrupted_siblings_keeps_goal_workspace(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.task_promotion import promote_current_conversation_task

    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths(agent)
    created = execute_gateway_conversation_control(agent, paths, _command("/goal 持续完成数据整理"), _scope())
    store = agent.conversation_store
    thread = store.threads.resolve(channel="feishu", channel_conversation_id="c-1", channel_user_id="u-1")
    task_root = tmp_path / "tasks" / "2026-07-16" / "resume-demo"
    task_root.mkdir(parents=True)
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": created.request_id, "goal": "持续完成数据整理",
                      "task_path": str(task_root), "status": "active"})
    siblings = _park(store, thread.thread_id, 40)
    paths.processing.mkdir(parents=True, exist_ok=True)
    payload = _request("req-live-goal")
    payload["conversation_runtime"] = {"thread_id": thread.thread_id, "task_id": created.request_id,
                                       "task_path": str(task_root)}
    write_json_file(paths.processing / "req-live-goal.json", payload)
    execute_gateway_conversation_control(agent, paths, _command("/stop"), _scope())
    assert store.tasks.load(created.request_id).status == "interrupted"
    thread_path = store.storage.thread_path(thread.thread_id)
    stopped_marks = json.loads(thread_path.read_text(encoding="utf-8")).get("interrupted_task_ids")

    resumed = execute_gateway_conversation_control(agent, paths, _command("/goal resume"), _scope())
    assert resumed.ok
    current = store.threads.require(thread.thread_id)
    assert store.tasks.load(created.request_id).status == "active"
    assert current.active_task_ids == (created.request_id, *siblings)
    reads = _link_reads(monkeypatch, store)
    control_service._status_view_indexed_tasks(store, current, subagent_workspace=None)
    assert reads == [created.request_id]
    assert stopped_marks == [created.request_id, *siblings]
    assert current.interrupted_task_ids == siblings

    attrs = {
        "conversation_thread_id": thread.thread_id,
        "conversation_task_id": created.request_id,
        "run_workspace": {"task_root": str(task_root), "output_dir": str(task_root / "output"),
                          "work_dir": str(task_root / "work")},
    }
    agent._current_run_params = RunParams(request_id="req-resume-tool", run_id="req-resume-tool",
                                          task_id="req-resume-tool", source="gateway", task_attributes=attrs)
    try:
        result = promote_current_conversation_task(agent)
    finally:
        del agent._current_run_params
    goal = store.goals.load(thread.thread_id)
    assert result is not None and result.task_id == created.request_id
    assert result.task_path == str(task_root)
    assert goal is not None and goal.status == "active" and goal.task_id == created.request_id


# 设计用例 4：精确绑定的请求在 40 条已标记兄弟中仍选中最早的停放任务目录。
def test_bound_request_selects_old_interrupted_task_among_marked_siblings(tmp_path):
    store, thread_id = _store(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ids = _park(store, thread_id, 40, task_path=str(workspace))
    thread = store.threads.require(thread_id)
    assert thread.interrupted_task_ids == ids
    errors = request_context._GatewayLoadErrors()
    selected = request_context._gateway_workspace_task(
        store, thread, None, errors, request_id="request",
        request={"id": "request", "conversation_runtime": {"request_id": "request", "thread_id": thread_id,
                                                           "task_id": ids[0]}},
    )
    assert not errors
    assert selected is not None
    assert (selected.task_id, selected.status, selected.task_path) == (ids[0], "interrupted", str(workspace))


# 设计用例 5：摘标记后链接 CAS 未命中（预期状态不符），按链接现状补回标记，时间戳与成员不变。
def test_missed_cas_after_release_restores_the_mark(tmp_path, monkeypatch):
    store, thread_id = _store(tmp_path)
    ids = _park(store, thread_id, 40)
    before = store.threads.require(thread_id)
    released = []
    original = store.tasks.release_interrupted_index

    def recording(thread, task):
        released.append(original(thread, task))
        return released[-1]

    monkeypatch.setattr(store.tasks, "release_interrupted_index", recording)
    # 能力授权路径按 expected_status=blocked 重开；链接实际是 interrupted，CAS 不命中。
    assert store.tasks.update_status({"task_id": ids[0], "status": "active", "expected_status": "blocked"}) is None
    assert released == [True]
    after = store.threads.require(thread_id)
    assert store.tasks.load(ids[0]).status == "interrupted"
    assert after.interrupted_task_ids == ids
    assert (after.active_task_ids, after.updated_at, after.task_history_version) == (
        before.active_task_ids, before.updated_at, before.task_history_version)


# 设计用例 6：摘标记后链接写入失败（一次 I/O 错误）：链接保持 interrupted 且未标记，状态照常核读该条，巡检补回标记。
def test_link_write_failure_after_release_is_read_until_heal_marks_it_again(tmp_path, monkeypatch):
    store, thread_id = _store(tmp_path)
    ids = _park(store, thread_id, 40)
    oldest = ids[0]
    link_path = store.storage.task_path(oldest)
    link_bytes = link_path.read_bytes()
    original = store_tasks.update_json_file_atomic

    def failing(path, updater, **kwargs):
        if path == link_path:
            raise OSError("simulated link write failure")
        return original(path, updater, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store_tasks, "update_json_file_atomic", failing)
        with pytest.raises(OSError, match="simulated link write failure"):
            store.tasks.update_status({"task_id": oldest, "status": "active", "expected_status": "interrupted"})
    assert link_path.read_bytes() == link_bytes
    reads = _link_reads(monkeypatch, store)
    assert _indexed(store, thread_id) == (True, ())
    assert reads == [oldest]
    thread = store.threads.require(thread_id)
    assert thread.active_task_ids == ids
    assert thread.interrupted_task_ids == ids[1:]
    _heal(store)
    reads.clear()
    assert _indexed(store, thread_id) == (True, ())
    assert reads == []
    healed = store.threads.require(thread_id)
    assert healed.interrupted_task_ids == ids
    assert healed.updated_at == thread.updated_at


# 设计用例 7：旧线程（无标记键）40 条停放链接先是“未知”，巡检分页后空闲；巡检同时摘除活动链接上的陈旧标记。
def test_legacy_thread_becomes_idle_after_heal_and_stale_mark_is_removed(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch) as (server, agent, _paths):
        session = "fc-legacy"
        store = agent.conversation_store
        thread_id = _gateway_thread(agent, session)
        ids = _park(store, thread_id, 40)
        path = store.storage.thread_path(thread_id)
        legacy = json.loads(path.read_text(encoding="utf-8"))
        parked_marks = legacy.pop("interrupted_task_ids", None)
        write_json_file_atomic(path, legacy)
        # 旧线程：40 条候选超过上限，状态判定不读链接直接未定（/status 即 STATUS_TASK_LINKS_UNSETTLED）。
        reads = _link_reads(monkeypatch, store)
        assert _indexed(store, thread_id) == (False, ())
        assert reads == []

        stale_session = "fc-stale-mark"
        stale_thread = _gateway_thread(agent, stale_session)
        store.tasks.bind({"thread_id": stale_thread, "task_id": "gwreq-fc-live", "goal": "g", "status": "active"})
        stale_path = store.storage.thread_path(stale_thread)
        write_json_file_atomic(stale_path, {**json.loads(stale_path.read_bytes()), "interrupted_task_ids": ["gwreq-fc-live"]})
        before = store.threads.require(thread_id)

        _heal(store)
        code, result = _control(server, agent, session, "/status")
        assert code == 200, result
        assert result["ok"] is True and result["task_status"]["state"] == "idle", result
        assert parked_marks == list(ids)
        healed = store.threads.require(thread_id)
        assert healed.active_task_ids == ids
        assert healed.interrupted_task_ids == ids
        assert (healed.updated_at, healed.task_history_version) == (before.updated_at, before.task_history_version)
        assert store.threads.require(stale_thread).interrupted_task_ids == ()
        assert "interrupted_task_ids" not in json.loads(stale_path.read_text(encoding="utf-8"))


# 设计用例 8：Audit 从 interrupted 重开（准备或重新激活）先摘标记再写链接，之后仍在活动集且不再标记。
@pytest.mark.parametrize("operation", ["reopen_prepare", "reactivate"])
def test_audit_reopen_from_interrupted_releases_mark_before_link_write(tmp_path, monkeypatch, operation):
    store, thread_id = _store(tmp_path)
    siblings = _park(store, thread_id, 40)
    audit = "gwreq-fc-audit"
    store.tasks.bind({"thread_id": thread_id, "task_id": audit, "goal": "周报核对", "status": "active",
                      "work_kind": "audit", "work_name": "weekly"})
    assert store.tasks.update_status({"task_id": audit, "status": "interrupted", "expected_status": "active"})
    assert store.threads.require(thread_id).interrupted_task_ids == (*siblings, audit)
    observed = _record_mark_at_link_write(monkeypatch, store_audits, store, thread_id, audit)
    if operation == "reopen_prepare":
        link = store.audits.reopen_prepare({"task_id": audit, "prompt": "补充核对范围",
                                            "prepare_request_id": "prepare-1"})
        expected_status = "preparing"
    else:
        link = store.audits.reactivate({"task_id": audit, "goal": "周报核对", "duration_seconds": 600})
        expected_status = "active"
    assert link is not None and link.status == expected_status
    assert observed == [False]
    thread = store.threads.require(thread_id)
    assert thread.active_task_ids == (*siblings, audit)
    assert thread.interrupted_task_ids == siblings


# 设计用例 9：前任线程 40 条已标记链接加 1 个活动根，/status 列出该根而不报读取预算缺口。
def test_status_roots_skip_marked_links_of_predecessor_thread(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch) as (server, agent, _paths):
        session = "fc-roots"
        store = agent.conversation_store
        earlier = _gateway_thread(agent, session)
        _park(store, earlier, 40)
        root = "gwreq-fc-root"
        store.tasks.bind({"thread_id": earlier, "task_id": root, "goal": "后台整理", "status": "active"})
        code, result = _control(server, agent, session, "/new", message_id="fc-roots-new")
        assert code == 200 and result["ok"], result
        code, result = _control(server, agent, session, "/status")
        assert code == 200 and result["ok"], result
        status = result["task_status"]
        assert status.get("background_roots_gap") != "STATUS_ROOTS_SOURCE_BUDGET", status
        assert [(row["thread_id"], row["kind"], row["run_ids"]) for row in status["background_roots"]] == [
            (earlier, "main", [root])]


# 设计用例 10：BLOCKED 链接从不标记；在 40 条已标记兄弟中仍被核读，规范状态转为 RUNNING 时报告运行中。
def test_blocked_link_is_never_marked_and_still_reports_running(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch) as (server, agent, _paths):
        session = "fc-blocked"
        store = agent.conversation_store
        thread_id = _gateway_thread(agent, session)
        siblings = _park(store, thread_id, 40)
        task = agent.subagents.create_run(goal="等待授权的子代理", attributes={"conversation_thread_id": thread_id})
        store.tasks.bind({"thread_id": thread_id, "task_id": task.id, "goal": task.goal, "status": "active"})
        task.status = "BLOCKED"
        agent.subagents.persistence.save(task)
        assert store.tasks.update_status({"task_id": task.id, "status": "BLOCKED", "expected_status": "active"})
        thread = store.threads.require(thread_id)
        assert thread.active_task_ids == (*siblings, task.id)
        # 规范状态仍为 BLOCKED（同 owner、无执行轮）时只核读这一条并判定已结束。
        workspace = Path(runtime_paths_for_agent(agent.config, agent.home_paths.owner_home_dir,
                                                 agent.home_paths)["subagent_workspace"])
        reads = _link_reads(monkeypatch, store)
        assert control_service._status_view_indexed_tasks(
            store, thread, subagent_workspace=workspace, owner_home_dir=agent.home_paths.owner_home_dir,
            owner_id=agent.home_paths.owner_id) == (True, ())
        assert reads == [task.id]
        task.status = "RUNNING"
        agent.subagents.persistence.save(task)
        code, result = _control(server, agent, session, "/status")
        assert code == 200 and result["ok"], result
        assert result["task_status"]["state"] == "running", result
        assert result["task_status"]["subagent_running"] == 1, result
        assert thread.interrupted_task_ids == siblings
        assert store.threads.require(thread_id).interrupted_task_ids == siblings


# 设计用例 11（成员语义）：命名工作查找、空闲退役仍看到停放链接；停放不推进 updated_at 与历史版本。
def test_membership_readers_still_see_marked_links_and_parking_keeps_recency(tmp_path):
    store, thread_id = _store(tmp_path)
    siblings = _park(store, thread_id, 40)
    audit = "gwreq-fc-audit"
    store.tasks.bind({"thread_id": thread_id, "task_id": audit, "goal": "周报核对", "status": "active",
                      "work_kind": "audit", "work_name": "weekly"})
    assert store.tasks.update_status({"task_id": audit, "status": "interrupted", "expected_status": "active"})
    assert store.threads.require(thread_id).interrupted_task_ids == (*siblings, audit)
    assert resolve_exact_active_audit(store, thread_id, "weekly").task_id == audit
    assert _select_named_audit(store, thread_id, "weekly") == (audit, "")

    bg_store = ConversationStore(tmp_path / "bg" / "conversations")
    home = SimpleNamespace(owner_id="local/alice", owner_kind="member", owner_provider="local",
                           owner_home_dir=tmp_path / "bg", owner_scheduler_dir=tmp_path / "bg" / "scheduler")
    host = SimpleNamespace(conversation_store=bg_store, home_paths=home,
                           idle_subagent_workspace=tmp_path / "bg" / "subagents")
    identity = BackgroundAgentIdentity("bg", "origin", None, None, "available", "reuse", 1)
    bg_store.threads.write(ConversationThread(
        "bg", "alice", owner_id=home.owner_id, owner_home=str(tmp_path / "bg"), created_at=100, updated_at=200,
        metadata={BACKGROUND_IDENTITY_KEY: identity.to_dict()}))
    ids = tuple(f"gwreq-fc-bg-{number:04d}" for number in range(1, 41))
    for task_id in ids:
        bg_store.tasks.bind({"thread_id": "bg", "task_id": task_id, "goal": task_id, "status": "active", "now": 300})
    bound = bg_store.threads.require("bg")
    for task_id in ids:
        assert bg_store.tasks.update_status({"task_id": task_id, "status": "interrupted",
                                             "expected_status": "active", "now": 400})
    parked = bg_store.threads.require("bg")
    assert parked.interrupted_task_ids == ids
    assert (parked.active_task_ids, parked.updated_at, parked.task_history_version) == (
        bound.active_task_ids, bound.updated_at, bound.task_history_version)
    assert idle_activity_evidence(host, parked, now=1000, idle_seconds=100).reason == "idle_thread_tasks_outstanding"


# 设计用例 11（序列化）：无停放链接时线程字节与旧格式相同；标记不进入模型上下文，重开后字节回到原样；坏形状按空处理。
def test_thread_bytes_stay_compatible_and_marks_stay_out_of_model_context(tmp_path):
    store, thread_id = _store(tmp_path)
    task_id = "gwreq-fc-0001"
    store.tasks.bind({"thread_id": thread_id, "task_id": task_id, "goal": "g", "status": "active"})
    path = store.storage.thread_path(thread_id)
    plain = path.read_bytes()
    assert b"interrupted_task_ids" not in plain
    assert json.loads(json.dumps(ConversationThread.from_dict(json.loads(plain)).to_dict())) == json.loads(plain)
    context_before = json.dumps(store.context_bundle(thread_id)["thread"], sort_keys=True)

    assert store.tasks.update_status({"task_id": task_id, "status": "interrupted", "expected_status": "active"})
    parked = json.loads(path.read_bytes())
    assert parked.pop("interrupted_task_ids") == [task_id]
    assert parked == json.loads(plain)
    assert "interrupted_task_ids" in MODEL_HIDDEN_THREAD_FIELDS
    assert json.dumps(store.context_bundle(thread_id)["thread"], sort_keys=True) == context_before

    assert store.tasks.update_status({"task_id": task_id, "status": "active", "expected_status": "interrupted"})
    assert path.read_bytes() == plain
    for value in ("gwreq", [""], [1], [task_id, None], {"id": task_id}, None):
        assert ConversationThread.from_dict({**json.loads(plain), "interrupted_task_ids": value}).interrupted_task_ids == ()
