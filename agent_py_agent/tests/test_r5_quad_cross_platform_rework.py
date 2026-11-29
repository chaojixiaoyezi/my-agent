"""R5 跨平台 Windows 无跟随守卫回归测试（coordination / assets / supervisor）。"""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import assets
from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.gateway_parts import supervisor as sv
from agent_py_agent.agent.gateway_parts.daemon_control import RunningPidReport
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.subagents import coordination
from agent_py_agent.agent.subagents.coordination import (
    creation_generation,
    note_creation_commit,
    subagent_creation_guard,
)


def test_coordination_bump_does_not_call_nofollow_utime_and_advances_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "subagents"
    workspace.mkdir(parents=True, exist_ok=True)
    utime_calls: list[tuple] = []

    def _forbidden_utime(*args, **kwargs):
        utime_calls.append((args, kwargs))
        raise NotImplementedError("utime: follow_symlinks unavailable on this platform")

    monkeypatch.setattr(os, "utime", _forbidden_utime)
    before = creation_generation(workspace)
    with subagent_creation_guard(workspace):
        note_creation_commit(workspace)
    after = creation_generation(workspace)
    assert utime_calls == []
    assert after[0] > before[0]
    assert after[1] is not None and after[1] != before[1]


def test_assets_bump_generation_skips_utime_when_nofollow_unsupported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "assets-home"
    home.mkdir(parents=True, exist_ok=True)
    utime_calls: list[tuple] = []

    def _record_utime(*args, **kwargs):
        utime_calls.append((args, kwargs))
        raise NotImplementedError("utime: follow_symlinks unavailable on this platform")

    monkeypatch.setattr(assets, "_UTIME_CAN_NOFOLLOW", False)
    monkeypatch.setattr(os, "utime", _record_utime)
    before = assets.asset_root_generation(home, "skills")
    assets._bump_asset_generation(home, collections={"skills"})
    after = assets.asset_root_generation(home, "skills")
    assert after > before
    assert utime_calls == [], "不支持 nofollow utime 的平台不应热路径调用 os.utime"


def test_assets_bump_generation_handles_runtime_utime_failure_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "assets-home-err"
    home.mkdir(parents=True, exist_ok=True)

    def _raise_utime(*_args, **_kwargs):
        raise NotImplementedError("utime: follow_symlinks unavailable on this platform")

    monkeypatch.setattr(assets, "_UTIME_CAN_NOFOLLOW", True)
    monkeypatch.setattr(os, "utime", _raise_utime)
    before = assets.asset_root_generation(home, "workflows")
    assets._bump_asset_generation(home, collections={"workflows"})
    assert assets.asset_root_generation(home, "workflows") > before


def test_supervisor_configuration_bytes_portable_on_windows_and_still_rejects_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir(parents=True, exist_ok=True)
    home = tmp_path / "home"
    config_file = tmp_path / "agent.yaml"
    raw_text = f'model_backend: echo\nmy_agent_home: "{home}"\ngateway_workspace: "{paths.root}"\n'
    config_file.write_text(raw_text, encoding="utf-8")

    agent = SimpleNamespace(
        config=SimpleNamespace(config_path=str(config_file)),
        home_paths=SimpleNamespace(root=home),
    )
    sup = sv.GatewaySupervisor(str(config_file), agent=agent)
    sup._paths = paths

    # 模拟 Windows 缺少 dir_fd 支持
    monkeypatch.setattr(nofollow_fs, "_supports_dir_fd", lambda: False)
    monkeypatch.setattr(sv, "get_running_pid_report", lambda *a, **kw: RunningPidReport(None))

    # 普通配置文件读取成功
    assert sv._configuration_bytes(sup) == raw_text.encode("utf-8")

    # 符号链接配置文件在 Windows 便携路径上依然被拒绝，start_gateway 拒绝启动
    target = tmp_path / "real_agent.yaml"
    config_file.rename(target)
    config_file.symlink_to(target)
    with pytest.raises(nofollow_fs.NoFollowPathError):
        sv._configuration_bytes(sup)
    monkeypatch.setattr(sv, "_spawn_gateway_process", lambda *a: pytest.fail("symlink config must not spawn"))
    assert sv.start_gateway(sup) is None
