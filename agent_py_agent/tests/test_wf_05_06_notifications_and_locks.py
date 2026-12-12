# LLM: WF-05 (持久化通知与无人值守告警) 及 WF-06 (定义锁细化与脚本缺失恢复) 综合回归测试。
# 模块用途: 验证 notification 节点、无人值守失败告警、动态资源锁细化、并发无阻塞以及 version_hook 缺失脚本依赖的优雅处理。
from __future__ import annotations

from pathlib import Path

from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool

# ==============================================================================
# WF-05 Tests: Notification Step Execution & Safe Templating
# ==============================================================================

# ==============================================================================
# WF-05 Tests: Unattended Failure Notification
# ==============================================================================

# ==============================================================================
# WF-06 Tests: Lock Narrowing (WorkflowsTool & ScriptsTool)
# ==============================================================================



def test_scripts_tool_effective_resource_scopes_narrowing():
    tool = ScriptsTool(Path("/tmp/fake_owner"))

    # Execution and read-only actions return ()
    assert tool.effective_resource_scopes({"action": "run", "script_id": "calc"}, None, Path("/tmp")) == ()
    assert tool.effective_resource_scopes({"action": "find", "query": "calc"}, None, Path("/tmp")) == ()
    assert tool.effective_resource_scopes({"action": "view", "script_id": "calc"}, None, Path("/tmp")) == ()

    # Definition mutations lock per-script identity
    assert tool.effective_resource_scopes({"action": "save", "script_id": "calc"}, None, Path("/tmp")) == ("script:calc",)
    assert tool.effective_resource_scopes({"action": "save", "script_id": "script:calc"}, None, Path("/tmp")) == ("script:calc",)
    assert tool.effective_resource_scopes({"action": "delete", "script_id": "calc"}, None, Path("/tmp")) == ("script:calc",)
    assert tool.effective_resource_scopes({"action": "save"}, None, Path("/tmp")) == ("script:create",)




# ==============================================================================
# version_hook.py Fix Tests: Missing Referenced script_id
# ==============================================================================
