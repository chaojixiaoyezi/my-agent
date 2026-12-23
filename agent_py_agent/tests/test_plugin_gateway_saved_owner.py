"""事件点必须使用与实际安装记录相同的本机 owner；样例只作内存计数。"""
import json
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import event_points, http_service, plugin_panels_http
from agent_py_agent.agent.plugin_display.service import (
    DisplayWiring,
    PanelQuery,
    PluginDisplayService,
)
from agent_py_agent.agent.plugin_events.hub import EventHubWiring, PluginEventHub
from agent_py_agent.agent.plugin_install_store import PluginInstallStore
from agent_py_agent.agent.plugin_management import PluginManagement, plugin_management_context
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import (
    owner_identity_from_owner_id,
    resolve_owner_home,
)
from agent_py_agent.tests.test_plugin_event_hub import _ManualExecutor
from scripts.build_plugin_files_package import build_files_package


def _host(tmp_path, monkeypatch):
    config = AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"),
                         enable_plugins=True, plugin_events_enabled=True, plugin_process_sandbox=True)
    agent = SimpleAgent(config, tmp_path)
    server = SimpleNamespace(agent=agent)
    monkeypatch.setattr(http_service, "_server_instance", server)
    return agent, server


def test_gateway_owner_reads_installations_without_identity_guesswork(tmp_path, monkeypatch):
    agent, server = _host(tmp_path, monkeypatch)
    context = event_points.gateway_event_context(agent, {"channel": "tui", "thread_id": "one"}, server=server)
    owner = context.publish.args[1]
    assert PluginInstallStore(owner).snapshot() == ()
    assert owner == resolve_owner_home(agent.home_paths.root, owner_identity_from_owner_id(agent.home_paths.owner_id))


def test_local_event_watch_reports_turn_in_its_own_process(tmp_path, monkeypatch):
    agent, server = _host(tmp_path, monkeypatch)
    home = agent.home_paths
    owner = resolve_owner_home(home.root, owner_identity_from_owner_id(home.owner_id))
    service = PluginManagement(plugin_management_context(owner, home, agent.config, agent.conversation_store.threads,
                               actor_id="admin", channel="tui", conversation_id="normal", is_admin=True))
    sample = Path(__file__).parent / "plugin_samples/fixtures/event-watch"
    declaration = json.loads((sample / "declaration.json").read_text(encoding="utf-8"))
    source = build_files_package(declaration, sample, owner.workspace_dir / "event-watch.zip")
    installed = service.command(f'/plugins install "{source}"', revision=service.catalog().revision, request_id="install")
    assert installed["state"] == "succeeded", installed
    preview = service.command("/plugins enable event-watch", revision=service.catalog().revision, request_id="preview")
    confirmation = preview["details"]["confirmation"]
    enabled = service.command(f'/plugins enable event-watch --confirm {confirmation["confirm_code"]}',
                              revision=service.catalog().revision, request_id="enable")
    assert enabled["state"] == "succeeded", enabled
    # 手动驱动原排队任务以确知完成点；安装表、授权、平台进程沙箱、MCP 通道以及插件均不替换。
    event_jobs, display_jobs = _ManualExecutor(), _ManualExecutor()
    pool = plugin_panels_http.plugin_channel_pool(server)
    server.plugin_event_hub = PluginEventHub(wiring=EventHubWiring(pool=pool, executor=event_jobs))
    server.plugin_display = PluginDisplayService(wiring=DisplayWiring(pool=pool, executor=display_jobs))
    try:
        assert event_points.turn_started(agent, {"id": "ordinary-echo"}, thread_id_of=lambda: "ordinary") is not None
        event_jobs.run_all()
        query = PanelQuery(owner, str(owner.home_dir), "ordinary", {}, (("event-watch", "watch"),))
        server.plugin_display.panels(query)
        display_jobs.run_all()
        panel, = server.plugin_display.panels(query)
        counts = {kind: int(count) for kind, count, _dropped in panel["display"]["rows"]}
        assert counts["turn_started"] == 1 and sum(counts.values()) == 1
    finally:
        plugin_panels_http.close_plugin_channel(server)
