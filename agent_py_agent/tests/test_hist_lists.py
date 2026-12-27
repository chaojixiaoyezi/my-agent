"""同一次只读查询在两种老化规模上的结果、会话核验次数与执行计划。"""
from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.agent_core.orchestration.tools import list_owner_sessions as listing
from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.conversation.models import ChannelBinding, ConversationThread
from agent_py_agent.agent.conversation.self_map_work import register_work_section, work_projection
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.thread_read_index import publish_thread
from agent_py_agent.agent.tooling import self_map_tool as maps
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)


# 函数用途: 在真实的用户库写入两档已结束的会话，混入同分、内部和外户记录。
def _home(root, size, identity):
    base = home_paths(root / "home")
    home = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    owner = home.owner_home_dir
    store = ConversationStore(owner / "conversations")
    template = ConversationThread("here", "u", owner_id=home.owner_id, owner_home=str(owner), updated_at=10000.0)
    with kept_files.transaction(owner, scope="user"):
        for i in range(size):
            thread = replace(template, thread_id=f"old-{i:05d}", status="archived", updated_at=float(i + 1))
            kept_files.write(store.storage.thread_path(thread.thread_id), json.dumps(thread.to_dict()).encode())
    with kept_files.transaction(owner, scope="user"):
        store.threads.write(template)
        store.threads.write(replace(template, thread_id="also", channel_bindings=(
            ChannelBinding("feishu", "chat", "u", "u", "also"),)))
        store.threads.write(replace(template, thread_id="other", owner_home=str(root / "elsewhere"), updated_at=11000.0))
        for i in range(12):
            store.threads.write(replace(template, thread_id=f"inner-{i}", metadata={"thread_kind": "agent"}, updated_at=12000.0))
    return SimpleNamespace(home_paths=home, conversation_store=store, tools=SimpleNamespace(workspace_root=root),
                           config=SimpleNamespace(),
                           _capability_config_runtime_snapshot=SimpleNamespace(config=CapabilityConfig()),
                           _current_run_params=SimpleNamespace(task_attributes={"conversation_thread_id": "here"}))


# 函数用途: 冻结改前工具的全量选择顺序，比较完整公开字段和可发类型。
def _old_list(agent, limit):
    with kept_files.readonly_snapshot(agent.home_paths.owner_home_dir):
        threads, errors = agent.conversation_store.threads.list_report(limit=0)
    home = listing._owner_home(agent)
    rows = [listing._session_row(t, listing._caller_identity(agent), "here", agent._capability_config_runtime_snapshot.config)
            for t in threads if listing._listable(t, home)]
    rows.sort(key=lambda row: row["last_activity_at"], reverse=True)
    return dict(sessions=rows[:limit], current_thread_id="here", returned=min(len(rows), limit),
                truncated=len(rows) > limit, unreadable_records=len(errors))


# 函数用途: 直接数原记录核验，包含指纹缓存命中和损坏行。
def _measure(threads, action):
    with patch.object(threads, "_load_path_report", wraps=threads._load_path_report) as loads:
        result = action()
    return result, loads.call_count


# 函数用途: 确认过滤后补足页、同分顺序和当前会话标记，重开对象后看见别的写者。
@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_lists")])
def test_list_visible_sessions(tmp_path, identity):
    counts = []
    for size in (200, 2000):
        agent = _home(tmp_path / str(size), size, identity)
        store = agent.conversation_store
        tool = listing.ListOwnerSessionsTool(agent)
        broken = store.storage.thread_path("damaged")
        kept_files.write(broken, b'{"bad":')
        publish_thread(store.threads, broken)
        for limit in (1, 5, 20):
            expected = _old_list(agent, limit)
            with kept_files.readonly_snapshot(agent.home_paths.owner_home_dir):
                outcome, calls = _measure(store.threads, lambda: tool.execute({"limit": limit}))
            assert outcome.ok and json.loads(outcome.output) == expected
            if limit == 5:
                counts.append(calls)
        writer = ConversationStore(store.storage.root, initialize=False)
        writer.threads.write(replace(writer.threads.require("old-00001"), updated_at=15000.0))
        agent.conversation_store = ConversationStore(store.storage.root, initialize=False)
        with kept_files.readonly_snapshot(agent.home_paths.owner_home_dir):
            assert json.loads(tool.execute({"limit": 1}).output) == _old_list(agent, 1)
    print("list_owner_sessions", counts)
    assert counts[1] <= counts[0] + 2 and max(counts) <= 24


