"""只读工具和没有产物的收口不用解析交付目标，权限和真实引用仍现查。"""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

import pytest

from agent_py_agent.agent.agent_core import _finalization_service as delivery
from agent_py_agent.agent.agent_core import tool_call_runtime
from agent_py_agent.agent.conversation import workspace_context as workspace
from agent_py_agent.agent.tooling._filesystem_list import ListFilesTool
from agent_py_agent.tests.test_persona_write_guard import _promotion_request


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/member"])
@pytest.mark.parametrize("size", [1024, 10240])
def test_only_needed_roots(tmp_path, owner, size):
    home = tmp_path / "owners" / owner
    home.mkdir(parents=True)
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_user_md=home / "USER.md"))
    request = _promotion_request(agent, "list_files", {}, policy=ListFilesTool.runtime_policy)
    output = home / "tasks/day/id/output"
    ctx = SimpleNamespace(task_attributes={"run_workspace": {"output_dir": str(output)}}, archive_tool_calls=[])
    promote = tool_call_runtime._promote_conversation_task_for_work_tool

    def validate():
        return workspace.validate_workspace_directory(output, owner_home=home, is_admin=False, initializing=True)

    with (patch.object(Path, "resolve", autospec=True, side_effect=Path.resolve) as resolve,
          patch.object(delivery, "resolve_access_paths", wraps=delivery.resolve_access_paths) as roots):
        for _ in range(size):
            assert promote(request) is None and validate() == output
            assert delivery._structured_delivery_artifacts(ctx) == []
        walks = resolve.call_args_list
        counts = (walks.count(call(home, strict=False)), walks.count(call(home, strict=True)), roots.call_count)
        print(owner, size, counts)
        ctx.archive_tool_calls.append({"artifact_registry_refs": [{"status": "ready", "path": str(output / "a")}]})
        assert delivery._structured_delivery_artifacts(ctx)[0]["path"] == str(output / "a")
        assert roots.call_count == counts[2] + 2
    assert promote(_promotion_request(agent, "edit_file", {"path": "USER.md"})).error_code == "PERSONA_WRITE_REQUIRES_TOOL"
    (home / "tasks").symlink_to(tmp_path)
    with pytest.raises(workspace.WorkspaceDirectoryError):
        validate()
    assert counts == (0, 0, 0)
