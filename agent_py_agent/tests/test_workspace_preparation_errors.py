"""绑定和状态写入失败时，真实工作工具不启动，同一会话解除故障后继续。"""
from __future__ import annotations

import errno
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_py_agent.agent import runtime_errors
from agent_py_agent.agent.agent_core import tool_call_runtime
from agent_py_agent.agent.conversation.store_tasks import TaskStore
from agent_py_agent.agent.gateway_parts import read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.tooling._filesystem_list import ListFilesTool
from agent_py_agent.agent.user_space import kept_files, run_workspace
from agent_py_agent.tests.test_ask_flush import _Model, _question
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _owner_agent, _reply, http


class _ShowReceipt(_Model):
    def __call__(self, request):
        response = super().__call__(request)
        if self.main_calls == 2:
            messages = json.loads(json.dumps(request.payload))["messages"]
            receipt = next(row["content"] for row in reversed(messages) if row["role"] == "tool")
            # 模型只转述实际回执的正文，系统的工具记录头和恢复指令不作用户回复。
            body = receipt.splitlines()[1]
            return _reply(request.payload, body, None, next(self.ids))
        return response


@pytest.mark.parametrize("owner", ["tui", "feishu"])
@pytest.mark.parametrize("fault", ["locked", "corrupt", "ENOSPC", "EMFILE"])
def test_preparation_failures(tmp_path, monkeypatch, owner, fault):
    agent = _owner_agent(tmp_path, owner)
    paths = gateway_paths(agent)
    bind = TaskStore.bind
    write = run_workspace.write_private_json_file_atomic_unlocked
    execute = ListFilesTool.execute
    finish = tool_call_runtime._finish_traced_tool_call
    calls, attempts, results = [], [], []

    def binding(store, request, **options):
        if fault in ("locked", "corrupt"):
            attempts.append(request["task_id"])
            if fault == "locked":
                raise sqlite3.OperationalError("database is locked")
            raise runtime_errors.DataCorruptionError("任务记录损坏")
        return bind(store, request, **options)

    def writing(path, value, **options):
        if path.name == "state.json" and fault in ("ENOSPC", "EMFILE"):
            attempts.append(path)
            raise OSError(getattr(errno, fault), "状态写入中断", str(path))
        return write(path, value, **options)

    def observed(tool, params):
        result = execute(tool, params)
        calls.append(result.ok)
        return result

    def captured(runtime_request, execution, *args, **options):
        results.append(execution.result)
        return finish(runtime_request, execution, *args, **options)

    with kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        kept_files.enable_gateway_on_startup(paths.root)
        ensure_gateway_folders(paths)
        monkeypatch.setattr(ListFilesTool, "execute", observed)
        monkeypatch.setattr(tool_call_runtime, "_finish_traced_tool_call", captured)
        with monkeypatch.context() as patch:
            patch.setattr(http, "post_json", _ShowReceipt("tool"))
            patch.setattr(TaskStore, "bind", binding)
            patch.setattr(run_workspace, "write_private_json_file_atomic_unlocked", writing)
            first = _question(agent, paths, owner, pool, "查看当前目录")
        response = read_json_file(paths.terminal / f"{first}.json")["terminal_response"]["response"]
        assert len(attempts) == 1 and not calls
        result, = results
        assert not result.ok and not result.handler_executed and result.effect_outcome == "not_started"
        if fault in ("locked", "corrupt"):
            assert result.error_code == "CONVERSATION_TASK_BINDING_FAILED"
            assert "当前执行请求无法可靠绑定到持久任务，已阻止本次工作步骤。" in response
            assert not list(tmp_path.glob(f"**/tasks/{first}.json"))
            assert not list(tmp_path.glob("**/runs/*/*/work/run_workspace.json"))
        else:
            assert result.error_code == "WORKSPACE_PREPARATION_FAILED"
            assert fault in response
            assert ("空间不足" if fault == "ENOSPC" else "文件句柄") in response
            assert not Path(attempts[0]).exists()
        monkeypatch.setattr(http, "post_json", _Model("tool"))
        _question(agent, paths, owner, pool, "现在再查看一次")
        assert calls == [True]