# 函数用途: 游标按语义比较，指纹由各版自己生成并在下一页校验。
def _public_page(page):
    result = json.loads(json.dumps(page))
    if page["next_cursor"]:
        cursor = json.loads(base64.urlsafe_b64decode(page["next_cursor"]))
        result["next_cursor"] = result["next_read"]["arguments"]["cursor"] = cursor["offset"]
    return result


# 函数用途: 旧版全投影作对照，检查跨来源合并、默认压页、单条、目录变更和换对象续页。
def test_work_pages(tmp_path):
    counts = []
    for size in (200, 2000):
        agent = _home(tmp_path / str(size), size, OwnerIdentity.local_main())
        store = agent.conversation_store
        broken = store.storage.thread_path("damaged")
        kept_files.write(broken, b'{"bad":')
        publish_thread(store.threads, broken)
        snapshot = SimpleNamespace(available_tool_names=(), snapshot_hash="work", runtime=lambda name: None)
        context = maps.SelfMapReadContext(agent, SimpleNamespace(runtime_snapshot=snapshot), frozenset(), thread_id="here")
        sections = maps.SelfMapRegistry()
        register_work_section(sections)
        tool = maps.SelfMapTool(agent, sections)
        params = {"section": "work", "limit": 5}
        old = replace(work_projection(context), title=sections.get("work").title)
        assert "SELF_MAP_SESSION_RECORD_UNREADABLE" in old.errors
        expected = maps._page(params, context, old)
        page, calls = _measure(store.threads, lambda: tool._query(params, context))
        assert _public_page(page) == _public_page(expected)
        assert page["remaining"] == size - 2 and page["total"] is None
        agent.conversation_store = ConversationStore(store.storage.root, initialize=False)
        second = {**params, "cursor": page["next_cursor"]}
        page2, calls2 = _measure(agent.conversation_store.threads, lambda: tool._query(second, context))
        assert _public_page(page2) == _public_page(maps._page(expected["next_read"]["arguments"], context, old))
        compact = {"section": "work"}
        assert _public_page(tool._query(compact, context)) == _public_page(maps._page(compact, context, old))
        item = {"section": "work", "item": "thread:old-00099"}
        detail, exact = _measure(agent.conversation_store.threads, lambda: tool._query(item, context))
        assert detail["item"]["id"] == item["item"] and detail["item"]["state"] == "archived"
        for hidden in ("other", "inner-1", "../other"):
            with pytest.raises(ValueError):
                tool._query({**item, "item": "thread:" + hidden}, context)
        store.threads.write(replace(store.threads.require("old-00198"), status="active"))
        with pytest.raises(maps.SelfMapCursorStale):
            tool._query(second, context)
        counts.append((calls, calls2, exact))
    print("self_map", counts)
    assert counts[0] == counts[1] and max(counts[1]) <= 7


# 函数用途: 旧版格式的用量事件，可同时表示未结调用、普通调用或没有用途分区的旧行。
def _usage(thread_id, at, calls, finished):
    return {"thread_id": thread_id, "event_id": f"ev-{at}", "request_id": f"req-{at}", "source": "test", "now": at,
            "model_calls": {"schema": "model_call_summary.v1", "physical_model_attempt_count": calls,
                            "purpose_breakdown": {"schema": "model_call_purpose_breakdown.v1",
                                                  "decision": {"physical_model_attempt_count": calls,
                                                              "status_counts": {"finished": finished}}}}}


