"""第二段复核，按两档历史实测只读、代次、单步配额和制品选择。"""
from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.agent_core.orchestration.tools import list_owner_sessions as listing
from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.self_map_work import register_work_section, work_projection
from agent_py_agent.agent.conversation.session_list_index import SessionListIndex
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
from agent_py_agent.tests.test_hist_lists import _archive, _home, _measure, _old_list, _public_page


# 函数用途: 两种户根各跑一遍相同的存储合同。
@pytest.fixture(params=(OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_review")))
def identity(request):
    return request.param


# 函数用途: 用未切换的规范文件和旧版独立列表库重现升级首查。
def _legacy_home(root, size, identity):
    base = home_paths(root / "home")
    home = home_paths_with_owner(base, ensure_owner_home(base.root, identity))
    owner = home.owner_home_dir
    with kept_files.writable_process_scope(False):
        store = ConversationStore(owner / "conversations")
        template = ConversationThread("recent", "u", owner_id=home.owner_id, owner_home=str(owner), status="archived")
        store.storage.threads_dir.mkdir(exist_ok=True, parents=True)
        for i in range(size):
            row = replace(template, thread_id=f"thread-{i:05d}", updated_at=float(i + 1))
            store.storage.thread_path(row.thread_id).write_text(json.dumps(row.to_dict()))
        index = store.threads._get_read_index()
        for _ in range(size // 32 + 10):
            if index.maintain()["coverage"] == "complete":
                break
        else:
            pytest.fail("旧名单未完成")
        assert index.path.is_file()
    return SimpleNamespace(home_paths=home, conversation_store=store,
                           _capability_config_runtime_snapshot=SimpleNamespace(config=CapabilityConfig()),
                           _current_run_params=SimpleNamespace(task_attributes={}))


# 函数用途: 在可写进程直接调工具，保留旧名单原件并确认后台仍能接管。
def test_listing_does_not_adopt(tmp_path, identity):
    counts = []
    for size in (200, 2000):
        agent = _legacy_home(tmp_path / str(size), size, identity)
        store = agent.conversation_store
        index = store.threads._get_read_index()
        before = index.path.stat()
        tool = listing.ListOwnerSessionsTool(agent)
        with (kept_files.writable_process_scope(True),
              patch.object(kept_files, "transaction", wraps=kept_files.transaction) as writes,
              patch.object(index, "_adopt_older_list", wraps=index._adopt_older_list) as adoption):
            out, reads = _measure(store.threads, lambda: tool.execute({"limit": 5}))
        assert out.ok and json.loads(out.output)["sessions"][0]["thread_id"] == f"thread-{size - 1:05d}"
        counts.append((writes.call_count, adoption.call_count, reads))
        if index.path.exists():
            current = index.path.stat()
            assert (current.st_ino, current.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
        with kept_files.writable_process_scope(True):
            assert index.maintain()["coverage"] == "complete"
        assert not index.path.exists()
    print("list_write_takeover_read", counts)
    assert counts[0] == counts[1] == (0, 0, 6)


# 函数用途: 直接调用旧名单发布者，它不认识工作目录中的成员和计数。
def _publish_old(root, name, remove):
    store = ConversationStore(Path(root) / "conversations", initialize=False)
    index = store.threads._get_read_index()
    old = SessionListIndex(store.storage.threads_dir, kind="thread", reader=index._read)
    path = store.storage.thread_path(name)
    with kept_files.transaction(Path(root), scope="user"):
        if remove:
            kept_files.remove(path)
        else:
            thread = replace(store.threads.require("here"), thread_id=name, updated_at=20000.0)
            kept_files.write(path, json.dumps(thread.to_dict()).encode())
        old.publish(path)


# 函数用途: 两种身份都直接检验底层公开名单，实际工具还按原权限比较结果。
def _work_rows(agent):
    home = listing._owner_home(agent)
    return agent.conversation_store.threads.work_page(
        owner_home=home, after=0, limit=5, item="", include=lambda row: listing._listable(row, home))


# 函数用途: 对照旧工具的真实整页结果，普通飞书身份只能检查当前线程。
def _check_projection(agent):
    snapshot = SimpleNamespace(available_tool_names=(), snapshot_hash="work", runtime=lambda name: None)
    context = maps.SelfMapReadContext(agent, SimpleNamespace(runtime_snapshot=snapshot), frozenset(), thread_id="here")
    sections = maps.SelfMapRegistry()
    register_work_section(sections)
    tool = maps.SelfMapTool(agent, sections)
    params = {"section": "work", "limit": 5}
    old = replace(work_projection(context), title=sections.get("work").title)
    assert _public_page(tool._query(params, context)) == _public_page(maps._page(params, context, old))


# 函数用途: 有限页内结束，原对象退出后不依赖进程内的完成状态。
def _settle(agent, size):
    store = agent.conversation_store
    store = agent.conversation_store = ConversationStore(store.storage.root, initialize=False)
    index = store.threads._get_read_index()
    for _ in range(size // 32 + 10):
        if index.maintain()["coverage"] == "complete":
            break
    else:
        pytest.fail("工作目录维护未结束")
    done, idle = _measure(store.threads, index.maintain)
    assert done["coverage"] == "complete" and idle == 0
    return _measure(store.threads, lambda: _work_rows(agent))


# 函数用途: 旧进程新增后紧接新版发布，补页期间再由旧版删除和插入已走过的前缀。
def test_work_generation(tmp_path, identity):
    counts = []
    stale = []
    for size in (200, 2000):
        agent = _home(tmp_path / str(size), size, identity)
        owner = agent.home_paths.owner_home_dir
        store = agent.conversation_store
        assert _work_rows(agent)[1] == size + 2
        kept_files.close_connections(owner)
        subprocess.run([sys.executable, "-c", "import sys; from agent_py_agent.tests.test_hist_lists_review "
                        "import kept_files, _publish_old; kept_files.declare_writable_process(); "
                        "_publish_old(sys.argv[1], 'aaa-added', False)", str(owner)], check=True)
        store = agent.conversation_store = ConversationStore(store.storage.root, initialize=False)
        store.threads.write(replace(store.threads.require("here"), updated_at=21000.0))
        page = _work_rows(agent)
        if page is not None:
            stale.append((size, page[1], size + 3))
            continue
        _check_projection(agent)
        index = store.threads._get_read_index()
        assert index.maintain()["coverage"] == "partial"
        _publish_old(owner, "also", True)
        _publish_old(owner, "aaa-again", False)
        assert _work_rows(agent) is None
        page, calls = _settle(agent, size)
        assert page[1:3] == (size + 3, 0)
        assert [row.thread_id for row in page[0]][:3] == ["aaa-added", "aaa-again", "here"]
        _check_projection(agent)
        counts.append(calls)
    print("stale_actual_expected", stale, "work_page", counts)
    assert not stale and counts == [5, 5]


# 函数用途: 正常大会话和同样超额的坏记录同时存在，完整读口和工具需返回同一排序和坏件数。
def test_large_thread_is_not_unreadable(tmp_path, identity):
    counts = []
    wrong = []
    for size in (200, 2000):
        agent = _home(tmp_path / str(size), size, identity)
        store = agent.conversation_store
        large = replace(store.threads.require("here"), thread_id="aaa-large", updated_at=25000.0,
                        metadata={"text": "x" * 1_048_576})
        store.threads.write(large)
        assert store.threads.require(large.thread_id).updated_at == large.updated_at
        broken = store.storage.thread_path("bad-large")
        kept_files.write(broken, b'{"bad":' + b" " * 1_048_576)
        publish_thread(store.threads, broken)
        tool = listing.ListOwnerSessionsTool(agent)
        expected = _old_list(agent, 5)
        assert expected["sessions"][0]["thread_id"] == large.thread_id and expected["unreadable_records"] == 1
        before = json.loads(tool.execute({"limit": 5}).output)
        if before != expected:
            page = _work_rows(agent)
            wrong.append((size, before["sessions"][0]["thread_id"], before["unreadable_records"],
                          page[1:3] if page else None))
            continue
        _check_projection(agent)
        done, repaired = _measure(store.threads, store.threads._get_read_index().maintain)
        assert done["coverage"] == "complete" and repaired == 2
        page, work = _settle(agent, size)
        assert page[1:3] == (size + 3, 1) and page[0][0].thread_id == large.thread_id
        threads = agent.conversation_store.threads
        outcome, listed = _measure(threads, lambda: tool.execute({"limit": 5}))
        assert outcome.ok and json.loads(outcome.output) == expected
        assert threads.audit_candidates([large.thread_id]) == ([large.thread_id], 1, True)
        _check_projection(agent)
        # 旧版只能发布零时间占位，没有待核标记，同样要能补准。
        owner = agent.home_paths.owner_home_dir
        store = agent.conversation_store
        path = store.storage.thread_path(large.thread_id)
        old = SessionListIndex(store.storage.threads_dir, kind="thread", reader=threads._get_read_index()._read)
        with kept_files.transaction(owner, scope="user"):
            kept_files.write(path, json.dumps(replace(large, updated_at=26000.0).to_dict()).encode())
            old.publish(path)
        expected = _old_list(agent, 5)
        assert json.loads(tool.execute({"limit": 5}).output) == expected
        assert _settle(agent, size)[0][1:3] == (size + 3, 1)
        assert json.loads(tool.execute({"limit": 5}).output) == expected
        counts.append((work, listed, repaired))
    print("large_wrong", wrong, "work_list_repair", counts)
    assert not wrong and counts[0] == counts[1] and counts[0][0] == 5 and counts[0][1] <= 24


# 函数用途: 相隔数月的同户制品由原选择器裁决，查到日期提示后中断也不得先交付。
def test_date_hint_is_not_winner(tmp_path, identity):
    from agent_py_agent.agent.memory_archive.artifact import reader
    from agent_py_agent.tests.test_memory_artifact_read import _write_externalized_tool_output

    counts = []
    mismatches = []
    for size in (200, 2000):
        owner, wrapper, request = _archive(tmp_path / str(size), size, identity)
        hinted = wrapper.with_name("index.jsonl")
        primary = owner / "blobs/tool_outputs/index.jsonl"
        copies = []
        for day in ("2026-01-01", "2026-12-01"):
            work = owner / "runs" / day / hinted.parents[3].name / "work"
            work.mkdir(parents=True)
            (work / "state.json").write_bytes((hinted.parents[2] / "state.json").read_bytes())
            copies.append(_write_externalized_tool_output(
                work, run_id=request.run_id, task_id=request.task_id, content=day * 30))
        first, last = copies
        paths = primary, first.with_name("index.jsonl"), hinted, last.with_name("index.jsonl")
        expected = reader._find_index_record(owner, request.artifact_ref, request, index_paths=paths)
        assert Path(expected["path"]) == last
        with (patch.object(reader, "_index_path_generation", wraps=reader._index_path_generation) as probes,
              patch.object(reader, "_index_records", wraps=reader._index_records) as reads,
              patch.object(reader, "historical_tool_output_index_paths", side_effect=reader.ToolOutputIndexLookupTimeout)):
            interrupted = reader.prepare_tool_output_artifact_read(request)
        assert [call.args[0] for call in reads.call_args_list if call.args[0] != primary] == [hinted]
        with patch.object(reader, "_index_path_generation", wraps=reader._index_path_generation) as full:
            plan = reader.prepare_tool_output_artifact_read(request)
        if plan.record != expected or interrupted.record is not None:
            mismatches.append((size, Path(plan.record["path"]).parents[4].name, last.parents[4].name))
            continue
        assert interrupted.index_state == "lookup_incomplete"
        assert reader.read_tool_output_artifact(request, prepared=plan)["content"] == "2026-12-01" * 30
        unscoped = replace(request, task_id="", run_id="", scope_mode="")
        assert reader.prepare_tool_output_artifact_read(unscoped).record == expected
        with patch.object(reader, "_index_path_generation", wraps=reader._index_path_generation) as exact:
            physical = reader.read_tool_output_artifact(replace(request, artifact_ref=str(wrapper)))
        assert physical["content"] == "完整制品正文" * 50
        counts.append((probes.call_count, exact.call_count, full.call_count))
    print("wrong_date", mismatches, "hint_physical_resumed", counts)
    assert not mismatches and counts[0][:2] == counts[1][:2] and max(counts[0][:2]) <= 30


# 函数用途: 真正打包日期靠后的副本，随后在更早的日期还原同一引用，月包仍参加原顺序选择。
@pytest.mark.parametrize("channel", ("local", "feishu"))
def test_packed_duplicate(tmp_path, monkeypatch, channel):
    from datetime import datetime, timedelta

    from agent_py_agent.agent.memory_archive.artifact import reader
    from agent_py_agent.tests.test_fr_export_resumed_run import _write_output
    from agent_py_agent.tests.test_fr_monitor_run_pack import _maintain, _run, _toy_env
    from agent_py_agent.tests.test_hist_lists import _sql_history

    counts = []
    for size in (200, 2000):
        with monkeypatch.context() as scope:
            ctx, env, wiring = _toy_env(tmp_path / str(size), scope, channel)
            wiring.finish(ctx)
            task, folder = _run(env, 901)
            record = _write_output(folder, task, task, "saved", "月包中的副本")
            state = (folder / "work/state.json").read_bytes()
            assert _maintain(env)["packed_runs"] == 1 and not folder.exists()
            earlier = datetime.fromisoformat(folder.parent.name) - timedelta(days=7)
            recovered = env.root / "runs" / earlier.date().isoformat() / folder.name
            (recovered / "work").mkdir(parents=True)
            (recovered / "work/state.json").write_bytes(state)
            _write_output(recovered, task, task, "saved", "还原的散件")
            with kept_files.transaction(env.root, scope="user") as conn:
                _sql_history(conn, size)
                conn.execute("INSERT INTO tasks(task_id,owner_id,created_at,updated_at) VALUES(?,?,?,?)",
                             (task, env.home.owner_id, earlier.timestamp(), earlier.timestamp()))
            request = reader.ReadToolOutputArtifactRequest(
                env.root, record["scoped_call_id"], run_id=task, task_id=task, scope_mode="current_run")
            with patch.object(reader, "_index_path_generation", wraps=reader._index_path_generation) as probes:
                outcome = reader.read_tool_output_artifact(request)
            assert outcome["ok"] and outcome["content"] == "月包中的副本", outcome
            counts.append(probes.call_count)
    print("packed_duplicate", counts)
    assert counts[0] == counts[1] and max(counts) <= 32
