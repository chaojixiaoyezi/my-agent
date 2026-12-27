"""进程工具已有实际输出、尚未交回结果时中断。下一条用户消息仍可经原网关接管。"""
from __future__ import annotations

import json
import os
import pickle
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, fields, replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.runtime_mixin import _foreground_recovery_params
from agent_py_agent.agent.common.fast_dataclass import fast_replace
from agent_py_agent.agent.gateway_parts import (
    queue_service,
    read_json_file,
    recovery,
    request_worker,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations
from agent_py_agent.agent.gateway_parts.request_execution import (
    _BotGatewayRunParams,
    _GatewayRunParams,
)
from agent_py_agent.agent.tooling._filesystem_list import ListFilesTool
from agent_py_agent.agent.tooling.shell import ShellTool
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import task_workspace_path
from agent_py_agent.tests.test_ask_flush import _Model
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _owner_agent, http
from agent_py_agent.tests.test_gateway_restart_resume import _drive
from agent_py_agent.tests.test_process_delivery import _Shell
from agent_py_agent.tests.test_workspace_first_registration import _submit


@pytest.mark.parametrize("params_type", [RunParams, _GatewayRunParams, _BotGatewayRunParams])
def test_receipt_stays_out_of_recovery_and_copies(params_type):
    params = params_type(run_id="turn", request_id="request", inject=["原提示"])
    params.work_tool_binding = object()
    recovery_params = _foreground_recovery_params(params, [])
    assert recovery_params.inject[0] == "原提示" and "系统恢复提示" in recovery_params.inject[-1]
    assert "work_tool_binding" not in asdict(params)
    for clone in (params_type(**{f.name: getattr(params, f.name) for f in fields(params)}),
                  params_type(**asdict(params)), fast_replace(params), replace(params), recovery_params,
                  pickle.loads(pickle.dumps(params))):
        assert clone.work_tool_binding is None
        assert clone.run_id == "turn" and clone.request_id == "request"


def _die_in_handler(root, owner):
    agent = _owner_agent(root, owner)
    paths = gateway_paths(agent)
    with kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        kept_files.enable_gateway_on_startup(paths.root)
        ensure_gateway_folders(paths)
        rid, pending, _ = _submit(paths, owner, "把结果写到交付文件")
        person = request_worker._resolve_request_agent(agent, read_json_file(pending))
        day = datetime.now(timezone.utc).date().isoformat()
        dest = task_workspace_path(person.home_paths.owner_home_dir, person.config.workspace_task_path_template,
                                   date=day, task_name=rid) / "output" / "first.csv"
        (root / "receipt").write_text(json.dumps([rid, str(dest)]))
        execute = ShellTool.execute

        def lost(tool, params, *, context=None):
            result = execute(tool, params, context=context)
            assert result.ok and dest.read_text() == "delivered"
            os.kill(os.getpid(), signal.SIGKILL)
            signal.pause()  # 强杀生效前线程还能再跑一小会儿，不能让结果被记下来。

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(http, "post_json", _Shell(dest))
            patch.setattr(ShellTool, "execute", lost)
            _drive(agent, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
        raise AssertionError(read_json_file(paths.terminal / pending.name)["terminal_response"])


def _restart(agent, paths, pool, rid, patch):
    report = recovery.recover_gateway_processing_requests(paths, startup=True, agent=agent)
    if report["requeued"]:
        pending = paths.inbox / f"{rid}.json"
        eligible = read_json_file(pending)["not_before_at"]
        with patch.context() as step:
            step.setattr(http, "post_json", _Model(None))
            step.setattr(queue_service, "_claim_wall_now", lambda now=None: eligible if now is None else now)
            _drive(agent, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
    assert read_json_file(paths.terminal / f"{rid}.json")["terminal_response"]


@pytest.mark.parametrize("owner", ["tui", "feishu"])
def test_user_after_lost_tool_result(tmp_path, monkeypatch, owner):
    cmd = ("from pathlib import Path; import sys; "
           "from agent_py_agent.tests.test_workspace_tool_recovery import _die_in_handler; "
           "_die_in_handler(Path(sys.argv[1]), sys.argv[2])")
    child = subprocess.run([sys.executable, "-c", cmd, str(tmp_path), owner], timeout=70)
    assert child.returncode == -signal.SIGKILL
    rid, dest = json.loads((tmp_path / "receipt").read_text())
    original = Path(dest).stat()
    agent = _owner_agent(tmp_path, owner)
    paths = gateway_paths(agent)
    with kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        kept_files.enable_gateway_on_startup(paths.root)
        ensure_gateway_folders(paths)
        calls = []
        execute = ListFilesTool.execute
        model = _Model("tool")

        def observed(tool, params):
            result = execute(tool, params)
            calls.append(result.ok)
            return result

        monkeypatch.setattr(ListFilesTool, "execute", observed)
        _restart(agent, paths, pool, rid, monkeypatch)
        monkeypatch.setattr(http, "post_json", model)
        _, pending, _ = _submit(paths, owner, "请只读核实，列出文件")
        _drive(agent, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
        answer = read_json_file(paths.terminal / pending.name)["terminal_response"]
        assert answer["ok"] and "RESUMED" in answer["response"], answer
        assert calls == [True]
        assert Path(dest).stat().st_mtime_ns == original.st_mtime_ns and Path(dest).read_text() == "delivered"
        assert model.main_calls == 2


@pytest.mark.parametrize("group", [False, True])
def test_pending_attempt_and_fresh_foreground_parameters(tmp_path, group):
    from agent_py_agent.agent.agent_core.runtime_mixin import _bind_main_agent_authority
    from agent_py_agent.tests.test_q4_foreground_recovery_regressions import _q4_case

    agent, repo, rec, operation, params = _q4_case(tmp_path, group=group)
    params.work_tool_binding = object()
    resumed = _bind_main_agent_authority(agent, params)
    assert resumed.foreground_recovery_attempt_ids == (rec["attempt_id"],)
    assert repo.get_attempt(rec["attempt_id"])["status"] == "recovered"
    assert resumed.work_tool_binding is None
    assert any("系统恢复提示" in notice and operation in notice for notice in resumed.inject)
