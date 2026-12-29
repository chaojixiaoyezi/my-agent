"""一步内复用问答材料。读旧身份、执行和提交仍各自在现场检查。"""
import json
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent_py_agent.agent import core, path_access_policy
from agent_py_agent.agent.backends.base import EchoBackend, ModelResponse
from agent_py_agent.agent.capability import agents_source_files as files
from agent_py_agent.agent.capability.agents_source_contract import AgentsContractError
from agent_py_agent.agent.capability.agents_source_host import build_agents_source_repository
from agent_py_agent.agent.capability.persona_repository import PersonaRepository
from agent_py_agent.agent.common import cache_freshness, step_looks
from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.prompting_parts import thread_persona as persona
from agent_py_agent.agent.prompting_parts.builder import PromptBuilder, PromptBuildRequest
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings import capability_config_reload as settings
from agent_py_agent.agent.user_space import owner_policy, owner_resolver


def _builder(root, identity):
    home = owner_resolver.home_paths_with_owner(home_paths(root), owner_resolver.ensure_owner_home(root, identity))
    config = AgentConfig(model_backend="echo", prompt_files=[], my_agent_home=str(root))
    repo = PersonaRepository.from_home_paths(home)
    repo.agents_source = build_agents_source_repository(SimpleNamespace(config=config, home_paths=home))
    return PromptBuilder(config, root, home_paths=home, persona_repository=repo)


@pytest.fixture(params=[owner_resolver.OwnerIdentity.local_main(), owner_resolver.OwnerIdentity.provider_user("feishu", "ou_step")])
def builder(tmp_path, request):
    return _builder(tmp_path.resolve() / "home", request.param)


def _request():
    return PromptBuildRequest("继续", [], workspace_context_override="工作区", clock_context_override="",
        thread_persona=persona.ThreadPersonaScope("same", 0, "profile", ("echo", "native")))


def _watch(monkeypatch, counts, module, name):
    call = getattr(module, name)

    def counted(*args, **kwargs):
        counts[name] += 1
        return call(*args, **kwargs)
    monkeypatch.setattr(module, name, counted)


@pytest.mark.parametrize("n", [1000, 10000])
def test_one_preparation(builder, monkeypatch, n):
    home = builder.home_paths
    home.owner_agents_md.write_text("约定甲")
    builder.prepare_stable_sections(_request())
    home.owner_agents_md.write_text("约定乙")
    later = time.time() + 2 * cache_freshness.CACHE_TRUST_AGE_SECONDS
    monkeypatch.setattr(cache_freshness, "time", SimpleNamespace(time=lambda: later))
    counts = Counter()
    for module, name in [(files, "_directory_identities"), (persona, "_read_snapshot_cached"),
                         (persona, "ensure_private_dir"), (persona, "resolve_access_path"),
                         (persona, "_read_persona_epoch_state"), (owner_policy, "_checked_policy_bytes"),
                         (path_access_policy, "_resolve_dangerous_roots")]:
        _watch(monkeypatch, counts, module, name)
    with step_looks.one_step():
        request = _request()
        request.stable_sections = builder.prepare_stable_sections(request)
        for _ in range(n):
            value = builder.prepare_render_input(request)
            assert "约定甲" in value.dynamic and "约定乙" in value.persona_updates
    print(n, counts)
    assert counts["_read_snapshot_cached"] == 1
    assert counts["_read_persona_epoch_state"] <= 2
    # 旧前缀与修改后的增量分别核权，不能借旧前缀的权限放行新内容。
    assert counts["_directory_identities"] == 3
    assert counts["_checked_policy_bytes"] <= 3
    assert counts["_resolve_dangerous_roots"] == 0
    if hasattr(os, "O_NOFOLLOW_ANY"):
        assert counts["ensure_private_dir"] == counts["resolve_access_path"] == 0


