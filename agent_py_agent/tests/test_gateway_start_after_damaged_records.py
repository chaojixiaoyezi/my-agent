"""断电或写坏的本地记录不能让服务从此起不来：持生命周期锁即证明原进程已退出，记录改名留存后照常启动。"""
import json
import os
from argparse import Namespace

import pytest

from agent_py_agent.agent.gateway_parts import daemon_control, standalone_sources
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.gateway_state_bounds import GATEWAY_STATE_MAX_BYTES
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard
from agent_py_agent.cli import common, gateway_process

DAMAGED = {
    "empty": b"",
    "half": b'{"pid": 4711, "status": "runn',
    "garbage": bytes(range(128, 256)) * 8,
    "zeros": b"\0" * 4096,
    "list": b"[]",
    "no_fields": b"{}",
    "unknown_status": b'{"pid": 4711, "status": "draining"}',
    "unhashable_status": b'{"pid": 4711, "status": []}',
    "oversized": b'{"pid": 4711, "status": "running", "blob": "' + b"x" * GATEWAY_STATE_MAX_BYTES + b'"}',
}


def _start(tmp_path, monkeypatch, paths):
    """真实的公开启动入口，走到加载服务端为止；返回值 19 表示启动没有被拒绝。"""
    config = tmp_path / "chosen.yaml"
    config.write_text(f'model_backend: echo\nmy_agent_home: "{tmp_path / "home"}"\n')
    monkeypatch.setattr(common, "cold_gateway_paths", lambda _: paths)
    monkeypatch.setattr(gateway_process, "mark_hosting_gateway_process", lambda: None)
    monkeypatch.setattr(gateway_process, "_run_standalone_gateway", lambda args, lifecycle: 19)
    return gateway_process.cmd_gateway_run(Namespace(config=config, workspace_root=""))


@pytest.mark.parametrize("name", ["state", "pid"])
@pytest.mark.parametrize("content", DAMAGED.values(), ids=DAMAGED)
def test_damaged_record_of_a_gone_process_never_prevents_the_start(tmp_path, monkeypatch, capsys, name, content):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    record = getattr(paths, name)
    record.write_bytes(content)

    assert _start(tmp_path, monkeypatch, paths) == 19

    kept = list(paths.root.glob(record.name + ".damaged-*"))
    assert [file.read_bytes() for file in kept] == [content]
    log = capsys.readouterr().err
    assert f"damaged_record_set_aside file={record} bytes={len(content)} kept_as={kept[0].name}" in log


def test_unreadable_state_is_not_touched_while_another_process_holds_the_lifecycle(tmp_path, monkeypatch, capsys):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    paths.state.write_bytes(b"")
    paths.pid.write_bytes(b"")

    with standalone_lifecycle_guard(paths.root):
        assert _start(tmp_path, monkeypatch, paths) == 2
    assert "GATEWAY_LIFECYCLE_UNAVAILABLE" in capsys.readouterr().err
    # 没有持锁证明的调用者（强制启动、重启命令）仍只报告，不改动原记录。
    with pytest.raises(standalone_sources.StandaloneSourceUnproven):
        standalone_sources.check_standalone_sources(paths)
    with daemon_control.gateway_start_slot(paths.pid) as inspect_slot, pytest.raises(daemon_control.GatewayStartUnverified):
        inspect_slot()
    assert paths.state.read_bytes() == paths.pid.read_bytes() == b""


@pytest.mark.parametrize("change", [
    {"host_id": "machine-before-the-container-was-recreated"},
    {"start_time": "not comparable with this system"},
    {"start_time": None},
], ids=["other_host_id", "incomparable_birth", "no_birth"])
def test_reused_or_unprovable_pid_never_prevents_the_start(tmp_path, monkeypatch, change):
    """重启后原 PID 常属于别的程序；锁已在本进程手里，读不出出生时间不能再当作服务仍在运行。"""
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    paths.pid.write_text(json.dumps({**build_process_identity(os.getppid()), "kind": "my-agent-gateway", **change}))
    assert _start(tmp_path, monkeypatch, paths) == 19


@pytest.mark.parametrize("operation", ["start", "force_start", "restart"])
@pytest.mark.parametrize("damage", ["state", "pid", "pid_of_other_host"])
def test_terminal_commands_start_too_when_no_gateway_holds_the_lifecycle(tmp_path, monkeypatch, operation, damage):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    if damage == "pid_of_other_host":
        paths.pid.write_text(json.dumps({**build_process_identity(os.getppid()), "kind": "my-agent-gateway", "host_id": "old"}))
    else:
        getattr(paths, damage).write_bytes(b"")
    config = tmp_path / "chosen.yaml"
    config.write_text(f'model_backend: echo\nmy_agent_home: "{tmp_path / "home"}"\n')
    started = []

    def spawn(*_args, **_kwargs):
        started.append(True)
        raise InterruptedError("到达真实启动子进程的位置")

    monkeypatch.setattr(gateway_process, "gateway_paths", lambda _: paths)
    monkeypatch.setattr(gateway_process, "_spawn_gateway_process", spawn)
    command = gateway_process.cmd_gateway_restart if operation == "restart" else gateway_process.cmd_gateway_start
    with pytest.raises(InterruptedError):
        command(Namespace(config=config, force=operation == "force_start", timeout=1, workspace_root=""))
    assert started == [True]


def test_live_start_of_another_process_is_still_respected(tmp_path, monkeypatch, capsys):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    paths.pid.write_text(json.dumps({**build_process_identity(os.getppid()), "kind": "my-agent-gateway"}))
    before = paths.pid.read_bytes()
    assert _start(tmp_path, monkeypatch, paths) == 2
    assert "原服务仍在运行" in capsys.readouterr().err
    assert paths.pid.read_bytes() == before
