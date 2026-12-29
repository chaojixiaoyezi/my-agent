"""命令身份与是否托管、宿主目录是否只读分开判定。"""
from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from agent_py_agent.agent.tooling.shell import _subprocess_text_env
from agent_py_agent.cli import (
    gateway_process,
    gateway_start_command,
    gateway_stop_command,
    parser,
    update,
)


@pytest.mark.parametrize("args", [
    ["start"], ["start", "--force"], ["stop"], ["stop", "--update"],
    ["stop", "--stop-background"], ["restart"], ["restart", "--drain"], ["restart", "--force"],
])
@pytest.mark.parametrize("admin", [False, True])
def test_gateway_control_refused_before_reading_or_changing_service(args, admin, tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "agent.yaml"
    cfg.write_text(f'model_backend: echo\nmy_agent_home: "{tmp_path / "data"}"\n')
    owner = None if admin else tmp_path / "owners/feishu/users/test"
    env = _subprocess_text_env(owner, sandboxed=True, foreground_admin_full_access=admin)
    assert ("MY_AGENT_HOST_STATE_READ_ONLY" in env) is not admin

    def unexpected(*args, **kwargs):
        pytest.fail("代理命令不应进入服务控制流程")

    for module in (gateway_process, gateway_start_command, gateway_stop_command):
        monkeypatch.setattr(module, "make_lightweight_cli_agent_context", unexpected)
    with patch.dict(os.environ, env, clear=True):
        assert parser.main(["--config", str(cfg), "gateway", *args]) != 0
    output = capsys.readouterr()
    assert not output.out and "restart_gateway" in output.err
    assert output.err.count("。") == 1 and output.err.endswith("。\n")


@pytest.mark.parametrize("action", [["start"], ["restart"], ["stop", "--stop-background"]])
def test_command_rejection_survives_invisible_host_config(action, tmp_path, capsys):
    env = _subprocess_text_env(tmp_path / "owner", sandboxed=True)
    with patch.dict(os.environ, env, clear=True):
        assert parser.main(["--config", str(tmp_path / "hidden.yaml"), "gateway", *action]) == 2
    output = capsys.readouterr()
    assert not output.out and "restart_gateway" in output.err and len(output.err.splitlines()) == 1


def test_command_may_check_offline_package_but_cannot_start_installer(tmp_path, capsys):
    cfg = tmp_path / "agent.yaml"
    cfg.write_text("model_backend: echo\n")
    args = ["--config", str(cfg), "update", "--package", str(tmp_path / "private.run")]
    with patch.dict(os.environ, _subprocess_text_env(sandboxed=True, foreground_admin_full_access=True)), \
         patch.object(update.installation_maintenance, "apply_offline_update", return_value="ready") as install:
        assert parser.main([*args, "--check"]) == 0
        assert install.call_count == 1 and install.call_args.kwargs["check_only"]
        capsys.readouterr()
        install.side_effect = AssertionError("代理命令不应启动可能停服的安装器")
        assert parser.main(args) != 0
        assert install.call_count == 1
        assert "终端" in capsys.readouterr().err
