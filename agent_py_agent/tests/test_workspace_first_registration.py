"""首次登记的每次提交都通过同一会话的真实网关请求检查恢复。"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.common.home_paths import owner_run_storage_key
from agent_py_agent.agent.conversation.store_tasks import TaskStore
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts import (
    queue_service,
    read_json_file,
    recovery,
    request_worker,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations
from agent_py_agent.agent.tooling._filesystem_list import ListFilesTool
from agent_py_agent.agent.user_space import home_indexes, kept_files
from agent_py_agent.tests.test_ask_flush import _Model
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _FEISHU_USER, _owner_agent, http
from agent_py_agent.tests.test_gateway_restart_resume import _drive


def _submit(paths, owner, prompt):
    # TUI 消息使用客户端的 local-agent，宿主目录身份 local/main 不作消息发送者。
    params = GatewayAskParams(prompt=prompt, chat_session_id="restart-session", tui_streaming=owner == "tui")
    if owner == "feishu":
        params.channel = "feishu"
        params.canonical_user_id = params.channel_user_id = _FEISHU_USER
    return submit_gateway_ask(paths, params=params)


def _interrupt(root, owner, cut):
    agent = _owner_agent(root, owner)
    paths = gateway_paths(agent)
    with (kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool,
          pytest.MonkeyPatch.context() as patch):
        kept_files.enable_gateway_on_startup(paths.root)
        ensure_gateway_folders(paths)
        rid, pending, _ = _submit(paths, owner, "列出文件")
        person = request_worker._resolve_request_agent(agent, read_json_file(pending))
        task = person.conversation_store.storage.task_path(rid)
        runs = person.home_paths.owner_runs_dir
        (root / "first").write_text(json.dumps([rid, str(runs), str(task)]))
        patch.setattr(http, "post_json", _Model("tool"))
        publish = json_io._replace_with_retry
        bind = GatewayTaskBindingWriter.__call__
        index = TaskStore.update_thread_index
        open_task_lock = gateway_io._open_lock_handle
        open_lock = json_io._open_private_lock_descriptor
        mkdir = os.mkdir
        append = home_indexes.append_private_jsonl_records_unlocked
        marks = []
        day = None

        def after(label):
            marks.append(label)
            if label == cut:
                os.kill(os.getpid(), signal.SIGKILL)
                signal.pause()  # 强杀生效前线程还能再跑一小会儿，停在这里才是断在这一步。

        def task_locked(path):
            handle = open_task_lock(path)
            if path == task:
                after("task-lock")
            return handle

        def locked(path):
            fd = open_lock(path)
            if path.is_relative_to(runs) and path.name in ("run_workspace.json.lock", "state.json.lock"):
                after(path.name)
            return fd

        def replace(tmp, path, **options):
            nonlocal day
            publish(tmp, path, **options)
            if path == task:
                record = json.loads(path.read_text())
                day = datetime.fromtimestamp(record["created_at"]).date().isoformat()
                after("link" if record["task_path"] else "reservation")
            elif path.name == "retention_workspace_pin_revision" and "run_workspace.json" in marks:
                after("pin")
            elif path.name in ("run_workspace.json", "state.json") and path.is_relative_to(runs):
                after(path.name)

        def made(path, *args, **options):
            mkdir(path, *args, **options)
            path = Path(path)
            if path.name == day and "reservation" in marks and "mkdir" not in marks:
                after("day")
            elif path.name == owner_run_storage_key(rid) and "reservation" in marks:
                after("mkdir")
            elif "mkdir" in marks and path.name == "work":
                after("work")

        def appended(path, records, **options):
            result = append(path, records, **options)
            if "state.json" in marks:
                after(path.name)
            return result

        def indexed(store, thread_id, task_id, status, current, **options):
            thread = index(store, thread_id, task_id, status, current, **options)
            if task_id == rid:
                after("thread")
            return thread

        def bound(writer, link):
            assert bind(writer, link)
            after("gateway")
            return True

        patch.setattr(gateway_io, "_open_lock_handle", task_locked)
        patch.setattr(json_io, "_open_private_lock_descriptor", locked)
        patch.setattr(os, "mkdir", made)
        patch.setattr(home_indexes, "append_private_jsonl_records_unlocked", appended)
        patch.setattr(TaskStore, "update_thread_index", indexed)
        patch.setattr(json_io, "_replace_with_retry", replace)
        patch.setattr(GatewayTaskBindingWriter, "__call__", bound)
        _drive(agent, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
        raise AssertionError((task, marks))


@pytest.mark.parametrize("owner", ["tui", "feishu"])
@pytest.mark.parametrize("cut", [
    "task-lock", "reservation", "day", "mkdir", "work", "link", "thread", "run_workspace.json.lock",
    "run_workspace.json", "state.json.lock", "pin", "state.json",
    "active_tasks.jsonl", "active_runs.jsonl", "gateway",
])
def test_restart_registration(tmp_path, monkeypatch, owner, cut):
    cmd = ("from pathlib import Path; from agent_py_agent.tests.test_workspace_first_registration import _interrupt; "
           "import sys; _interrupt(Path(sys.argv[1]), sys.argv[2], sys.argv[3])")
    child = subprocess.run([sys.executable, "-c", cmd, str(tmp_path), owner, cut], timeout=50)
    assert child.returncode == -signal.SIGKILL
    rid, runs, task = json.loads((tmp_path / "first").read_text())
    agent = _owner_agent(tmp_path, owner)
    paths = gateway_paths(agent)
    with kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        kept_files.enable_gateway_on_startup(paths.root)
        ensure_gateway_folders(paths)
        monkeypatch.setattr(http, "post_json", _Model(None))
        report = recovery.recover_gateway_processing_requests(paths, startup=True, agent=agent)
        pending = paths.inbox / f"{rid}.json"
        calls = []
        execute = ListFilesTool.execute

        def observed(tool, params):
            result = execute(tool, params)
            calls.append(result.ok)
            return result

        monkeypatch.setattr(ListFilesTool, "execute", observed)
        if report["requeued"]:
            eligible = read_json_file(pending)["not_before_at"]
            with monkeypatch.context() as patch:
                patch.setattr(queue_service, "_claim_wall_now", lambda now=None: eligible if now is None else now)
                _drive(agent, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
        terminal = read_json_file(paths.terminal / pending.name)
        assert terminal["terminal_response"]["ok"], terminal["terminal_response"]
        monkeypatch.setattr(http, "post_json", _Model("tool"))
        registered = int(cut != "task-lock")
        assert len(list(Path(runs).glob("*/*"))) == len(list(Path(task).parent.glob("*.json"))) == registered
        if registered:
            first = json.loads(Path(task).read_bytes())
            # 网关最后一次提交完成后，原消息已持有任务，正常终答会把它结清。新消息不得复活终态。
            assert first["status"] == ("completed" if cut == "gateway" else "active")
        second, next_pending, _ = _submit(paths, owner, "再列一次文件")
        _drive(agent, paths, claim_request(paths, next_pending), GatewayRequestContinuations(pool))
        answer = read_json_file(paths.terminal / f"{second}.json")["terminal_response"]
        assert "RESUMED" in answer["response"] and calls == [True]
        folders = list(Path(runs).glob("*/*"))
        links = list(Path(task).parent.glob("*.json"))
        assert len(folders) == len(links) == (2 if cut == "gateway" else 1)
        assert {json.loads(link.read_bytes())["task_path"] for link in links} == set(map(str, folders))
        assert all((folder / "work/state.json").is_file() for folder in folders)
