import base64
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import plugin_host_api
from agent_py_agent.agent.artifacts.registry import ArtifactRegistration, register_artifact
from agent_py_agent.agent.conversation.host_actor import HostChannelActor
from agent_py_agent.agent.plugin_activation import PluginActivationRequest
from agent_py_agent.agent.plugin_activation_record import PluginActivation, plugin_catalog_digest
from agent_py_agent.agent.plugin_activation_ref import PluginActivationRef
from agent_py_agent.agent.plugin_host import artifacts
from agent_py_agent.agent.plugin_host.contracts import decode_call
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.plugin_host.gateway_composition import build_gateway_host_composition
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.test_plugin_host_v2_grants import installed_grant


@pytest.fixture(params=["local/main", "feishu"])
def artifact_host(request, tmp_path):
    installer, installs, entry, plan, os_grant, grant = installed_grant(tmp_path, ["artifacts.read", "chat", "read"])
    caller = OwnerIdentity.provider_user("feishu", "ou_artifact_owner") if request.param == "feishu" else None
    home = ensure_owner_home(tmp_path, caller or installer.identity)
    server = SimpleNamespace(agent=SimpleNamespace(config=SimpleNamespace(my_agent_home=str(tmp_path))))
    composition = build_gateway_host_composition(server, None)
    observations = composition.ports.observations
    store = observations.services.resources.store_for(SimpleNamespace(owner_home=home))
    thread = store.threads.create(owner_id=home.owner_id, owner_home=str(home.home_dir))
    peer = store.threads.create(owner_id=home.owner_id, owner_home=str(home.home_dir))
    hidden = store.threads.create(owner_id=home.owner_id, owner_home=str(home.home_dir))
    grant["threads"] = {"explicit_ids": [thread.thread_id, peer.thread_id], "created_by_installation": False}
    grant["tasks"]["explicit_ids"] = ["task-explicit", "task-hidden"]
    preparing = PluginActivation(plan, "preparing", permission_json=json.dumps({**os_grant, "host_api_grant": grant}))
    prepared = installs.change_activation(PluginActivationRequest(plan.operation_id, entry.revision, preparing)).installation
    active = replace(preparing, phase="active", catalog_sha256=plugin_catalog_digest(entry.manifest))
    installs.change_activation(PluginActivationRequest(plan.operation_id, prepared.revision, active))
    ref = PluginActivationRef.from_owner(installer, entry.manifest.plugin_id, active.activation_id)
    plugin_host_api.set_host_api_base("http://127.0.0.1:18429")
    try:
        token = plugin_host_api.issue_host_api_env(ref, entry.manifest.plugin_id)[plugin_host_api.HOST_API_TOKEN_ENV]
        source = composition.issuer.ingress(token, caller_owner=caller)

        def call(action, payload):
            decoded = decode_call(json.dumps({"schema": "plugin_host_call.v2", "action": f"workspace.artifacts.{action}",
                                              "payload": payload}).encode())
            return observations.call(composition.issuer.authorize(source, decoded)).data

        def submit(key):
            decoded = decode_call(json.dumps({"schema": "plugin_host_call.v2", "action": "conversations.messages.send",
                                              "idempotency_key": key,
                                              "payload": {"thread_id": thread.thread_id, "text": "制品回归"}}).encode())
            result = composition.ports.conversation.call(composition.issuer.authorize(source, decoded))
            return result.data["request_id"]

        def register(task_id, *, installation_ref=None, task_thread=thread):
            root = home.tasks_dir / "2026-12-04" / task_id
            path = root / "report.bin"
            path.parent.mkdir(parents=True)
            path.write_bytes(task_id.encode())
            actor = HostChannelActor(home.owner_id, task_thread.thread_id, task_id, "feishu", "oc_artifacts",
                                     caller.owner_id) if caller else None
            store.tasks.bind({"thread_id": task_thread.thread_id, "task_id": task_id, "task_path": str(root)},
                             host_channel_actor=actor)
            if installation_ref:
                store.goals.create({"thread_id": task_thread.thread_id, "task_id": task_id, "objective": "制品回归",
                                    "metadata": {"plugin_origin": {"installation_ref": installation_ref}}})
            return register_artifact(ArtifactRegistration(root, path, task_id=task_id, artifact_id=f"artifact-{task_id}"))

        yield SimpleNamespace(call=call, register=register, submit=submit, installation_ref=entry.installation_ref,
                              issuer=composition.issuer, hidden=hidden, peer=peer)
    finally:
        composition.close()
        plugin_host_api.set_host_api_base(None)


def test_registered_artifacts_preserve_installation_and_explicit_task_authority(artifact_host):
    call, register = artifact_host.call, artifact_host.register
    created = register("task-created", installation_ref=artifact_host.installation_ref)
    queued = register(artifact_host.submit("artifact-request-proof-1"))
    explicit = register("task-explicit")
    hidden = register("task-hidden", task_thread=artifact_host.hidden)
    foreign = register("task-foreign", installation_ref="f" * 64, task_thread=artifact_host.peer)
    wrong_thread = register(artifact_host.submit("artifact-request-proof-2"), task_thread=artifact_host.peer)

    for record in (created, queued, explicit):
        page = call("list", {"task_id": record.task_id})
        assert [item["artifact_ref"] for item in page["items"]] == [record.artifact_id]
        assert call("get", {"artifact_ref": record.artifact_id})["task_id"] == record.task_id
        body = call("read", {"artifact_ref": record.artifact_id, "expected_sha256": record.sha256})
        assert base64.b64decode(body["data_base64"]) == record.task_id.encode()

    for record in (hidden, foreign, wrong_thread):
        for action, payload in (
            ("list", {"task_id": record.task_id}),
            ("get", {"artifact_ref": record.artifact_id}),
            ("read", {"artifact_ref": record.artifact_id, "expected_sha256": record.sha256}),
        ):
            with pytest.raises(HostAPIError) as caught:
                call(action, payload)
            assert (caught.value.status, caught.value.code) == (404, "RESOURCE_NOT_FOUND")


def test_registered_artifact_rechecks_authorization_after_read(artifact_host, monkeypatch):
    record = artifact_host.register("task-created", installation_ref=artifact_host.installation_ref)
    read_artifact = artifacts._read_artifact

    def read_then_revoke(*args):
        data = read_artifact(*args)
        artifact_host.issuer.close()
        return data

    monkeypatch.setattr(artifacts, "_read_artifact", read_then_revoke)
    with pytest.raises(HostAPIError) as caught:
        artifact_host.call("read", {"artifact_ref": record.artifact_id, "expected_sha256": record.sha256})
    assert (caught.value.status, caught.value.code) == (401, "PLUGIN_TOKEN_INVALID")
