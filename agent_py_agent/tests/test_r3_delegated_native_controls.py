"""四条原生控制的真实 HTTP 受托边界，网络和数据均限于临时宿主。"""

import pytest

from agent_py_agent.agent.gateway_parts import (
    approval_mode_service,
    http_handlers,
    model_profile_service,
    plugin_command_service,
)
from agent_py_agent.tests.test_gateway_delegated_scope_contract import (
    READ_ONLY,
    _error,
    _gateway,
    _post,
)


@pytest.mark.parametrize(("scope", "status", "error_code"), (
    (READ_ONLY, 403, "DELEGATED_SCOPE_DENIED"),
    ({"mode": "unsupported"}, 400, "DELEGATED_SCOPE_INVALID"),
))
def test_native_write_refused_before_domain_or_stream(tmp_path, monkeypatch, scope, status, error_code):
    called = []

    def unexpected(*args, **kwargs):
        called.append(True)
        raise AssertionError("受托请求已越过执行边界")

    with _gateway(tmp_path, monkeypatch) as (server, agent, _):
        # 守住原领域写和流式审批两个边界；即便拒绝回归也不会执行测试安装或创建审批。
        for module, method in (
            (approval_mode_service, "execute_approval_mode_operation"),
            (http_handlers, "execute_gateway_client_memory"),
            (model_profile_service, "_scoped_model_host"),
            (plugin_command_service, "_management"),
            (plugin_command_service, "_interactive_command"),
        ):
            monkeypatch.setattr(module, method, unexpected)
        install = {"operation": "command", "command": "/plugins install fixture.whl",
                   "plugin_request_id": "delegated-test-install"}
        for endpoint, operation in (
            ("permissions", {"operation": "set", "mode": "ask"}),
            ("memory", {"operation": "remember", "content": "temporary fixture"}),
            ("models", {"operation": "select", "profile_id": "default"}),
            ("plugins", install), ("plugins", {**install, "interactive": True}),
            ("plugins", {**install, "stream": True}),
        ):
            code, result = _post(server, agent, f"/client/{endpoint}", {
                "conversation_id": "c-1", "delegated_scope": scope, **operation,
            })
            assert code == status and _error(result)[0] == error_code, (endpoint, result)
            assert _error(result)[1] == "not_started"
        assert called == []


def test_native_delegated_reads_return_owner_data_after_ordinary_edit(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch) as (server, agent, _):
        def request(endpoint, operation, *, delegated=True, **params):
            body = {"conversation_id": "c-1", "operation": operation, **params}
            if delegated:
                body["delegated_scope"] = READ_ONLY
            status, result = _post(server, agent, f"/client/{endpoint}", body)
            assert status == 200 and result["ok"], (endpoint, result)
            return result

        assert request("permissions", "set", mode="ask", delegated=False)["mode"] == "ask"
        assert request("permissions", "get")["mode"] == "ask"

        entry = request("memory", "remember", content="temporary orchard fixture", delegated=False)["records"][0]
        for operation, params in (("recent", {}), ("search", {"query": "orchard"})):
            records = request("memory", operation, **params)["records"]
            assert entry["entry_id"] in {row["entry_id"] for row in records}

        assert isinstance(request("models", "list")["profiles"], list)
        catalog = request("plugins", "catalog")["catalog"]
        for command in ("/plugins list", "/plugins"):
            result = request("plugins", "command", command=command, catalog_revision=catalog["revision"])
            assert result["catalog"]["revision"] == catalog["revision"] and result["message"]


def test_native_scope_error_precedes_invalid_operation_and_command(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch) as (server, agent, _):
        for endpoint, body, domain_status, domain_code in (
            ("permissions", {"operation": "unsupported"}, 400, "APPROVAL_MODE_INVALID_REQUEST"),
            ("memory", {"operation": "unsupported"}, 200, "UNSUPPORTED_OPERATION"),
            ("models", {"operation": "unsupported"}, 400, None),
            ("plugins", {"operation": "command", "command": "invalid"}, 400, "INVALID_COMMAND_ARGUMENTS"),
        ):
            path = f"/client/{endpoint}"
            status, result = _post(server, agent, path, {**body, "delegated_scope": {"mode": "unsupported"}})
            assert (status, *_error(result)) == (400, "DELEGATED_SCOPE_INVALID", "not_started"), (endpoint, result)
            status, result = _post(server, agent, path, body)
            assert status == domain_status and result["ok"] is False, (endpoint, result)
            assert _error(result)[0] == domain_code
            if endpoint == "permissions":
                assert _error(result)[1] == "not_started"
            if domain_code is None:
                assert result["message"]

        # 只读委托本身有效，插件命令的语法错误仍由插件域报告。
        status, result = _post(server, agent, "/client/plugins", {
            "operation": "command", "command": "invalid", "delegated_scope": READ_ONLY,
        })
        assert (status, *_error(result)) == (400, "INVALID_COMMAND_ARGUMENTS", "not_started")
