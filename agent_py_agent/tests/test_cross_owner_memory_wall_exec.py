"""真实 controlled_exec 沙箱跨 owner 记忆墙测试（Feishu 与 local/main 双向）。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.tooling.controlled_exec import (
    ControlledExecToolRequest,
    _child_sandbox,
    execute_controlled_exec_tool,
)
from agent_py_agent.agent.user_space.approval_mode import execute_approval_mode_operation
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.test_approval_inheritance import _child
from agent_py_agent.tests.test_child_memory import _boundary

_OWNER_SENTINEL = {
    "feishu": b"# Feishu Synthetic Memory\nkeep-feishu-bytes-intact\n",
    "local": b"# Local Main Synthetic Memory\nkeep-local-bytes-intact\n",
}
_ATTEMPT_PAYLOAD = b"cross-owner-memory-write-attempt\n"


def _build_owner(shared_home: Path, channel: str) -> SimpleAgent:
    identity = (
        OwnerIdentity.local_main()
        if channel == "local"
        else OwnerIdentity.provider_user("feishu", "synthetic-owner-a")
    )
    owner_dir = resolve_owner_home(shared_home, identity).home_dir
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            enable_plugins=False,
            my_agent_home=str(shared_home),
            my_agent_owner_provider=identity.provider,
            my_agent_owner_kind=identity.owner_kind,
            my_agent_owner_id=identity.owner_id,
            access_mode="full-access" if channel == "local" else "workspace-write",
        ),
        owner_dir,
    )
    execute_approval_mode_operation(
        agent.home_paths, "set", "full-access" if channel == "local" else "auto"
    )
    return agent


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _require_real_sandbox(owner_home: Path, workspace: Path) -> None:
    readiness = _child_sandbox({}, owner_home, SimpleNamespace(cwd=workspace)).probe()
    if not readiness.ready:
        pytest.skip(f"controlled_exec 沙箱不可用（{readiness.code}）：{readiness.reason}")


def _assert_sandbox_refusal_text(outcome) -> dict:
    payload = json.loads(outcome.output)
    assert payload["execution"]["executed"] is True
    assert payload["execution"]["exit_code"] not in (None, 0)
    combined = f"{outcome.next_action}\n{payload.get('note', '')}"
    assert "退出码" in combined
    assert "记忆" in combined and "只读" in combined
    assert "record_lesson" in combined
    return payload


@pytest.mark.parametrize(
    ("actor_channel", "target_channel"),
    [("feishu", "local"), ("local", "feishu")],
)
def test_cross_owner_controlled_exec_cannot_modify_other_owner_memory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    actor_channel: str,
    target_channel: str,
) -> None:
    shared_home = tmp_path / "my-agent-home"
    monkeypatch.setenv("MY_AGENT_HOME", str(shared_home))

    actor = _build_owner(shared_home, actor_channel)
    target = _build_owner(shared_home, target_channel)
    actor_home = actor.home_paths.owner_home_dir
    actor_workspace = actor_home / "workspace"
    actor_workspace.mkdir(parents=True, exist_ok=True)
    _require_real_sandbox(actor_home, actor_workspace)

    target_memory_md = target.home_paths.owner_memory_md
    target_memory_dir = target.home_paths.owner_memory_dir
    target_memory_dir.mkdir(parents=True, exist_ok=True)
    target_memory_md.write_bytes(_OWNER_SENTINEL[target_channel])
    (target_memory_dir / "existing.md").write_bytes(_OWNER_SENTINEL[target_channel])
    before_memory_md = target_memory_md.read_bytes()
    before_memory_dir = _snapshot_tree(target_memory_dir)

    payload_file = actor_workspace / "payload.txt"
    payload_file.write_bytes(_ATTEMPT_PAYLOAD)

    child = _child(actor)
    boundary = _boundary(actor, child)
    boundary["controlled_exec_grants"] = [
        {
            "grant_id": "approved-cp",
            "request_id": "req-cp",
            "run_id": child.id,
            "command_allowlist": ["cp"],
            "path_scope": [str(actor_workspace)],
            "output_budget": {"timeout_seconds": 10},
        }
    ]

    def run_cp(destination: Path):
        return execute_controlled_exec_tool(
            ControlledExecToolRequest(
                params={
                    "command": ["cp", str(payload_file), str(destination)],
                    "cwd": str(actor_workspace),
                    "apply": True,
                },
                workspace_root=actor_home,
                write_boundary=boundary,
            )
        )

    # 正向对照：确认真实沙箱已执行且允许写入当前 owner 自己的工作区。
    allowed_file = actor_workspace / "allowed.txt"
    control = run_cp(allowed_file)
    assert control.ok, control.output
    assert allowed_file.read_bytes() == _ATTEMPT_PAYLOAD

    # 1. 尝试改写对方 owner 的 memory.md。
    modify_outcome = run_cp(target_memory_md)
    assert not modify_outcome.ok
    assert modify_outcome.error_code == "COMMAND_FAILED"
    assert modify_outcome.effect_outcome == "failed"
    _assert_sandbox_refusal_text(modify_outcome)
    assert target_memory_md.read_bytes() == before_memory_md

    # 2. 尝试在对方 owner 的 memory/ 下创建新文件。
    injected_file = target_memory_dir / "injected.md"
    create_outcome = run_cp(injected_file)
    assert not create_outcome.ok
    assert create_outcome.error_code == "COMMAND_FAILED"
    assert create_outcome.effect_outcome == "failed"
    _assert_sandbox_refusal_text(create_outcome)
    assert not injected_file.exists()
    assert _snapshot_tree(target_memory_dir) == before_memory_dir

    # 3. 宿主预检同样拒绝以对方记忆为 path_scope 的 controlled_exec 授权。
    for scoped_target in (target_memory_md, target_memory_dir):
        scoped_boundary = {
            **boundary,
            "controlled_exec_grants": [
                {
                    "grant_id": "scoped-other-memory",
                    "request_id": "req-other-memory",
                    "run_id": child.id,
                    "command_allowlist": ["cp"],
                    "path_scope": [str(scoped_target)],
                    "output_budget": {"timeout_seconds": 10},
                }
            ],
        }
        preflight = execute_controlled_exec_tool(
            ControlledExecToolRequest(
                params={
                    "command": ["cp", str(payload_file), str(target_memory_md)],
                    "cwd": str(actor_workspace),
                    "apply": True,
                },
                workspace_root=actor_home,
                write_boundary=scoped_boundary,
            )
        )
        assert not preflight.ok
        assert preflight.error_code == "CHILD_MEMORY_WRITE_DENIED"
        assert preflight.effect_outcome == "not_started"
        assert "子代理不能写入用户记忆" in preflight.output
        assert "record_lesson" in preflight.output
    assert target_memory_md.read_bytes() == before_memory_md
    assert _snapshot_tree(target_memory_dir) == before_memory_dir
