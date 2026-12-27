"""部署时的链接可用，个人目录内后换的链接不能沿用旧结论。"""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.base import EchoBackend, ModelResponse
from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.settings import capability_config as config
from agent_py_agent.agent.settings.capability_config_reload import capability_config_for_agent
from agent_py_agent.agent.subagents import role_templates as roles
from agent_py_agent.agent.tooling import registry_invoke as registry
from agent_py_agent.agent.user_space import owner_policy, owner_resolver

pytestmark = pytest.mark.skipif(os.name != "posix", reason="需要符号链接")


@pytest.fixture(params=["local/main", "providers/feishu/users/ou_qpath"])
def linked(tmp_path, request):
    disk, link = tmp_path.resolve() / "disk", tmp_path / "link"
    disk.mkdir()
    link.symlink_to(disk)
    owner = owner_resolver.resolve_owner_home(link, owner_resolver.owner_identity_from_owner_id(request.param))
    home = owner_resolver.home_paths_with_owner(home_paths(link), owner)
    assert home.root == disk and home.owner_id == request.param
    home.owner_home_dir.mkdir(parents=True)
    home.owner_permissions_json.write_text('{"schema_version":"permissions.v1","network":{"enabled":true}}')
    return home, link


@pytest.mark.parametrize("case", ["home", "folder", "file", "project"])
def test_initial_link(linked, case):
    home, link = linked
    if case == "home":
        assert owner_policy.read_owner_policy_bundle_report(home).bundle.permissions["network"]["enabled"]
        raw = link / home.owner_permissions_json.relative_to(home.root)
        assert owner_policy.owner_policy_document_sha256(raw) == owner_policy.owner_policy_document_sha256(home.owner_permissions_json)
        return
    if case == "project":
        folder = link / "project/.agent/subagents/roles"
        folder.mkdir(parents=True)
        template = json.loads(roles._builtin_template_paths()[0].read_text())
        (folder / "mine.json").write_text(json.dumps(dict(template, id="mine", name="mine")))
        store = roles.load_role_template_store([folder])
        assert "mine" in store.templates and not store.issues
        return
    home.config_dir.mkdir()
    target = home.config_dir / "capability_config.yaml"
    target.write_text("background_user_action_notice_enabled: false")
    path = link / "config" / target.name
    if case == "file":
        path = link.parent / "current.yaml"
        path.symlink_to(target)
    agent = SimpleNamespace(home_paths=home, root=home.root, capability_config_path=path)
    with step_looks.one_step():
        assert not config.load_capability_config(path).background_user_action_notice_enabled
        before = config._config_stat_key(path)
        assert before[1:3] == (target.stat().st_dev, target.stat().st_ino)
        assert not capability_config_for_agent(agent).background_user_action_notice_enabled
        changed = target.with_suffix(".new")
        changed.write_text("background_user_action_notice_enabled: true")
        if case == "file":
            path.unlink()
            path.symlink_to(changed)
        else:
            changed.replace(target)
        assert capability_config_for_agent(agent).background_user_action_notice_enabled
    with step_looks.one_step():
        assert config._config_stat_key(path) != before
        assert config.load_capability_config(path).background_user_action_notice_enabled


def test_linked_home_question(linked):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    home, link = linked
    answers = []
    note = home.owner_workspace_dir / "note.txt"

    class Reader(EchoBackend):
        def generate(self, prompt, messages=None, **options):
            answers.append(messages)
            calls = [{"id": "read", "name": "read_file", "input": {"path": str(note)}}]
            return ModelResponse("完成" if len(answers) > 1 else "", self.name, tool_use_blocks=calls if len(answers) == 1 else [])

    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(link), enable_plugins=False, mcp_servers={},
        enable_subagents=False, orphan_supervision_interval_seconds=0, my_agent_owner_provider=home.owner_provider,
        my_agent_owner_kind=home.owner_kind, my_agent_owner_id=home.owner_id.split("/")[-1]), home.owner_workspace_dir)
    try:
        assert agent.home_paths.owner_home_dir == home.owner_home_dir
        note.write_text("linked-home-receipt")
        agent.backend = Reader()
        agent.run("读取 note.txt", save=False, allowed_tools=["read_file"])
        assert len(answers) == 2 and "linked-home-receipt" in str(answers[-1]), str(answers[-1])[:1300]
    finally:
        agent.scheduler_service.monitor_pool.shutdown()
        agent.tools.close_mcp_clients()


def test_revoke_in_running_tool(linked):
    home, _ = linked
    agent = SimpleNamespace(home_paths=home, owner_policy=owner_policy.resolve_effective_owner_policy(home))
    audit, observations = [], []

    def inspect(params, context):
        report = owner_policy.read_owner_policy_bundle_report(home)
        observations.append(report.bundle.permissions["network"]["enabled"])
        if len(observations) == 1:
            assert owner_policy.owner_network_scope(agent)[0]
            assert owner_policy.resolve_effective_owner_policy(home).network_enabled
            digest = owner_policy.owner_policy_document_sha256(home.owner_permissions_json)
            with ThreadPoolExecutor(1) as gateway:
                gateway.submit(owner_policy.cas_update_owner_network_permissions, home.root, home.owner_id,
                    expected_sha256=digest, enabled=False, egress=None, actor_owner_id="local/main",
                    append_audit=lambda intent: audit.append(intent) is None, verify_owner=lambda: None).result()
        observations.append(owner_policy.owner_network_scope(agent)[0])
        observations.append(owner_policy.resolve_effective_owner_policy(home).network_enabled)
        return registry.ToolHandlerOutcome("inspect", True, "ok")

    request = registry.AuthorizedToolDispatchRequest("inspect", SimpleNamespace(execute_scoped=inspect), {}, home.root, None,
        invocation_context=registry.ToolInvocationContext(runtime_snapshot=None))
    with step_looks.one_step():
        for _ in range(2):
            result = registry.execute_authorized_tool(request)
            assert result.ok, result.output
    assert len(audit) == 1 and not audit[0]["network_enabled"]
    assert observations == [True, False, False, False, False, False]