def test_a_failed_read_is_not_kept_for_the_rest_of_the_step(builder, monkeypatch):
    builder.home_paths.owner_agents_md.write_text("约定甲")
    builder.prepare_stable_sections(_request())
    with step_looks.one_step():
        with monkeypatch.context() as broken:
            broken.setattr(persona, "_read_persona_epoch_state", MagicMock(side_effect=OSError("disk")))
            assert "约定甲" not in builder.prepare_stable_sections(_request()).dynamic
        assert "约定甲" in builder.prepare_stable_sections(_request()).dynamic


def test_snapshot_folder_link(builder):
    builder.prepare_stable_sections(_request())
    folder = builder.home_paths.owner_home_dir / "persona" / "thread_prefix"
    folder.symlink_to(folder.rename(folder.with_name("previous")), target_is_directory=True)
    with step_looks.one_step(), pytest.raises(ValueError, match="PERSONA_PREFIX_SYMLINK"):
        builder.prepare_stable_sections(_request())


def test_edits_and_owner_keys(builder):
    home = builder.home_paths
    other = _builder(home.root, owner_resolver.OwnerIdentity.provider_user("feishu", "ou_peer"))
    first, second = home.owner_agents_md, other.home_paths.owner_agents_md
    first.write_text("甲的工作约定")
    second.write_text("乙的工作约定")
    a, b = _request(), _request()
    with step_looks.one_step():
        a.stable_sections = builder.prepare_stable_sections(a)
        b.stable_sections = other.prepare_stable_sections(b)
        assert "甲的工作约定" in a.stable_sections.dynamic and "乙的工作约定" not in a.stable_sections.dynamic
        assert "乙的工作约定" in b.stable_sections.dynamic and "甲的工作约定" not in b.stable_sections.dynamic
        first.write_text("甲的新约定")
        step_looks.forget_all()
        assert "甲的新约定" in builder.prepare_render_input(a).persona_updates
        assert not other.prepare_render_input(b).persona_updates
        subprocess.run([sys.executable, "-I", "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('进程修改')",
                        first], check=True)
        step_looks.after_external_change()
        assert "进程修改" in builder.prepare_render_input(a).persona_updates
        assert not other.prepare_render_input(b).persona_updates


@pytest.mark.parametrize("swap", ["link", "parent", "file"])
def test_remembered_identity_stays_live(builder, swap):
    repo = builder.persona_repository
    source = repo.agents_source
    path = source.default_path
    path.write_text("冻结的原件")
    with step_looks.one_step():
        previous = repo.load("agents").agents_source_metadata
        request = _request()
        request.stable_sections = builder.prepare_stable_sections(request)
        assert "冻结的原件" in request.stable_sections.dynamic
        if swap == "parent":
            ancestor = path.parent.parent
            old = ancestor.rename(ancestor.with_name("previous"))
            ancestor.mkdir()
            (old / path.parent.name).rename(path.parent)
        else:
            old = path.rename(path.with_suffix(".old"))
            if swap == "link":
                path.symlink_to(old)
            else:
                path.write_bytes(old.read_bytes())
        expected = "AGENTS_SOURCE_UNSAFE_PATH" if swap == "link" else "AGENTS_SOURCE_IDENTITY_CHANGED"
        for _ in range(2):
            with pytest.raises(AgentsContractError) as error:
                source.require_active_permission(previous)
            assert error.value.code == expected and str(error.value) == f"{expected}:locator"
            step_looks.forget_all()
        assert "冻结的原件" not in builder.prepare_render_input(request).dynamic
        assert "冻结的原件" not in builder.prepare_stable_sections(_request()).dynamic


