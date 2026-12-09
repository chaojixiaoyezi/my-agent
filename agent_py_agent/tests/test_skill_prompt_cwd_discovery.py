# LLM: 真实SimpleAgent、真实SkillsService与真实路径门，TUI(local/main)与飞书owner同测；不调用模型、不碰真实家目录。
# 模块用途: 守住“模型按提示写的普通 Skill 能被任务运行快照找到”，以及拒写/找不到时给出确切可写位置。
from pathlib import Path

import pytest

from agent_py_agent.agent.agent_core.run_task_workspace_writer import (
    attach_run_task_workspace_context,
)
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.assets.skill_adapter import get_owner_skill_descriptor
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.path_access_policy import _host_write_block
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home

OWNERS = {"tui": ("local", "main", "main"), "feishu": ("feishu", "user", "ou_p13probe")}
SKILL = "---\nname: {name}\ndescription: 值班规则探针\n---\n\n# {name}\n收件人按值班表。\n"


# LLM: 飞书owner先按生产入口建家目录；两种owner都用同一echo后端与临时数据根。
# 函数用途: 构造指定渠道owner的真实代理。
def _agent(tmp_path: Path, surface: str, root: Path) -> SimpleAgent:
    provider, kind, owner_id = OWNERS[surface]
    home = tmp_path / "home"
    if surface == "feishu":
        ensure_owner_home(home, OwnerIdentity(provider, kind, owner_id))
    return SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(home), my_agent_owner_provider=provider,
                                   my_agent_owner_kind=kind, my_agent_owner_id=owner_id), root)


# LLM: 网关客户端cwd与服务根不同、本轮又建了运行任务目录时，提示词cwd下的.agents/skills必须进快照（P1-3）。
# 函数用途: 核对任务运行快照同时扫描提示给模型的cwd。
@pytest.mark.parametrize("surface", sorted(OWNERS))
def test_task_run_snapshot_includes_skills_under_prompt_cwd(tmp_path, surface):
    client = tmp_path / "client-project"
    (client / ".agents" / "skills" / "proj_rule").mkdir(parents=True)
    (client / ".agents" / "skills" / "proj_rule" / "SKILL.md").write_text(SKILL.format(name="proj_rule"))
    agent = _agent(tmp_path, surface, tmp_path / "service")
    params = RunParams(
        request_id=f"p13-{surface}", run_id=f"p13-{surface}", task_id=f"p13-{surface}",
        task_attributes={"conversation_execution_cwd": str(client),
                         "conversation_runtime_workspace_roots": [str(client)]},
        delivery_contract={"schema_version": "delivery_contract.v1", "artifacts": []},
    )
    updated = attach_run_task_workspace_context(agent, params, "按值班规则建监控")
    agent._current_run_params = updated
    try:
        assert f"cwd: {client.resolve()}" in "\n".join(updated.inject)
        task_workspace = Path(agent._current_run_task_workspace)
        assert task_workspace.resolve() != client.resolve()
        names = {Path(entry.path).parent.name for entry in agent.current_skill_snapshot().enabled_entries()}
        assert "proj_rule" in names
    finally:
        del agent._current_run_params


# LLM: Owner级skills/与家目录根.agents/skills/归宿主；拒写必须给出该owner workspace下可写且必被快照扫描的确切路径。
# 函数用途: 核对两类Owner级Skill目录及其它宿主状态的拒写提示。
@pytest.mark.parametrize("surface", sorted(OWNERS))
def test_owner_skill_write_block_names_writable_skill_path(tmp_path, surface):
    agent = _agent(tmp_path, surface, tmp_path / "service")
    owner_home = Path(agent.home_paths.owner_home_dir).resolve()
    data_root = (tmp_path / "home").resolve()
    writable = owner_home / "workspace" / ".agents" / "skills"
    for target, skill_id in ((owner_home / "skills" / "rule_a" / "SKILL.md", "rule_a"),
                             (owner_home / ".agents" / "skills" / "rule_b" / "refs" / "x.md", "rule_b")):
        decision = _host_write_block(target, data_root)
        assert decision is not None and decision.code == "PATH_HOST_STATE_WRITE_BLOCKED"
        assert str(writable / skill_id / "SKILL.md") in decision.message
        assert "<workspace>/.agents/skills" not in decision.message
    other = _host_write_block(owner_home / "runtime.db", data_root)
    assert other is not None and f"{writable}/<skill_id>/SKILL.md" in other.message


# LLM: 推荐位置必须真能写：owner墙下文件工具对<owner_home>/workspace/.agents/skills放行，且不是宿主状态。
# 函数用途: 核对拒写提示给的位置不会再被同一路径门拒绝。
@pytest.mark.parametrize("surface", sorted(OWNERS))
def test_recommended_skill_path_is_writable(tmp_path, surface):
    agent = _agent(tmp_path, surface, tmp_path / "service")
    owner_home = Path(agent.home_paths.owner_home_dir).resolve()
    target = owner_home / "workspace" / ".agents" / "skills" / "rule_c" / "SKILL.md"
    assert _host_write_block(target, (tmp_path / "home").resolve()) is None


# LLM: 工作流skill_ids找不到时报文要带被请求的id、可写标准根和核对入口，模型据此一步自修。
# 函数用途: 核对缺失Skill报错内容。
def test_missing_skill_message_names_id_and_writable_root(tmp_path):
    owner_home = tmp_path / "owner"
    owner_home.mkdir()
    with pytest.raises(FileNotFoundError) as caught:
        get_owner_skill_descriptor(owner_home, "oncall_rules")
    message = str(caught.value)
    assert "oncall_rules" in message and "skill_search" in message
    assert str(owner_home / "workspace" / ".agents" / "skills") in message