# 函数用途: 在真实用量表按存储格式铺满窗口前的结束事件，热记录仍通过正式入口写入。
def _old_usage(agent, size):
    from agent_py_agent.agent.conversation.store_usage import _thread_model_usage_event
    from agent_py_agent.agent.conversation.usage_index import serialize_usage_event_line

    usage = agent.conversation_store.model_usage
    usage.append_once(_usage("here", 9000, 3, 1))
    usage.append_once(_usage("old-00005", 5000, 3, 3))
    owner, space = usage._resolved_space
    with kept_files.transaction(owner, scope="user") as conn:
        conn.executemany(
            "INSERT INTO model_usage_events(space,thread_id,byte_offset,event_id,scope_key,created_at,row_kind,raw_line) "
            "VALUES(?,?,0,?,'[]',?,0,?)",
            ((space, event.thread_id, event.event_id, event.created_at, serialize_usage_event_line(event))
             for i in range(size) if i != 5
             for event in [_thread_model_usage_event(_usage(f"old-{i:05d}", i + 1, 1, 1))]),
        )


# 函数用途: 两次归属判定重放同一页真实请求键，避免网关的前台时限让两次拿到不同长度的页。
def _replay_observation_page(index, query):
    from agent_py_agent.agent.gateway_parts.request_audit_records import (
        _audit_result,
        _filtered_entry,
    )

    with index.connection() as conn:
        keys = conn.execute("SELECT request_id FROM audit_keys WHERE recorded_at>=? "
                            "ORDER BY recorded_at DESC,request_id DESC LIMIT ?", (query.since, query.limit)).fetchall()
    entries = [entry for (key,) in keys if (entry := _filtered_entry(index.paths, key, query)) is not None]
    return _audit_result(entries, scanned=len(keys), complete=len(keys) < query.limit)


# 函数用途: 两户分别核验近期老会话、未结调用、坏会话和只有请求观察的会话，绝不从用途猜归属。
@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_lists")])
def test_decision_window(tmp_path, identity):
    from agent_py_agent.agent.gateway_parts.gateway_history_index import GatewayHistoryIndex
    from agent_py_agent.agent.tooling import audit_records_tool as audit
    from agent_py_agent.tests.test_decision_audit_controls import _in_gateway_turn, _request_record

    counts = []
    for size in (200, 2000):
        root = tmp_path / str(size)
        agent = _home(root, size, identity)
        store = agent.conversation_store
        _old_usage(agent, size)
        path = store.storage.thread_path("damaged")
        kept_files.write(path, b'{"bad":')
        publish_thread(store.threads, path)
        queue = root / "gateway"
        _request_record(queue, "only-observation", "also")
        _request_record(queue, "foreign", "not-my-thread")
        _in_gateway_turn(agent, queue, "here")
        query = audit.AuditQuery("decision", "owner", "", 5000.0, 20)
        with (kept_files.readonly_snapshot(agent.home_paths.owner_home_dir),
              patch.object(GatewayHistoryIndex, "audit_page", _replay_observation_page)):
            threads, errors = store.threads.list_report(limit=0)
            ids = [t.thread_id for t in threads]
            expected = audit._decision_owner_report(agent.home_paths.owner_id, agent, ids, query)
            observed = audit._observations(agent, dict.fromkeys(ids, agent.home_paths.owner_id), query)
            with patch.object(store.model_usage, "revision", wraps=store.model_usage.revision) as revisions:
                actual, calls = _measure(store.threads, lambda: audit._decision_topic(agent, query))
                counts.append((calls, revisions.call_count))
            assert actual["owners"] == [expected] and actual["unreadable_thread_records"] == len(errors) == 1
            assert actual["observations"] == observed
            assert {entry["thread_id"] for entry in observed["entries"]} == {"also"}
            assert expected["usage"]["in_flight"] == 2
            assert [t["thread_id"] for t in expected["usage"]["threads"]] == ["old-00005", "here"]
            current = audit._decision_topic(agent, replace(query, scope="current_thread", thread_id="here"))
            assert current["owners"][0]["usage"]["calls"] == 3 and not current["observations"]["entries"]
    print("audit_records", counts)
    assert counts[0] == counts[1] and max(counts[1]) <= 6


