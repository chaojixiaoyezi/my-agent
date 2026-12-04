"""覆盖插件退出证明的持久化和审批写入失败的公开回执。"""

import errno
import json
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import plugin_runtime
from agent_py_agent.agent.gateway_parts import approval_mode_service, http_handlers
from agent_py_agent.agent.gateway_parts.io import GatewayLockDeadlineExpired
from agent_py_agent.agent.plugin_runtime import PluginMCPClient, PluginResourceUnsettledError
from agent_py_agent.agent.tooling.process_registry import (
    ProcessTerminationReceipt,
    serialize_cleanup_receipt,
)
from agent_py_agent.agent.tooling.process_scope import ProcessActivationScope
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    process_session_store_root,
)
from agent_py_agent.agent.user_space import approval_mode, group_authorization_context
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.tests.test_gateway_model_profiles import Handler


@pytest.fixture
def plugin_resources(tmp_path):
    owner = resolve_owner_home(tmp_path, OwnerIdentity.local_main())
    scope = ProcessActivationScope("local/main", str(owner.home_dir), "sample-peek", "a" * 64)
    store = ProcessSessionStore(process_session_store_root(owner.home_dir, owner.home_dir))
    client = SimpleNamespace(activation_ref=SimpleNamespace(owner=lambda: owner, scope=scope))
    home = scope.owner_home
    record = {
        "schema": "managed_process_session.v3",
        "session_id": "bg-uncertain-activation",
        "access_scope": {"owner_id": scope.owner_id, "conversation_id": "", "owner_home": home},
        "execution_scope": {"owner_home": home, "thread_id": "", "root_task_id": "", "run_id": "", "attempt_id": ""},
        "activation_scope": asdict(scope),
        "completion_target": {},
        "launcher_pid": 40001,
        "launcher_birth_token": "proc:50001",
        "pid": 40002,
        "pid_birth_token": "proc:50002",
        "child_pid": 0,
        "child_pid_birth_token": "",
        "revision": 0,
        "stop_requested": True,
        "handoff_confirmed": False,
        "child_launch_started": False,
        "reserved_at": 1.0,
        "started_at": 2.0,
        "status": "unknown",
        "exit_code": None,
        "finished_at": None,
        "command": "python -m sample_peek",
        "cwd": home,
        "output_file": str(owner.home_dir / "output.log"),
        "host_state_file": str(owner.home_dir / "host.json"),
        "completion_notice_id": "",
        "termination": {"cleanup": {"confirmed": False, "instances": []}},
    }
    return store, client, record


def _observe_plugin_processes(monkeypatch, instance_terminated, *, pid_slot_absent=True):
    def process_group(pid):
        if pid_slot_absent:
            raise ProcessLookupError(errno.ESRCH, "process absent")
        return pid

    def probe_group(pid, signal):
        assert signal == 0
        raise ProcessLookupError(errno.ESRCH, "process group absent")

    monkeypatch.setattr(plugin_runtime, "os", SimpleNamespace(name="posix", getpgid=process_group, killpg=probe_group))
    monkeypatch.setattr(plugin_runtime, "_process_instance_terminated", instance_terminated)


def test_dead_plugin_host_with_recorded_identity_persists_cleanup(plugin_resources, monkeypatch):
    store, client, record = plugin_resources
    original = store.write(record)
    observed = []

    def instance_terminated(pid, birth):
        observed.append((pid, birth))
        return True

    _observe_plugin_processes(monkeypatch, instance_terminated)

    PluginMCPClient.require_settled_previous_resources(client)
    fresh = store.load(record["session_id"]).record
    assert observed == [(record["pid"], record["pid_birth_token"])]
    assert fresh["status"] == "not_started"
    assert fresh["finished_at"] >= original["started_at"]
    assert fresh["termination"]["cleanup"]["confirmed"] is True
    assert fresh["revision"] > original["revision"]

    PluginMCPClient.require_settled_previous_resources(client)
    assert store.load(record["session_id"]).record == fresh


