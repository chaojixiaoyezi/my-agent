"""在隔离 owner 中验证单条损坏时的进程停止与整批确认。"""

import os
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import replace

import pytest

from agent_py_agent.agent import plugin_disable_tool
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.cancellation import (
    CancelSubagentTaskRequest,
    cleanup_subagent_stops,
    prepare_subagent_stops,
)
from agent_py_agent.agent.tooling.background_process_launch import (
    HostedBackgroundProcess,
    start_background_process,
)
from agent_py_agent.agent.tooling.process_registry import capture_process_birth_token
from agent_py_agent.agent.tooling.process_scope import ProcessAccessScope, ProcessExecutionScope
from agent_py_agent.agent.tooling.process_session_cleanup import stop_process_session
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    process_session_store_root,
)
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    resolve_owner_home,
)
from agent_py_agent.tests import plugin_deactivation_fixtures
from agent_py_agent.tests._managed_process_harness import managed_request
from agent_py_agent.tests.plugin_deactivation_fixtures import activation_component
from agent_py_agent.tests.test_orchestration_cancel_subagents_tool import _create_cancel_tree
from agent_py_agent.tests.test_plugin_deactivation import installed_manager
from agent_py_agent.tests.test_process_activation_scope import shared_record

pytestmark = pytest.mark.sandbox_capability("background_launcher_identity")


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "user-a")],
                ids=["local-main", "feishu-scoped"])
def owner(tmp_path, request):
    return resolve_owner_home(tmp_path / "home", request.param)


def _damage_record(store):
    path = store.record_path("bg-damaged")
    path.write_bytes(b'{"schema":')
    return path


def _check_coverage(error):
    assert error["error_code"] == "PROCESS_SESSION_LIST_INCOMPLETE"
    assert error["coverage"] == "partial"
    assert error["unverified_record_count"] == 1


def _stop_test_process(store, hosted):
    if hosted.process.poll() is None:
        stop_process_session(store, hosted.record, host_process=hosted.process)
    hosted.process.wait(timeout=5)


def test_cancel_freezes_and_stops_healthy_run_resources_with_an_unreadable_sibling(tmp_path, owner):
    agent = SimpleAgent(AgentConfig(
        model_backend="echo", my_agent_home=str(owner.root),
        my_agent_owner_provider=owner.identity.provider,
        my_agent_owner_kind=owner.identity.owner_kind,
        my_agent_owner_id=owner.identity.owner_id,
    ), tmp_path)
    assert agent.home_paths.owner_id == owner.owner_id
    parent, child, _done_child = _create_cancel_tree(agent)
    authority = agent.subagents.runtime_db.agent_run_for_run_id(child.id)
    scope = ProcessExecutionScope(str(owner.home_dir), "thread-a", "task-a", child.id,
                                  authority["current_attempt_id"])
    store = ProcessSessionStore(process_session_store_root(owner.home_dir, owner.home_dir))

    with ExitStack() as stack:
        processes = []
        for index, execution_scope in enumerate((scope, scope, replace(scope, run_id=parent.id))):
            hosted = start_background_process(managed_request(
                tmp_path / f"command-{index}", execution_scope=execution_scope, store_root=store.root,
                access_scope=ProcessAccessScope(owner.owner_id, execution_scope.thread_id, execution_scope.owner_home),
            ), startup_timeout_seconds=8)
            stack.callback(_stop_test_process, store, hosted)
            processes.append(hosted)
        assert all(hosted.process.poll() is None for hosted in processes)
        damaged = _damage_record(store)
        with pytest.raises(ValueError, match="complete stop selection"):
            store.request_stop(scope)
        selected_ids = {hosted.record["session_id"] for hosted in processes[:2]}
        unrelated_id = processes[2].record["session_id"]
        assert all(not store.load(sid).record["stop_requested"] for sid in selected_ids)

        batch = prepare_subagent_stops(agent, [CancelSubagentTaskRequest(child, "停止指定子代理")])
        stop, = batch.stops
        assert batch.unconfirmed and stop.resources.receipt.transaction_id
        assert {row["session_id"] for row in stop.resources.receipt.records} == selected_ids
        assert all(store.load(sid).record["stop_requested"] for sid in selected_ids)

        result = cleanup_subagent_stops(batch)
        stopped, = result["cancelled"]
        assert not result["ok"]
        assert any(row["error_code"] == "BACKGROUND_STOP_UNCONFIRMED" for row in result["failed"])
        assert agent.subagents.load(child.id).status == "CANCELLED"
        resources = stopped["resources"]
        assert not resources["background_confirmed"]
        _check_coverage(resources["background_selection_error"])
        assert {row["session_id"] for row in resources["sessions"] if row["confirmed"]} == selected_ids
        for hosted in processes[:2]:
            hosted.process.wait(timeout=5)
        assert not store.load(unrelated_id).record["stop_requested"]
        assert processes[2].process.poll() is None
        assert damaged.read_bytes() == b'{"schema":'