# 函数用途: 模拟同一日期已结束的运行，留一个主索引找不到的真实输出，其他运行没有大输出。
def _archive(root, size, identity):
    from datetime import datetime

    from agent_py_agent.agent.common.home_paths import owner_run_storage_key
    from agent_py_agent.agent.memory_archive.artifact import reader
    from agent_py_agent.tests.test_memory_artifact_read import _write_externalized_tool_output

    base = home_paths(root / "home")
    home = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    owner = home.owner_home_dir
    at = datetime.fromisoformat("2026-05-01T12:00:00").timestamp()
    day = owner / "runs" / "2026-05-01"
    task, run = "task-at-end", "run-at-end"
    with kept_files.transaction(owner, scope="user") as conn:
        for i in range(size + 1):
            tid, rid = (task, run) if i == size else (f"t-{i}", f"r-{i}")
            (day / owner_run_storage_key(tid)).mkdir(parents=True)
            conn.execute("INSERT INTO tasks(task_id,owner_id,created_at,updated_at) VALUES(?,?,?,?)",
                         (tid, home.owner_id, at, at))
            conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) "
                         "VALUES(?,?,'completed',?,?)", (tid, tid, at, at))
            conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,run_id,status,created_at,updated_at) "
                         "VALUES(?,?,?,'completed',?,?)", (rid, tid, rid, at, at))
    target = day / owner_run_storage_key(task) / "work"
    target.mkdir()
    state = {"owner_id": home.owner_id, "task_id": task, "run_id": run, "status": "DONE"}
    (target / "state.json").write_text(json.dumps(state))
    path = _write_externalized_tool_output(target, run_id=run, task_id=task, content="完整制品正文" * 50)
    request = reader.ReadToolOutputArtifactRequest(
        owner, f"{run}:call-artifact", run_id=run, task_id=task, scope_mode="current_run", index_lookup_timeout_ms=30000,
    )
    return owner, path, request


# 函数用途: 数实际探测的索引路径，校验旧选择器、物理引用、同名冲突、晚发布、跨户及读取权限。
@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_archive")])
def test_artifact_target(tmp_path, identity):
    from agent_py_agent.agent.memory_archive.artifact import reader
    from agent_py_agent.tests.test_memory_artifact_read import _write_externalized_tool_output

    counts, history = [], []
    for size in (200, 2000):
        owner, path, request = _archive(tmp_path / str(size), size, identity)
        index = path.with_name("index.jsonl")
        primary = owner / "blobs/tool_outputs/index.jsonl"
        old_paths = (primary, index)
        samples, decoded = [], []
        unscoped = replace(request, run_id="", task_id="", scope_mode="")
        for query in (request, replace(request, artifact_ref=str(path)), unscoped, replace(unscoped, artifact_ref=str(path))):
            with (patch.object(reader, "_index_path_generation", wraps=reader._index_path_generation) as probes,
                  patch.object(reader, "_index_records", wraps=reader._index_records) as reads):
                result = reader.read_tool_output_artifact(query)
            samples.append(probes.call_count)
            decoded.append(reads.call_count)
            expected = reader._find_index_record(owner, query.artifact_ref, query, index_paths=old_paths)
            plan = reader.PreparedToolOutputArtifactRead(query, owner, query.artifact_ref, old_paths, expected)
            assert result == reader.read_tool_output_artifact(query, prepared=plan)
            assert result["ok"] and result["content"] == "完整制品正文" * 50
        # 只有主索引精确命中和规范物理路径可直接作答。无覆盖证明的历史不能用日期跳过重名核验。
        history.append(samples[::2])
        direct = samples[1::2]
        _write_externalized_tool_output(owner, task_id=request.task_id, run_id=request.run_id,
                                        call_id="primary-hit", content="主索引精确正文" * 50)
        for query in (request, unscoped):
            with patch.object(reader, "_index_path_generation", wraps=reader._index_path_generation) as probes:
                exact = reader.read_tool_output_artifact(replace(query, artifact_ref=request.run_id + ":primary-hit"))
            assert exact["content"] == "主索引精确正文" * 50
            direct.append(probes.call_count)
        counts.append(direct + decoded[::2])
        denied = reader.read_tool_output_artifact(replace(request, run_id="other-run"))
        assert denied["error_code"] == "tool_permission_denied"
        # 同一引用在旧目录也有，任务登记有冲突时仍按旧顺序解析。
        legacy = owner / "tasks" / "2026-05-01" / "former" / "work"
        legacy_path = _write_externalized_tool_output(legacy, task_id=request.task_id, run_id=request.run_id,
                                                       content="旧版新发布" * 30)
        with index.open("ab") as output:
            output.write(index.read_bytes())
        assert reader.read_tool_output_artifact(request)["content"] == "旧版新发布" * 30
        remote = tmp_path / str(size) / "outsider"
        outside = _write_externalized_tool_output(remote, task_id=request.task_id, run_id=request.run_id,
                                                  content="不能读到其他人的制品" * 50)
        index.unlink()
        index.symlink_to(outside.with_name("index.jsonl"))
        assert legacy_path.exists() and reader.read_tool_output_artifact(request)["content"] == "旧版新发布" * 30
    print("artifact_direct", counts, "artifact_history", history)
    assert counts[0] == counts[1] and max(counts[1]) <= 30
    # 每个无索引旧目录最多一次发现、一次最终复核，不再重复打开空来源。
    for size, samples in zip((200, 2000), history, strict=True):
        assert max(samples) <= 2 * size + 30


