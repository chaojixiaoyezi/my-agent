"""rel/20261208 S4 F6：--update 停止失败摘要点名阻塞后台会话（session_id、状态、记录路径）。

背景（OPUS_FORENSIC_REPORT Q1 残余缺口 1）：--update 停止失败时摘要只说"原实例服务控制未完成"，
现场找不到卡住的后台会话与记录文件。TUI（local/main）与飞书 owner 的登记表同口径列出。

复现方法:
    cd <worktree> && python -m pytest agent_py_agent/tests/test_rel20261208_update_stop_summary.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_py_agent.agent.tooling import background_process_launch as launch
from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope, ProcessExecutionScope
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    process_session_store_root,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests._managed_process_harness import managed_request
from agent_py_agent.tests.test_private_release import update_installation  # noqa: F401 - 复用原更新安装夹具
from scripts.private_release import installer

# ---------------------------------------------------------------------------------------------
# F6：--update 停止失败摘要点名阻塞后台会话（session_id、状态、记录路径），TUI 与飞书 owner 同口径
# ---------------------------------------------------------------------------------------------

# LLM: 走生产预留路径造记录，只给出生身份打桩；登记表地址按 process_session_store_root 同一口径。
# 函数用途: 在指定 owner home 的规范登记表里写一条给定状态的托管后台会话，返回记录路径。
def _session(home: Path, session_id: str, status: str) -> Path:
    root = process_session_store_root(home, home)
    request = managed_request(
        home, store_root=root, log_path=home / f"{session_id}.log",
        access_scope=ProcessAccessScope("owner-s4", "thread-s4", str(home)),
        execution_scope=ProcessExecutionScope(str(home), "thread-s4", "task-s4", "run-s4", "attempt-s4"),
    )
    with patch.object(launch, "capture_process_birth_token", lambda _pid: "launcher-birth"):
        record = launch._reservation(request, session_id)
    record.update(pid=os.getpid(), pid_birth_token="host-birth", child_pid=8124, child_pid_birth_token="child-birth",
                  child_launch_started=True, started_at=time.time(), status=status)
    if status == "killed":
        record.update(finished_at=time.time(), exit_code=0)
    ProcessSessionStore(root).write(record)
    return root / f"{session_id}.json"


# LLM: 真实子进程充当原 Gateway；停止命令返回 2、遗留清理被替身接管，只决定 Gateway 是否退出；不发真实信号给他人。
# 函数用途: 证明停止失败摘要列出本地主用户与飞书用户各自仍非终态的会话，终态会话不列，放行分支同样打印。
@pytest.mark.parametrize("exits_after_cleanup", [False, True], ids=["rollback", "continue"])
def test_update_stop_failure_names_blocking_background_sessions(update_installation, monkeypatch, capsys,  # noqa: F811
                                                                exits_after_cleanup):
    from agent_py_agent.agent.gateway_parts.daemon_control import write_pid_record
    from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity

    case = update_installation
    local_home = installer.workspace_path(case.prefix)
    feishu_home = resolve_owner_home(case.prefix / "data", OwnerIdentity.provider_user("feishu", "ou_s4user")).home_dir
    blocking = {
        "bg-s4-local-unknown": (_session(local_home, "bg-s4-local-unknown", "unknown"), "unknown"),
        "bg-s4-feishu-running": (_session(feishu_home, "bg-s4-feishu-running", "running"), "running"),
    }
    settled = _session(local_home, "bg-s4-local-done", "killed")
    gateway = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        write_pid_record(case.service / "gateway.pid", process_identity=build_process_identity(gateway.pid))
        launcher = str(case.prefix / "bin/my-agent-preview")
        original_run = subprocess.run

        def run(command, **kwargs):
            if command[0] != launcher:
                return original_run(command, **kwargs)
            return subprocess.CompletedProcess(command, 2 if command[1:3] == ["gateway", "stop"] else 0)

        def cleanup(_prefix):
            if exits_after_cleanup:
                gateway.kill()
                gateway.wait(timeout=5)
            return []

        monkeypatch.setattr(installer.subprocess, "run", run)
        monkeypatch.setattr(installer, "cleanup_orphan_background_processes", cleanup)
        if exits_after_cleanup:
            installer.update_services(case.prefix)
            summary = capsys.readouterr().out
            assert "已确认原进程已退出，继续离线更新" in summary
        else:
            with pytest.raises(ValueError, match="原实例服务控制未完成：gateway stop") as error:
                installer.update_services(case.prefix)
            summary = str(error.value)
            assert "遗留进程清理后仍在运行" in summary
        assert "仍未结束的后台会话 2 个" in summary
        for session_id, (record, status) in blocking.items():
            assert record.is_file()
            assert f"{session_id}（状态 {status}，记录 {record}）" in summary
        assert settled.is_file() and "bg-s4-local-done" not in summary
    finally:
        gateway.kill()
        gateway.wait(timeout=5)