def test_two_tools_one_question(builder, monkeypatch):
    from agent_py_agent.agent.tooling import web_fetch_runtime

    home = builder.home_paths
    file = home.owner_permissions_json
    config = AgentConfig(model_backend="echo", my_agent_home=str(home.root), enable_plugins=False, mcp_servers={},
        enable_subagents=False, orphan_supervision_interval_seconds=0, my_agent_owner_provider=home.owner_provider,
        my_agent_owner_kind=home.owner_kind, my_agent_owner_id=home.owner_id.split("/")[-1])
    agent = core.SimpleAgent(config, home.owner_workspace_dir)
    replies = []
    response = MagicMock(status=200, headers={"Content-Type": "text/plain"})
    response.read.return_value = b"first-receipt"
    send = MagicMock(return_value=(MagicMock(), response))
    monkeypatch.setattr(web_fetch_runtime, "_send_pinned", send)

    class TwoTools(EchoBackend):
        def generate(self, prompt, messages=None, **options):
            replies.append(str(messages))
            turn = len(replies)
            if turn == 2:
                policy = json.loads(file.read_bytes())
                policy["network"]["enabled"] = False
                file.write_text(json.dumps(policy))
            calls = [{"id": f"fetch{turn}", "name": "web_fetch", "input": {"url": f"https://8.8.8.8/{turn}"}}]
            return ModelResponse("" if turn < 3 else "完成", self.name, tool_use_blocks=calls if turn < 3 else [])

    try:
        agent.backend = TwoTools()
        agent.run("按顺序读两次", save=False, allowed_tools=["web_fetch"])
        assert len(replies) == 3 and "first-receipt" in replies[1], replies[-1][-1100:]
        assert "NETWORK_ACCESS_DISABLED" in replies[2], replies[2][-1100:]
        assert send.call_count == 1
    finally:
        agent.scheduler_service.monitor_pool.shutdown()
        agent.tools.close_mcp_clients()


@pytest.mark.parametrize("n", [1000, 10000])
def test_settings(builder, monkeypatch, n):
    from agent_py_agent.agent.settings import live_switches
    from agent_py_agent.agent.settings.config import load_config

    home = builder.home_paths
    cap = settings.default_capability_config_path(home.owner_home_dir)
    cap.parent.mkdir(exist_ok=True)
    yaml = home.root / "agent.yaml"
    cap.write_text("tool_program_enabled: true\n")
    yaml.write_text("enable_tools: true\n")
    agent = SimpleNamespace(home_paths=home, root=home.owner_home_dir, config=load_config(yaml))
    counts = Counter()
    stat, lstat, read = os.stat, os.lstat, Path.read_bytes

    def check(path, *args, **kwargs):
        if path in (cap, yaml):
            counts[path.name] += 1
        return stat(path, *args, **kwargs)

    def inspect(path, *args, **kwargs):
        if path in (str(cap), str(yaml)):
            counts["lstat"] += 1
        return lstat(path, *args, **kwargs)

    def content(path):
        if path == cap:
            counts["reads"] += 1
        return read(path)

    with step_looks.one_step():
        assert settings.capability_config_for_agent(agent).tool_program_enabled
        assert core._live_agent_config(agent, agent.config).enable_tools
        with monkeypatch.context() as watch:
            watch.setattr(os, "stat", check)
            watch.setattr(os, "lstat", inspect)
            watch.setattr(Path, "read_bytes", content)
            version = settings.capability_config_version(cap)
            for _ in range(n):
                assert settings.capability_config_for_agent(agent).tool_program_enabled
                assert settings.capability_config_version(cap) == version
                assert core._live_agent_config(agent, agent.config).enable_tools
        print(n, counts)
        # 测试宿主默认关闭了热更新等待窗口。按部署时的窗口连续看两步。
        monkeypatch.setattr(live_switches, "LIVE_CONFIG_MAX_STALENESS_SECONDS", 1.0)
        checked = agent.config._live_switch_binding.source.snapshot.checked_at
        monkeypatch.setattr(live_switches, "_monotonic", lambda: checked)
        cap.write_text("tool_program_enabled: false\n")
        yaml.write_text("enable_tools: false\n")
        step_looks.forget_all()
        assert not settings.capability_config_for_agent(agent).tool_program_enabled
        assert settings.capability_config_version(cap) != version
        assert not core._live_agent_config(agent, agent.config).enable_tools
        assert counts.total() <= 2