# 函数用途: 在同一份真实库结构另铺冷分区，检查没有统计表时，跨分区及分区内都能定位到目标行。
def _sql_history(conn, size):
    from agent_py_agent.agent.conversation.store_usage import _thread_model_usage_event
    from agent_py_agent.agent.conversation.usage_index import serialize_usage_event_line

    conn.execute("WITH RECURSIVE cold(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM cold WHERE n<?) "
                 "INSERT INTO tasks(task_id,owner_id,created_at,updated_at) "
                 "SELECT 'cold-'||n,'local/main',n,n FROM cold", (size,))
    conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at) "
                 "SELECT task_id,task_id,'completed',created_at,updated_at FROM tasks WHERE task_id LIKE 'cold-%'")
    conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,run_id,status,created_at,updated_at) "
                 "SELECT task_id,task_id,task_id,'completed',created_at,updated_at FROM tasks WHERE task_id LIKE 'cold-%'")
    conn.execute("INSERT INTO threadlist_entries(conv_scope,path,sort_at,filter_key,stamp,generation) "
                 "SELECT 'cold',task_id||'.json',created_at,'','kept:1:60:1:1',1 FROM tasks WHERE task_id LIKE 'cold-%'")
    conn.execute("INSERT INTO conv_list_meta(index_kind,conv_scope,key,value) "
                 "SELECT 'threadlist','cold','work:'||task_id,'visible' FROM tasks WHERE task_id LIKE 'cold-%'")
    event = serialize_usage_event_line(_thread_model_usage_event(_usage("cold", 1, 1, 1)))
    conn.execute("INSERT INTO model_usage_events(space,thread_id,byte_offset,event_id,scope_key,created_at,row_kind,raw_line) "
                 "SELECT 'cold',task_id,0,task_id,'[]',created_at,0,"
                 "CAST(json_set(?,'$.thread_id',task_id,'$.event_id',task_id,'$.created_at',created_at) AS BLOB) "
                 "FROM tasks WHERE task_id LIKE 'cold-%'", (event.decode(),))
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone() is None


# 函数用途: 对真实工具发出的 SQL 计虚拟机指令，每百条记一次，并报告五万行库的实际查询计划。
def test_sql_pages(tmp_path):
    from agent_py_agent.agent.memory_archive.artifact import reader
    from agent_py_agent.agent.tooling import audit_records_tool as audit

    counts = []
    for size in (200, 2000):
        identity = OwnerIdentity.local_main()
        root = tmp_path / str(size)
        owner, _, request = _archive(root, size, identity)
        agent = _home(root, size, identity)
        _old_usage(agent, size)
        with kept_files.transaction(owner, scope="user") as conn:
            _sql_history(conn, size * 25)
        registry = maps.SelfMapRegistry()
        register_work_section(registry)
        snapshot = SimpleNamespace(available_tool_names=(), snapshot_hash="work", runtime=lambda name: None)
        context = maps.SelfMapReadContext(agent, SimpleNamespace(runtime_snapshot=snapshot), frozenset(), thread_id="here")
        tool = maps.SelfMapTool(agent, registry)
        steps, statements = [], []

        # 函数用途: 仅记录原生 SQLite 进度，不改变查询是否继续。
        def progress():
            steps.append(1)
            return 0

        with kept_files.readonly_snapshot(owner) as conn:
            conn.set_trace_callback(statements.append)
            conn.set_progress_handler(progress, 100)
            try:
                assert listing.ListOwnerSessionsTool(agent).execute({"limit": 5}).ok
                assert tool._query({"section": "work", "limit": 5}, context)["remaining"] == size - 2
                query = audit.AuditQuery("decision", "owner", "", 5000.0, 20)
                assert audit._decision_topic(agent, query)["owners"][0]["usage"]["calls"] == 6
                assert reader.read_tool_output_artifact(request)["ok"]
            finally:
                conn.set_progress_handler(None, 0)
                conn.set_trace_callback(None)
            counts.append(len(steps))
            if size == 2000:
                plans = {row[3] for sql in statements if sql.lstrip().startswith("SELECT") for row in
                         conn.execute("EXPLAIN QUERY PLAN " + sql.replace("<Inf", "<1e999"))}
                print("EXPLAIN", sorted(plan for plan in plans if any(table in plan for table in (
                    "threadlist_entries", "model_usage", "conv_list_meta", "agent_runs", "task_runs", "tasks", "kept_files"))))
    print("SQL / 100", counts)
    assert 0 < counts[1] <= counts[0] + 15