def test_lost_exited_plugin_child_without_cleanup_is_already_settled(plugin_resources, monkeypatch):
    store, client, record = plugin_resources
    lost = store.write({
        **record,
        "session_id": "bg-lost-exited",
        "status": "exited",
        "reason": "lost",
        "stop_requested": False,
        "child_launch_started": True,
        "child_pid": 40003,
        "child_pid_birth_token": "proc:50003",
        "finished_at": 3.0,
        "termination": {},
    })
    _observe_plugin_processes(monkeypatch, lambda pid, birth: pytest.fail("settled lost record was probed"))

    PluginMCPClient.require_settled_previous_resources(client)

    assert store.load(lost["session_id"]).record == lost


@pytest.mark.parametrize(
    ("pid_slot_absent", "birth", "instance_terminated"),
    [
        pytest.param(False, "proc:50002", False, id="live"),
        pytest.param(False, "proc:50002", True, id="reused-pid"),
        pytest.param(True, "unknown", True, id="unverified-birth-token"),
        pytest.param(True, "proc:50002", False, id="identity-probe-inconclusive"),
    ],
)
def test_plugin_with_inconclusive_exit_stays_unsettled(
    plugin_resources, monkeypatch, pid_slot_absent, birth, instance_terminated,
):
    store, client, record = plugin_resources
    original = store.write({**record, "pid_birth_token": birth})
    _observe_plugin_processes(monkeypatch, lambda pid, token: instance_terminated, pid_slot_absent=pid_slot_absent)

    with pytest.raises(PluginResourceUnsettledError):
        PluginMCPClient.require_settled_previous_resources(client)

    assert store.load(record["session_id"]).record == original


def test_dead_plugin_host_with_unidentified_child_stays_unsettled(plugin_resources, monkeypatch):
    store, client, record = plugin_resources
    original = store.write({**record, "child_launch_started": True})
    _observe_plugin_processes(monkeypatch, lambda pid, birth: True)

    with pytest.raises(PluginResourceUnsettledError):
        PluginMCPClient.require_settled_previous_resources(client)

    assert store.load(record["session_id"]).record == original


@pytest.mark.parametrize("tree_proven", [False, True], ids=["no-proof", "confirmed-tree"])
def test_dead_bound_plugin_child_requires_tree_proof(plugin_resources, monkeypatch, tree_proven):
    store, client, record = plugin_resources
    record.update(child_launch_started=True, child_pid=40003, child_pid_birth_token="proc:50003")
    if tree_proven:
        record["termination"].update(serialize_cleanup_receipt(ProcessTerminationReceipt(
            "SIGTERM", True, None, 1, (), tree_observation_complete=True,
        )))
    original = store.write(record)
    _observe_plugin_processes(monkeypatch, lambda pid, birth: True)

    if not tree_proven:
        with pytest.raises(PluginResourceUnsettledError):
            PluginMCPClient.require_settled_previous_resources(client)
        assert store.load(record["session_id"]).record == original
        return

    PluginMCPClient.require_settled_previous_resources(client)
    fresh = store.load(record["session_id"]).record
    assert fresh["status"] == "exited"
    assert fresh["termination"]["cleanup"]["confirmed"] is True


def test_new_unknown_activation_record_blocks_after_old_resource_observation(plugin_resources, monkeypatch):
    store, client, record = plugin_resources
    store.write(record)
    new_record = {**record, "session_id": "bg-new-unsettled", "pid": 40003, "pid_birth_token": "unknown"}
    published = []

    def instance_terminated(pid, birth):
        if not published:
            published.append(store.write(new_record))
        return True

    _observe_plugin_processes(monkeypatch, instance_terminated)

    with pytest.raises(PluginResourceUnsettledError):
        PluginMCPClient.require_settled_previous_resources(client)

    assert published
    assert store.load(new_record["session_id"]).record == published[0]


