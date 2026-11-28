"""权限目录的公开效果类型必须容纳每个已注册动作的真实效果。"""
import http.client
import json
from contextlib import closing

from agent_py_agent.agent.gateway_parts.business_api_v13 import v13_action_spec, v13_action_specs
from agent_py_agent.agent.plugin_host.business_action_specs import business_action_specs
from agent_py_agent.tests.test_v13_w0_harness import v13_native as v13_native
from agent_py_agent.tests.test_v13_w10_identity import client, success


def test_catalog_covers_registered_effects(tmp_path):
    action = "rbac.permissions.list"
    schema = v13_action_spec(action).result_schema
    effects = schema["$defs"]["V13PermissionEntry"]["properties"]["effect"]["enum"]
    for registry in (business_action_specs(), v13_action_specs()):
        for spec in registry.values():
            assert spec.metadata["effect"] in effects, spec.action

    result = success(client(tmp_path)(action))
    assert next(row["effect"] for row in result["permissions"] if row["permission"] == "sessions.submit") == "dispatch"


def test_permission_catalog_dispatch_over_http(v13_native):
    server, _ = v13_native
    payload = {"action": "rbac.permissions.list", "request_id": "permission-catalog-wire", "params": {}}
    headers = {"Content-Type": "application/json", "X-Gateway-Token": server._local_client_credential}
    with closing(http.client.HTTPConnection(*server.server.server_address[:2], timeout=10)) as client_connection:
        client_connection.request("POST", "/client/business", json.dumps(payload), headers)
        response = client_connection.getresponse()
        data = success((response.status, json.loads(response.read())))
    assert ("sessions.submit", "dispatch") in {(row["permission"], row["effect"]) for row in data["permissions"]}