# 函数用途: 独立写者先提交一次真实修改，落盘旧格式的会话和用量，再在未提交事务中断进程。
def _interrupt_writer(owner):
    from pathlib import Path

    from agent_py_agent.agent.conversation.store_usage import _thread_model_usage_event
    from agent_py_agent.agent.conversation.usage_index import serialize_usage_event_line

    kept_files.declare_writable_process()
    store = ConversationStore(Path(owner) / "conversations", initialize=False)
    current = replace(store.threads.require("old-00001"), updated_at=13000.0, status="active")
    store.threads.write(current)
    restored = replace(current, thread_id="legacy", updated_at=15000.0)
    path = store.storage.thread_path(restored.thread_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(restored.to_dict()))
    ledger = store.model_usage._path("legacy")
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_bytes(serialize_usage_event_line(_thread_model_usage_event(_usage("legacy", 14000, 7, 4))))
    with kept_files.transaction(Path(owner), scope="user"):
        store.threads.write(replace(current, thread_id="uncommitted", updated_at=17000.0))
        os.kill(os.getpid(), signal.SIGKILL)
        signal.pause()  # 强杀生效前线程还能再跑一小会儿，不能让事务走到提交。


# 函数用途: 接管旧名单被打断后从已提交位置继续，目录发生变化仍收敛，下次启动不重扫。
@pytest.mark.skipif(os.name == "nt", reason="需要 POSIX 进程终止信号")
@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_resume")])
def test_resume_after_another_writer(tmp_path, identity):
    from agent_py_agent.agent.tooling import audit_records_tool as audit

    counts = []
    for size in (200, 2000):
        agent = _home(tmp_path / str(size), size, identity)
        store = agent.conversation_store
        owner = agent.home_paths.owner_home_dir
        _old_usage(agent, size)
        with kept_files.transaction(owner, scope="user") as conn:
            conn.execute("DELETE FROM conv_list_meta WHERE index_kind='threadlist' AND key LIKE 'work%'")
        index = store.threads._get_read_index()
        index.maintain()
        with kept_files.readonly_snapshot(owner) as conn:
            before = index._rt_meta(conn, "work_after")
            assert before
        kept_files.close_connections(owner)
        writer = subprocess.run([sys.executable, "-c", "import sys; from agent_py_agent.tests.test_hist_lists "
                                 "import _interrupt_writer; _interrupt_writer(sys.argv[1])", str(owner)])
        assert writer.returncode == -signal.SIGKILL
        store = agent.conversation_store = ConversationStore(store.storage.root, initialize=False)
        threads = store.threads
        assert threads.load("uncommitted") is None
        assert threads.require("old-00001").updated_at == 13000.0
        assert threads.require("legacy").updated_at == 15000.0
        index = threads._get_read_index()
        with kept_files.readonly_snapshot(owner) as conn:
            assert index._rt_meta(conn, "work_after") == before
        for _ in range(size // 32 + 10):
            if index.maintain()["coverage"] == "complete":
                break
        else:
            pytest.fail("名单维护没有结束")
        expected = _old_list(agent, 5)
        assert [row["thread_id"] for row in expected["sessions"][:2]] == ["legacy", "old-00001"]
        tool = listing.ListOwnerSessionsTool(agent)
        actual, visited = _measure(threads, lambda: tool.execute({"limit": 5}))
        assert json.loads(actual.output) == expected
        query = audit.AuditQuery("decision", "owner", "", 5000.0, 20)
        report = audit._decision_topic(agent, query)["owners"][0]["usage"]
        assert report["calls"] == 13 and report["in_flight"] == 5
        kept_files.close_connections(owner)
        store = agent.conversation_store = ConversationStore(store.storage.root, initialize=False)
        done, idle = _measure(store.threads, lambda: store.threads._get_read_index().maintain())
        assert done["coverage"] == "complete" and idle == 0
        assert audit._decision_topic(agent, query)["owners"][0]["usage"] == report
        with kept_files.readonly_snapshot(owner) as conn:
            assert index._rt_meta(conn, "work_visible") == str(size + 3)
        counts.append((visited, idle))
    print("restart", counts)
    assert counts[0] == counts[1] and counts[1][0] < 24


# 函数用途: 非管理员只可见当前会话，即使给出有效的其它编号也不能拿到详情。
@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_limited")])
def test_work_scoped(tmp_path, identity):
    counts = []
    for size in (200, 2000):
        agent = _home(tmp_path / str(size), size, identity)
        registry = maps.SelfMapRegistry()
        register_work_section(registry)
        tool = maps.SelfMapTool(agent, registry)
        snapshot = SimpleNamespace(available_tool_names=(), snapshot_hash="scope", runtime=lambda name: None)
        context = maps.SelfMapReadContext(agent, SimpleNamespace(runtime_snapshot=snapshot), frozenset(),
                                          thread_id="here", child=identity.provider == "local")
        assert not context.admin
        params = {"section": "work", "limit": 20}
        old = replace(work_projection(context), title=registry.get("work").title)
        page, calls = _measure(agent.conversation_store.threads, lambda: tool._query(params, context))
        assert page == maps._page(params, context, old)
        assert [row["id"] for row in page["items"] if row["id"].startswith("thread:")] == ["thread:here"]
        with pytest.raises(ValueError):
            tool._query({"section": "work", "item": "thread:also"}, context)
        counts.append(calls)
    print("limited", counts)
    assert counts == [1, 1]


# 函数用途: 回退写的账本尚未接完，同事件不重算；只有坏行的账本在全时段仍计一次错误。
def test_interrupted_usage_adoption(tmp_path):
    from agent_py_agent.agent.conversation.store_usage import _thread_model_usage_event
    from agent_py_agent.agent.conversation.usage_index import serialize_usage_event_line
    from agent_py_agent.agent.tooling import audit_records_tool as audit

    counts = []
    for size in (200, 2000):
        agent = _home(tmp_path / str(size), size, OwnerIdentity.provider_user("feishu", "ou_usage"))
        store = agent.conversation_store
        _old_usage(agent, size)
        owner, space = store.model_usage._resolved_space
        ledger = store.model_usage._path("here")
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_bytes(b"".join(serialize_usage_event_line(_thread_model_usage_event(_usage("here", at, 3, 1)))
                                    for at in (9000, 9001)))
        with kept_files.transaction(owner, scope="user") as conn:
            conn.execute("INSERT INTO model_usage_source_issues VALUES(?, 'here','pending_adoption',1)", (space,))
            conn.execute("INSERT INTO model_usage_events VALUES(?,'also',0,'__corrupt__:0','[]',0,1,?)", (space, b'{bad\n'))
        query = audit.AuditQuery("decision", "owner", "", 5000.0, 20)
        with kept_files.writable_process_scope(False), kept_files.readonly_snapshot(owner):
            current, calls = _measure(store.threads, lambda: audit._decision_topic(agent, query))
            totals = current["owners"][0]["usage"]
            assert totals["calls"] == 9 and totals["in_flight"] == 4 and totals["unreadable_threads"] == 1
            counts.append(calls)
            entire = audit._decision_topic(agent, replace(query, since=0))["owners"][0]["usage"]
            assert entire["unreadable_threads"] == 2 and entire["calls"] == size + 8
    print("pending", counts)
    assert counts == [2, 2]
