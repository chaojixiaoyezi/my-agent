"""命令只展示计划；安装、停服、恢复均使用无外部效果的替身。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.cli.parser import build_parser, main


@pytest.mark.parametrize("scope", [["--all"], ["--owner", "local/main"],
                                   ["--owner", "providers/feishu/users/example"]])
def test_preview_is_not_an_activation(scope, capsys, monkeypatch):
    from agent_py_agent.agent.user_space import storage_control
    from agent_py_agent.cli import storage_export

    def unexpected_stop(*args, **kwargs):
        pytest.fail("预览及未开放域不能进入停服步骤")

    monkeypatch.setattr(storage_export, "_stop", unexpected_stop)
    args = ["storage", "export-back", *scope, "--dry-run", "--json"]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "plan_only" and not result["activated"]
    assert result["steps"] == ["fast_stop", "discover", "export", "restore", "handoff"]
    assert build_parser().parse_args(["dev", *args]).func.__name__ == "cmd_storage_export_back"
    monkeypatch.setattr(storage_control, "ENABLED", ())
    assert main(["storage", "export-back", *scope]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and "未启用" in lines[0]


def test_mutually_exclusive_selection_and_canonical_owner():
    assert main(["storage", "export-back", "--owner", "local/main", "--all"]) == 2
    assert main(["storage", "export-back", "--owner", "not_an_owner", "--dry-run"]) != 0


@pytest.mark.parametrize("stop", [False, True])
def test_unknown_inventory_or_stop_restarts_once_without_handoff(tmp_path, stop, capsys):
    from types import SimpleNamespace

    from agent_py_agent.cli.storage_export import Rehearsal
    from agent_py_agent.cli.update import cmd_update

    package = tmp_path / "inert.run"
    events = []

    def event(name, status):
        events.append(name)
        return status

    controls = Rehearsal(package, lambda: event("stop", stop), lambda: event("discover", False),
                         lambda: pytest.fail("no inventory"), lambda: pytest.fail("no handoff"),
                         lambda: event("restart", True))
    assert cmd_update(SimpleNamespace(package=package), rehearsal=controls) == 1
    assert events == (["stop", "discover", "restart"] if stop else ["stop", "restart"])
    assert len(capsys.readouterr().out.splitlines()) == 1
    assert not package.exists()