@pytest.mark.parametrize("complete", [True, False], ids=["complete-tree", "partial-tree"])
def test_plugin_cleanup_requires_complete_prior_tree(plugin_resources, monkeypatch, complete):
    store, client, record = plugin_resources
    descendant = {"pid": 40003, "birth_token": "proc:50003"}
    receipt = serialize_cleanup_receipt(ProcessTerminationReceipt(
        "SIGTERM", False, None, 1, (descendant["pid"],),
        tree_observation_complete=complete, unresolved_instances=(descendant,),
    ))
    record["termination"]["cleanup"]["instances"] = [receipt]
    original = store.write(record)
    observed = []

    def instance_terminated(pid, birth):
        observed.append((pid, birth))
        return True

    _observe_plugin_processes(monkeypatch, instance_terminated)
    if not complete:
        with pytest.raises(PluginResourceUnsettledError):
            PluginMCPClient.require_settled_previous_resources(client)
        assert store.load(record["session_id"]).record == original
        return

    PluginMCPClient.require_settled_previous_resources(client)
    assert (descendant["pid"], descendant["birth_token"]) in observed
    cleanup = store.load(record["session_id"]).record["termination"]["cleanup"]
    assert cleanup["confirmed"] is True
    cleared, = cleanup["instances"]
    assert cleared["confirmed"] is True
    assert cleared["unresolved_pids"] == []


@pytest.fixture
def approval_request(tmp_path, monkeypatch):
    monkeypatch.setattr(http_handlers, "require_trusted_source", lambda handler: False)
    monkeypatch.setattr(http_handlers, "_request_channel", lambda handler: (handler.user, "tui"))
    monkeypatch.setattr(http_handlers, "_request_identity", lambda handler: (handler.user, None))
    identity = OwnerIdentity.local_main()
    monkeypatch.setattr(approval_mode_service, "resolve_gateway_scope_owner", lambda agent, scope: identity)
    base = home_paths(tmp_path)
    owner_home = home_paths_with_owner(base, resolve_owner_home(base.root, identity))
    server = SimpleNamespace(agent=SimpleNamespace(home_paths=base))
    handler = Handler({"operation": "set", "conversation_id": "s", "mode": "auto"})
    return handler, server, owner_home


def test_approval_lock_deadline_reports_unstarted_write(approval_request, monkeypatch):
    handler, server, home = approval_request

    def expired_lock(_home):
        raise GatewayLockDeadlineExpired()

    monkeypatch.setattr(group_authorization_context, "group_policy_write_lock", expired_lock)
    approval_mode_service.handle_client_approval_mode(handler, server)

    status, body = handler.reply
    assert status == 503
    assert body["ok"] is False
    assert body["error_code"] == "GATEWAY_LOCK_BUSY"
    assert body["effect_outcome"] == "not_started"
    assert body["retryable"] is True
    assert body["next_action"].strip()
    assert not home.owner_tool_policy_json.exists()


@pytest.mark.parametrize("committed", [False, True], ids=["before-write", "after-write"])
def test_approval_persistence_error_reconciles_through_read(approval_request, monkeypatch, committed):
    handler, server, home = approval_request
    write = approval_mode.write_json_file_atomic_unlocked

    def fail_write(path, data):
        if committed:
            write(path, data)
        raise OSError(errno.EIO, "private context from policy storage")

    monkeypatch.setattr(approval_mode, "write_json_file_atomic_unlocked", fail_write)
    approval_mode_service.handle_client_approval_mode(handler, server)

    status, body = handler.reply
    assert status == 500
    assert body["ok"] is False
    assert body["error_code"] == "APPROVAL_MODE_PERSISTENCE_FAILED"
    assert body["effect_outcome"] == "unknown"
    assert body["status_path"] == "/client/permissions"
    assert "get" in body["next_action"]
    assert "private context" not in json.dumps(body)
    assert home.owner_tool_policy_json.exists() is committed
    if committed:
        handler.body["operation"] = "get"
        approval_mode_service.handle_client_approval_mode(handler, server)
        read_status, read_body = handler.reply
        assert read_status == 200
        assert read_body["mode"] == "auto"


def test_approval_request_validation_reports_no_write(approval_request):
    handler, server, home = approval_request
    handler.body["mode"] = "unsupported"

    approval_mode_service.handle_client_approval_mode(handler, server)

    status, body = handler.reply
    assert status == 400
    assert body["ok"] is False
    assert body["error_code"] == "APPROVAL_MODE_INVALID_REQUEST"
    assert body["effect_outcome"] == "not_started"
    assert body["next_action"].strip()
    assert not home.owner_tool_policy_json.exists()
