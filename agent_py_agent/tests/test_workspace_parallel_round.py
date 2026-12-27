"""真实工具批次开始的并发读取要把晋升交还给后续串行轮。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_loop import round_execution
from agent_py_agent.agent.conversation import task_promotion
from agent_py_agent.agent.gateway_parts import read_json_file, request_worker
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations
from agent_py_agent.agent.tooling._filesystem_read import ReadFileTool
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_ask_flush import _Model
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _owner_agent, _reply, http
from agent_py_agent.tests.test_gateway_restart_resume import _drive
from agent_py_agent.tests.test_tool_turn_workspace import _prepare
from agent_py_agent.tests.test_workspace_first_registration import _submit


@pytest.mark.parametrize("owner", ["tui", "feishu"])
@pytest.mark.parametrize("size", [1024, 10240])
def test_parallel_first_then_serial_reads(tmp_path, monkeypatch, owner, size):
    agent = _owner_agent(tmp_path, owner)
    paths = gateway_paths(agent)
    with kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        kept_files.enable_gateway_on_startup(paths.root)
        ensure_gateway_folders(paths)
        _, pending, _ = _submit(paths, owner, "开始会话")
        person = request_worker._resolve_request_agent(agent, read_json_file(pending))
        monkeypatch.setattr(http, "post_json", _Model(None))
        _drive(agent, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
        store = person.conversation_store
        thread, = store.threads.list(limit=2)
        _prepare(SimpleNamespace(home_paths=person.home_paths, conversation_store=store), thread.thread_id, size)
        files = [person.home_paths.owner_home_dir / "workspace" / f"read-{i}.txt" for i in range(5)]
        for path in files:
            path.write_text(path.stem)
        model = _Model(None)
        promote = task_promotion.promote_current_conversation_task
        parallel = round_execution._execute_parallel_segment_steps
        execute = ReadFileTool.execute
        full, batches, reads, handed = [], [], [], []

        def call(request, i):
            return _reply(request.payload, None, ("read_file", {"path": str(files[i])}), next(model.ids))

        def reply(request):
            answer = model(request)
            if model.main_calls == 1:
                a, b = call(request, 0), call(request, 1)
                a["choices"][0]["message"]["tool_calls"].extend(b["choices"][0]["message"]["tool_calls"])
                return a
            if 2 <= model.main_calls <= 4:
                return call(request, model.main_calls)
            return answer

        def counted(*args, **kwargs):
            full.append(model.main_calls)
            return promote(*args, **kwargs)

        def batch(request, calls, **kwargs):
            batches.append(len(calls))
            result = yield from parallel(request, calls, **kwargs)
            handed.append(request.agent._current_run_task_workspace)
            return result

        def observed(tool, params):
            result = execute(tool, params)
            reads.append(result.ok)
            return result

        monkeypatch.setattr(http, "post_json", reply)
        monkeypatch.setattr(task_promotion, "promote_current_conversation_task", counted)
        monkeypatch.setattr(round_execution, "_execute_parallel_segment_steps", batch)
        monkeypatch.setattr(ReadFileTool, "execute", observed)
        rid, pending, _ = _submit(paths, owner, "首轮并行读两个文件，再逐个读三个文件")
        _drive(agent, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
        answer = read_json_file(paths.terminal / pending.name)["terminal_response"]
        assert answer["ok"] and "RESUMED" in answer["response"], answer
        assert batches == [2] and reads == [True] * 5, (batches, reads, full)
        link = store.tasks.load(rid)
        assert link.thread_id == thread.thread_id
        counts = [full.count(i) for i in (2, 3, 4)]
        assert (counts, handed) == ([0, 0, 0], [link.task_path]), (counts, handed, full)