class _HistoricalActivationHost:
    """构造旧登记中尚未启动子进程的真实 host，保留飞书新启动权限门。"""

    def __init__(self, _config, *, activation):
        self.scope = activation.scope
        self.store = ProcessSessionStore(process_session_store_root(self.scope.owner_home, self.scope.owner_home))

    def start(self):
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                   cwd=self.scope.owner_home, start_new_session=True)
        try:
            record = shared_record("bg-historical-activation", scope=self.scope)
            record.update(cwd=self.scope.owner_home, output_file="",
                          pid=process.pid, pid_birth_token=capture_process_birth_token(process.pid),
                          launcher_pid=os.getpid(), launcher_birth_token=capture_process_birth_token(os.getpid()))
            self.hosted = HostedBackgroundProcess(process, self.store.write(record), self.store.root)
        except BaseException:
            process.kill()
            process.wait(timeout=5)
            raise

    def stop(self):
        _stop_test_process(self.store, self.hosted)


def test_disable_stops_preparation_and_activation_but_keeps_release_pending(tmp_path, owner, monkeypatch):
    ensure_owner_home(owner.root)
    ensure_owner_home(owner.root, owner.identity)
    threads = ConversationStore(owner.home_dir / "conversations", initialize=False).threads
    service = installed_manager(owner.workspace_dir, owner=owner, threads=threads, channel=owner.identity.provider,
                                actor_id=owner.identity.owner_id)
    historical_owner = owner.identity != OwnerIdentity.local_main()
    if historical_owner:
        monkeypatch.setattr(plugin_deactivation_fixtures, "MCPStdioClient", _HistoricalActivationHost)
    observed = []
    deactivate = plugin_disable_tool.deactivate_plugin

    def observe(*args, **kwargs):
        result = deactivate(*args, **kwargs)
        observed.append(result.report)
        return result

    monkeypatch.setattr(plugin_disable_tool, "deactivate_plugin", observe)
    with activation_component(service, tmp_path) as state:
        preparation = state["prepared_process"]
        client = state["client"]
        activation = client.hosted if historical_owner else client.connection().binding.managed.hosted
        store = ProcessSessionStore(preparation.store_root)
        damaged = _damage_record(store)
        expected_ids = {hosted.record["session_id"] for hosted in (preparation, activation)}
        assert all(hosted.process.poll() is None for hosted in (preparation, activation))

        stopped = service.command("/plugins disable sample-peek", revision=service.catalog().revision,
                                  request_id="disable-with-damage")
        assert stopped["state"] == "outcome_unknown" and "cleanup_consumption" not in stopped, stopped
        details, = observed
        assert details["authority_revoked"] and not details["cleanup_confirmed"] and not details["released"]
        assert {error["stage"] for error in details["errors"]} == {"preparation", "activation"}
        for error in details["errors"]:
            _check_coverage(error)
        assert {row["session_id"] for row in details["sessions"] if row["confirmed"]} == expected_ids
        assert {row["kind"] for row in details["sessions"]} == {"preparation", "activation"}
        assert service.installations.snapshot()[0].activation.phase == "revoked"
        assert all(store.load(sid).record["stop_requested"] for sid in expected_ids)
        for hosted in (preparation, activation):
            hosted.process.wait(timeout=5)
        assert damaged.read_bytes() == b'{"schema":'

        damaged.unlink()
        retry = service.command("/plugins disable sample-peek", revision=service.catalog().revision,
                                request_id="disable-after-repair")
        assert retry["state"] == "succeeded" and retry["details"]["released"]
        assert retry["cleanup_consumption"] == {"state": "consumed", "count": 2}
