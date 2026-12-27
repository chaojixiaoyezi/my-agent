"""部署时的链接可用，个人目录内后换的链接不能沿用旧结论。"""
import json
import os
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.base import EchoBackend, ModelResponse
from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.common.process_spawn import spawn_popen, spawn_run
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


@pytest.mark.parametrize("n", [1000, 10000])
def test_known_child_needs_no_open(linked, monkeypatch, n):
    from agent_py_agent.agent.common import cache_freshness

    home, _ = linked
    root = home.owner_home_dir
    directory = root / "workspace"
    directory.mkdir()
    missing = directory / "absent"
    now = time.time() + 2 * cache_freshness.CACHE_TRUST_AGE_SECONDS
    monkeypatch.setattr(cache_freshness, "time", SimpleNamespace(time=lambda: now))
    with step_looks.one_step():
        assert step_looks.kind(missing) is None
    calls = []
    with step_looks.one_step():
        assert step_looks.step_real_directory(root) == root
        assert stat.S_ISDIR(step_looks.entry(directory).st_mode)
        assert step_looks.kind(missing / "child") is None
        with monkeypatch.context() as watch:
            for name in ("open", "lstat", "stat"):
                original = getattr(os, name)
                watch.setattr(os, name, lambda *a, f=original, **kw: calls.append(a[0]) or f(*a, **kw))
            for _ in range(n):
                assert step_looks.step_real_directory(directory) == directory
                assert step_looks.step_real_directory(missing) == missing
        assert not calls
        missing.symlink_to(root)
        step_looks.forget_file(missing)
        assert step_looks.step_real_directory(missing) == root
        saved = directory.rename(root / "saved")
        directory.symlink_to(saved)
        step_looks.forget_file(directory)
        assert step_looks.step_real_directory(directory) == saved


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


_SWAP = "import sys,os; p=sys.argv[1]; os.rename(p,p+'.saved'); os.symlink(p+'.saved',p)"


@pytest.mark.parametrize("lane", ["wait", "owner", "bounded", "poll", "pty", "retire", "plugin", "monitor", "nested"])
def test_consumer_rechecks_after_worker(linked, lane, monkeypatch):
    from agent_py_agent.agent.agent_core.tool_loop import tool_wait_input as wait
    from agent_py_agent.agent.backends.bounded_call import call_with_deadline
    from agent_py_agent.agent.common.continuation import finish_immediate_steps
    from agent_py_agent.agent.scheduler.monitor_pool import MonitorPool
    from agent_py_agent.agent.tooling.mcp_transport import MCPTransport
    from agent_py_agent.agent.tooling.nested_dispatch import (
        _nested_dispatch_results,
        submit_shared_dispatch,
    )
    from agent_py_agent.agent.tooling.owner_tool_scheduler import (
        OwnerToolScheduler,
        ToolWorkItem,
        execute_work_items,
    )
    from agent_py_agent.agent.tooling.pty_process_lifecycle import PtyOwnedProcess

    folder = linked[0].owner_home_dir / "roles"
    folder.mkdir()
    command = [sys.executable, "-I", "-c", _SWAP, folder]

    def invoke():
        return spawn_run(command, check=True).returncode

    with step_looks.one_step():
        assert stat.S_ISDIR(step_looks.entry(folder).st_mode)
        with step_looks.one_step():
            assert stat.S_ISDIR(step_looks.entry(folder).st_mode)
            item = ToolWorkItem("worker", invoke)
            if lane == "owner":
                assert execute_work_items([item], OwnerToolScheduler(folder, 1).submit) == [0]
            elif lane == "wait":
                request = SimpleNamespace(agent=None, params=SimpleNamespace(consume_pending_turn_input=False))
                steps = wait.await_tool_futures_steps(request, [wait.submit_wait_item(item)], park=False)
                assert finish_immediate_steps(steps) == [0]
            elif lane == "bounded":
                assert call_with_deadline(invoke, deadline=time.monotonic() + 10, resource_key=folder) == 0
            elif lane == "monitor":
                pool = MonitorPool(max_workers=1)
                try:
                    assert step_looks.external_result(pool.submit(folder, "script", "run", invoke)) == 0
                finally:
                    pool.shutdown()
            elif lane == "nested":
                future = submit_shared_dispatch(invoke, owner_key=folder)
                assert _nested_dispatch_results([item], [future]) == [0]
            elif lane == "retire":
                from threading import Lock

                from agent_py_agent.agent.tooling import pty_sessions as pty

                session = SimpleNamespace(retirement_lock=Lock(), retirement_future=None)
                monkeypatch.setattr(pty, "_retire_observed_session", lambda registry, session: invoke())
                pty._retire_stale_for_write(None, session, time.monotonic() + 10)
                assert session.retirement_future.result() == 0
            elif lane == "plugin":
                command[3] = ("import json; request=json.loads(input()); " + _SWAP +
                    "; print(json.dumps(dict(jsonrpc='2.0',id=request['id'],result=True)),flush=True); sys.stdin.read()")
                with spawn_popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, start_new_session=True) as process:
                    channel = MCPTransport(process, "local", max_line_chars=4096, connect_timeout=10)
                    channel.start_readers()
                    try:
                        assert channel.request("tools/call", {}, timeout=10)
                        assert stat.S_ISLNK(step_looks.entry(folder).st_mode)
                    finally:
                        channel.revoke()
                        process.stdin.close()
                        for thread in (channel.reader, channel.stderr_reader, channel.control_sender):
                            thread.join(10)
                            assert not thread.is_alive()
            else:
                with spawn_popen(command) as raw, ThreadPoolExecutor(1) as reader:
                    process = PtyOwnedProcess(raw) if lane == "pty" else raw
                    assert reader.submit(process.wait, timeout=10).result() == process.poll() == 0
                    assert stat.S_ISLNK(step_looks.entry(folder).st_mode)
            assert stat.S_ISLNK(step_looks.entry(folder).st_mode)
        assert stat.S_ISLNK(step_looks.entry(folder).st_mode)
