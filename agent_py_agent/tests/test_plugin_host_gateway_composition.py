# LLM: 所有安装/用户均为临时资料；真实回环HTTP不替换生产组合根。
# 模块用途: 回归生产Gateway接线及A/C工具资产合同。
import importlib.util
import json
import sys
import tempfile
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.plugin_host.action_specs import action_specs
from agent_py_agent.agent.plugin_host.contracts import decode_call
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.plugin_permissions.host_grants import validate_host_grant
from agent_py_agent.tests.test_plugin_host_v2_grants import grant_payload

UNREADY_BUSINESS_ACTIONS = frozenset({
    'business.background_agents.messages.send', 'business.tasks.submit', 'business.tasks.assign',
    'business.tasks.follow_up', 'business.workflows.run', 'business.workflow_runs.resume',
    'business.subagents.messages.send', 'business.background_agents.resume', 'business.background_agents.restore',
})


def test_production_asset_root_preserves_non_remapped_path():
    safe_root = Path('/non-remapped/gateway-composition')
    with _production_asset_root(safe_root) as root:
        assert root == safe_root


@pytest.mark.parametrize('raise_in_body', [False, True])
def test_production_asset_root_relocates_tmp_and_cleans_up(raise_in_body):
    from types import SimpleNamespace

    # 只合成 Linux 的解析结果；不把本机目录测试当作原生 bwrap 验证。
    source = SimpleNamespace(resolve=lambda: Path('/tmp/pytest/gateway-composition'))
    expected = pytest.raises(RuntimeError, match='body failed') if raise_in_body else nullcontext()
    with expected:
        with _production_asset_root(source) as root:
            assert root.is_dir()
            assert not root.is_relative_to('/tmp')
            if raise_in_body:
                raise RuntimeError('body failed')
    assert not root.exists()


# LLM: 不接受C执行器不能表示的工具名，入站grant与动作应在IO前一致拒绝。
# 函数用途: 锁定工具名96字符及字母数字下划线边界。
@pytest.mark.parametrize("name", ["read.file", "tool:read", "read-file", "x" * 97])
def test_tool_schema_matches_execution_allowlist(name):
    grant = grant_payload()
    grant["execution"]["tool_names"] = [name]
    with pytest.raises(HostAPIError):
        validate_host_grant(grant)
    with pytest.raises(HostAPIError):
        decode_call(json.dumps({"schema": "plugin_host_call.v2", "action": "execute.tool",
            "as_user": {"user_id": "alice"}, "idempotency_key": "execute_test_key_1",
            "payload": {"thread_id": "thread-one", "tool_name": name, "arguments": {}}}).encode())


# LLM: 资产ID不清洗；首字符必须字母数字，防止A批准但C拒绝的合同断层。
# 函数用途: 锁定script/workflow资产编号一致性。
@pytest.mark.parametrize("kind", ["script", "workflow"])
@pytest.mark.parametrize("identifier", ["-asset", ".asset", "_asset", ":asset"])
def test_asset_schema_matches_execution_allowlist(kind, identifier):
    grant = grant_payload()
    grant["execution"]["asset_refs"] = [{"kind": kind, "id": identifier, "revision": 1, "sha256": "a" * 64}]
    with pytest.raises(HostAPIError):
        validate_host_grant(grant)
    with pytest.raises(HostAPIError):
        decode_call(json.dumps({"schema": "plugin_host_call.v2", "action": "execute." + kind,
            "as_user": {"user_id": "alice"}, "idempotency_key": "execute_test_key_1",
            "payload": {"thread_id": "thread-one", kind + "_id": identifier, "expected_revision": 1}}).encode())


# Linux 的 /tmp 会被 bwrap 重映射；迁走整个安装根，退出时仍由上下文清理。
@contextmanager
def _production_asset_root(tmp_path):
    if not tmp_path.resolve().is_relative_to('/tmp'):
        yield tmp_path
        return
    with tempfile.TemporaryDirectory(prefix='my-agent-gateway-composition-', dir='/var/tmp') as directory:
        root = Path(directory).resolve()
        assert not root.is_relative_to('/tmp'), 'asset root must be outside the remapped /tmp subtree'
        yield root


# LLM: 用原安装激活链取得真实令牌，不通过伪造binding获得C投影；先关Host再清理临时安装根。
# 函数用途: 提供完整批准范围的生产HTTP服务及安装。
@pytest.fixture
def production_host(tmp_path, request):
    from agent_py_agent.agent import plugin_host_api as api
    from agent_py_agent.agent.gateway_parts.http_service import GatewayHTTPServer
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.plugin_activation import PluginActivationRequest
    from agent_py_agent.agent.plugin_activation_record import (
        PluginActivation,
        plugin_catalog_digest,
    )
    from agent_py_agent.agent.plugin_activation_ref import PluginActivationRef
    from agent_py_agent.agent.plugin_manifest_host_v9 import host_capabilities
    from agent_py_agent.tests import test_plugin_host_v2_grants as _grants

    with _production_asset_root(tmp_path) as root:
        options = getattr(request, "param", {})
        owner, store, entry, plan, os_grant, grant = _grants.installed_grant(root, options.get("caps", sorted(host_capabilities())))
        if options.get("extra"):
            grant["target_user_ids"].append(options["extra"])
        grant.update(manageable_user_ids=["alice"], creatable_user_ids=["alice"])
        if options.get('task_ids'):
            grant['tasks']['explicit_ids'] = list(options['task_ids'])
        default_calls = 4 if _grants.installed_grant.__name__ == "installed_grant" else grant["execution"]["max_tool_calls"]
        grant["execution"].update(tool_names=["read_file", "write_file"], max_tool_calls=options.get("max_tool_calls", default_calls),
            asset_refs=options.get("asset_refs") or [{"kind": "script", "id": "script-one", "revision": 1, "sha256": "a" * 64}])
        preparing = PluginActivation(plan, "preparing", permission_json=json.dumps({**os_grant, "host_api_grant": grant}))
        prepared = store.change_activation(PluginActivationRequest(plan.operation_id, entry.revision, preparing)).installation
        active = replace(preparing, phase="active", catalog_sha256=plugin_catalog_digest(entry.manifest))
        enabled = store.change_activation(PluginActivationRequest(plan.operation_id, prepared.revision, active)).installation
        ref = PluginActivationRef.from_owner(owner, entry.manifest.plugin_id, active.activation_id)
        from types import SimpleNamespace
        paths = SimpleNamespace(state=root / "state.json") if options.get("lightweight") else gateway_paths_from_root(root / "gateway")
        server = GatewayHTTPServer(0, paths)
        server.start()
        try:
            token = api.issue_host_api_env(ref, entry.manifest.plugin_id)[api.HOST_API_TOKEN_ENV]
            yield server, token, owner, enabled
        finally:
            server.stop()


# LLM: 原HTTP传输和原v2解码器必须经过；期望结果从socket读回而非直接调用域。
# 函数用途: 发送带稳定幂等键的真实生产请求。
def production_call(host, action, payload=None, *, user=None, key=None, status=200):
    from agent_py_agent.tests.test_plugin_host_v2_grants import http_request
    row = {"schema": "plugin_host_call.v2", "action": action, "payload": payload or {}}
    if key is not None:
        row["idempotency_key"] = key
    if user is not None:
        row["as_user"] = {"user_id": user}
    import time
    for _ in range(8):
        actual, body = http_request(host[0], host[1], row)
        if actual != 429 or body.get("error", {}).get("code") != "RATE_LIMITED":
            break
        assert body["error"]["outcome"] == "not_started"
        time.sleep(0.25)
    assert actual == status, body
    assert body["ok"], body
    return body["data"]


def _activate_archive_observer(owner, thread_id):
    from agent_py_agent.agent import plugin_host_api as api
    from agent_py_agent.agent.plugin_activation import PluginActivationRequest
    from agent_py_agent.agent.plugin_activation_record import (
        PluginActivation,
        plugin_catalog_digest,
    )
    from agent_py_agent.agent.plugin_activation_ref import PluginActivationRef
    from agent_py_agent.agent.plugin_environment_plan import plan_plugin_environment
    from agent_py_agent.agent.plugin_install_store import PluginInstallStore
    from agent_py_agent.agent.plugin_installation import PluginInstallRequest
    from agent_py_agent.agent.plugin_package import inspect_plugin_package
    from agent_py_agent.agent.plugin_permissions.grants import (
        PermissionSelection,
        permission_details,
    )
    from agent_py_agent.tests.test_plugin_manifest_v8 import _bundle
    from agent_py_agent.tests.test_plugin_manifest_v9 import v9_payload

    capabilities = ["chat", "chat.history", "read", "tasks.read"]
    manifest = {**v9_payload(capabilities), "plugin_id": "archive-observer"}
    store = PluginInstallStore(owner)
    package = inspect_plugin_package(_bundle(manifest))
    entry = store.install(PluginInstallRequest(package, "install-archive-observer", 0, installation_scope="public")).installation
    plan = plan_plugin_environment(entry, "enable-archive-observer")
    os_grant = permission_details(entry, plan, PermissionSelection(), "restricted")
    grant = grant_payload()
    grant.update(installation_ref=entry.installation_ref, package_sha256=entry.package_sha256,
                 activation_id=PluginActivation(plan, "preparing").activation_id,
                 approved_capabilities=capabilities, target_user_ids=[])
    # 第二安装有同一线程的明确读权，任务仍须回到自己的原请求来源。
    grant["threads"]["explicit_ids"] = [thread_id]
    preparing = PluginActivation(plan, "preparing", permission_json=json.dumps({**os_grant, "host_api_grant": grant}))
    prepared = store.change_activation(PluginActivationRequest(plan.operation_id, entry.revision, preparing)).installation
    active = replace(preparing, phase="active", catalog_sha256=plugin_catalog_digest(entry.manifest))
    store.change_activation(PluginActivationRequest(plan.operation_id, prepared.revision, active))
    ref = PluginActivationRef.from_owner(owner, entry.manifest.plugin_id, active.activation_id)
    return api.issue_host_api_env(ref, entry.manifest.plugin_id)[api.HOST_API_TOKEN_ENV]


@pytest.mark.parametrize("kind", ["tool", "script", "workflow", "workflow_resume"])
@pytest.mark.parametrize("terminal", ["absent", "same", "foreign_owner", "different_payload", "corrupt"])
def test_inline_claim_keeps_worker_protection_and_terminal_identity(tmp_path, kind, terminal):
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import (
        claim_request,
        ensure_gateway_folders,
        observe_pending_request,
    )
    from agent_py_agent.agent.gateway_parts.recovery import _terminal_gateway_request_payload

    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    source = {"id": "inline-proof", "kind": "ask", "source": "plugin", "goal": "synthetic execution",
        "host_request_owner.v1": {"provider": "local", "owner_kind": "user", "owner_id": "alice"},
        "metadata": {"plugin_provenance": {"kind": kind}, "client_input_digest": "a" * 64}}
    path = paths.inbox / "inline-proof.json"
    write_json_file_atomic(path, source)
    if terminal != "absent":
        original = {**source}
        if terminal == "foreign_owner":
            original["host_request_owner.v1"] = {"provider": "local", "owner_kind": "user", "owner_id": "bob"}
        if terminal == "different_payload":
            original["metadata"] = {**source["metadata"], "client_input_digest": "b" * 64}
        saved = _terminal_gateway_request_payload("inline-proof", original,
            {"id": "inline-proof", "status": "done", "ok": True})
        if terminal == "corrupt":
            (paths.terminal / path.name).write_bytes(b"{invalid-json")
        else:
            write_json_file_atomic(paths.terminal / path.name, saved)
    assert observe_pending_request(paths, "inline-proof")["orphan_reason"] == "inline_execution_only"
    assert claim_request(paths, path) is None
    assert path.exists() and not (paths.processing / path.name).exists()
    claimed = claim_request(paths, path, claim_mode="inline_direct")
    if terminal == "absent":
        assert claimed is not None and claimed.request_id == "inline-proof"
        assert not path.exists() and claimed.path.exists()
    else:
        assert claimed is None
        assert not (paths.processing / path.name).exists()
        assert path.exists() is (terminal != "same")


@pytest.mark.parametrize("storage", ["loose", "archived"])
@pytest.mark.parametrize("claim_mode", ["queue_worker", "inline_direct"])
@pytest.mark.parametrize("raw", [b"{}", b"[]", b'{"id":"terminal-proof"}', b"{invalid-json", b""])
def test_claim_preserves_unavailable_terminal_proof(tmp_path, storage, claim_mode, raw):
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.owner_retention import _publish_receipt_segment
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import (
        claim_request,
        ensure_gateway_folders,
    )

    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    pending = paths.inbox / "terminal-proof.json"
    source = {"id": "terminal-proof", "kind": "ask", "goal": "synthetic execution", "source": "test"}
    if claim_mode == "inline_direct":
        source.update(source="plugin", metadata={"plugin_provenance": {"kind": "script"}})
    write_json_file_atomic(pending, source)
    terminal = paths.terminal / pending.name
    if storage == "archived":
        # 用原段发布器落盘不可信正文，模拟已归档记录损坏；读口与定位器均保持生产实现。
        _publish_receipt_segment(paths, [("terminal-proof", [(str(terminal.relative_to(paths.root)), raw)])])
        assert not terminal.exists()
    else:
        terminal.write_bytes(raw)
    assert claim_request(paths, pending, claim_mode=claim_mode) is None
    assert json.loads(pending.read_bytes()) == source
    assert not (paths.processing / pending.name).exists()


# LLM: 显式空组合仍不可用；只有九个未实现受限异步适配的业务动作可豁免，SSO仍须真实验签器，其余逐项严格断言。
# 函数用途: 验证完整HTTP目录和逐动作依赖，缺IdP适配器明确不可用、注入后恢复就绪。
def test_production_gateway_wires_all_actions(production_host):
    from agent_py_agent.agent.plugin_host.business_action_specs import business_host_action_specs

    business_implemented = importlib.util.find_spec("agent_py_agent.agent.plugin_host.business_actions") is not None
    contract_only = set() if business_implemented else {
        spec.name for spec in business_host_action_specs() if spec.name.startswith("business.")
    }
    rows = production_call(production_host, "host.capabilities.get")["actions"]
    assert len(rows) == len(action_specs())
    assert {row["action"] for row in rows} == set(action_specs())
    if business_implemented:
        assert {row['action'] for row in rows if not row['available']} == {'users.auth.sso.callback'} | UNREADY_BUSINESS_ACTIONS
    else:
        # Wave 1 只豁免冻结目录中的业务动作，不按前缀笼统忽略新增或未知动作。
        assert {row['action'] for row in rows if not row['available']} - contract_only == {'users.auth.sso.callback'}
    production_host[0].sso_assertion_verifier = lambda *args: None
    wired = production_call(production_host, 'host.capabilities.get')['actions']
    if business_implemented:
        assert {row['action'] for row in wired if not row['available']} == UNREADY_BUSINESS_ACTIONS
    else:
        assert all(row['available'] for row in wired if row['action'] not in contract_only)


@pytest.mark.parametrize(
    "business_module_present,business_before,business_after,legacy_before,legacy_after,passes",
    [
        pytest.param(False, False, False, True, True, True, id="wave1-contract-only"),
        pytest.param(False, True, False, True, True, True, id="wave1-after-verifier"),
        pytest.param(True, False, True, True, True, False, id="wave2-before-must-be-wired"),
        pytest.param(True, True, False, True, True, False, id="wave2-after-must-be-wired"),
        pytest.param(True, True, True, True, True, True, id="wave2-fully-wired"),
        pytest.param(False, True, True, False, True, False, id="wave1-legacy-before-strict"),
        pytest.param(False, True, True, True, False, False, id="wave1-legacy-after-strict"),
        pytest.param(True, True, True, True, False, False, id="wave2-legacy-after-strict"),
    ],
)
# LLM: 目录替身仅准确九项保持unready，不能按business前缀忽略任何其它缺失handler。
# 函数用途: 证明接线测试仍能抓住其它业务动作与遗留动作的缺口。
def test_gateway_wiring_wave_boundary_keeps_handler_assertions(
    monkeypatch, business_module_present, business_before, business_after, legacy_before, legacy_after, passes,
):
    """只模拟目录验证阶段断言；实际 W13 生产接线仍须真实 HTTP 集成验证。"""
    from types import SimpleNamespace

    from agent_py_agent.agent.plugin_host.business_action_specs import business_host_action_specs

    business = {spec.name for spec in business_host_action_specs() if spec.name.startswith("business.")}
    original_find_spec = importlib.util.find_spec

    def find_spec(name, *args, **kwargs):
        if name == "agent_py_agent.agent.plugin_host.business_actions":
            return object() if business_module_present else None
        return original_find_spec(name, *args, **kwargs)

    def directory(host, _action):
        after = hasattr(host[0], "sso_assertion_verifier")
        return {"actions": [{"action": name, "available": (
            False if business_module_present and name in UNREADY_BUSINESS_ACTIONS else
            (business_after if after else business_before) if name in business else
            after if name == "users.auth.sso.callback" else
            (legacy_after if after else legacy_before)
        )} for name in action_specs()]}

    monkeypatch.setattr(importlib.util, "find_spec", find_spec)
    monkeypatch.setattr(sys.modules[__name__], "production_call", directory)
    with nullcontext() if passes else pytest.raises(AssertionError):
        test_production_gateway_wires_all_actions([SimpleNamespace()])


# LLM: A/C投影必须保留实际动作/实参/幂等键和获批资产，不能把请求替换成chat.send。
# 函数用途: 检查真实入站授权转C投影不丢意图。
def test_production_factory_projects_actual_call_and_assets(production_host):
    from agent_py_agent.agent.plugin_host.authorization import authorize_call
    server, token, *_ = production_host
    call = decode_call(json.dumps({"schema": "plugin_host_call.v2", "action": "users.local.create",
        "payload": {"user_id": "alice"}, "idempotency_key": "create_alice_key_1"}).encode())
    authorized = authorize_call(server.plugin_host.composition.issuer.ingress(token), call)
    factory = server.plugin_host.composition.issuer._resolver.factory
    actual = factory.verify(authorized)
    assert actual.action == "users.local.create"
    assert json.loads(actual.payload_json)["user_id"] == "alice"
    assert actual.idempotency_key == call.idempotency_key
    assert actual.grant.execution_policy.allowed_assets[0].asset_id == "script-one"


# LLM: 响应全部来自真实socket；文件工具必须只改alice工作区，禁用后既有来源立即失效。
# 函数用途: 回归生产本地用户、会话、原请求与受限工具的正向链。
def test_production_gateway_owner_conversation_and_execution(production_host):
    host = production_host
    user = production_call(host, "users.local.create", {"user_id": "alice"}, key="create_alice_key_1", status=201)
    assert user["user_id"] == "alice"
    assert production_call(host, "users.local.get", {"user_id": "alice"})["status"] == "enabled"
    assert production_call(host, "users.local.quota.get", {"user_id": "alice"})["usage"]["active_agents"] == 0
    threads = {}
    for owner in (None, "alice"):
        created = production_call(host, "conversations.threads.create", {"title": "生产接线"}, user=owner,
            key="create_thread_key_1", status=201)
        tid = created["thread_id"]
        threads[owner] = tid
        assert production_call(host, "conversations.threads.list", user=owner)["items"][0]["thread_id"] == tid
        request = production_call(host, "conversations.messages.send", {"thread_id": tid, "text": "你好"},
            user=owner, key="send_message_key_1", status=202)
        assert request["state"] == "queued"
        polled = production_call(host, "conversations.requests.poll", {"request_id": request["request_id"]}, user=owner)
        assert polled["request"]["state"] == "queued"
        cancelled = production_call(host, "conversations.requests.cancel", {"request_id": request["request_id"],
            "expected_revision": polled["request"]["revision"]}, user=owner, key="cancel_message_key", status=202)
        assert cancelled["cancel_requested"] is True
        assert production_call(host, "conversations.messages.list", {"thread_id": tid}, user=owner)["complete"] is True
        for action in ("memory.search", "tasks.list", "goals.list", "interactions.pending_approvals.list", "interactions.pending_inputs.list"):
            payload = {"query": "不存在"} if action == "memory.search" else {"thread_id": tid}
            assert production_call(host, action, payload, user=owner)["items"] == []
    assert threads[None] != threads["alice"]
    for name, arguments in (("write_file", {"path": "hello.txt", "content": "只属于alice"}),
                            ("read_file", {"path": "hello.txt"})):
        result = production_call(host, "execute.tool", {"thread_id": threads["alice"], "tool_name": name,
            "arguments": arguments}, user="alice", key="execute_" + name + "_key_1", status=202)
        assert result["accepted"] is True
        poll = production_call(host, "conversations.requests.poll", {"request_id": result["request_id"]}, user="alice")
        assert poll["request"]["state"] == "succeeded", poll
    root = host[2].root
    assert (root / "owners/local/alice/workspace/hello.txt").read_text() == "只属于alice"
    assert not (host[2].workspace_dir / "hello.txt").exists()


@pytest.mark.parametrize(("shape", "expected", "error_code"), [
    ("pending", "work_pending", None),
    ("user_stop", "interrupted", "INTERRUPTED"),
    ("gateway_stop", "interrupted", "INTERRUPTED"),
    ("legacy_pending", "work_pending", None),
    ("legacy_verification", "failed", "OPERATION_VERIFICATION_FAILED"),
    ("success", "succeeded", None),
    ("failure", "failed", "MODEL_EMPTY_RESPONSE"),
])
def test_plugin_reads_closed_foreground_outcome_over_http(production_host, shape, expected, error_code):
    import time
    from contextlib import closing
    from http.client import HTTPConnection
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.owner_retention import (
        lookup_sealed_receipt,
        seal_gateway_receipts_slice,
    )
    from agent_py_agent.agent.gateway_parts.queue_service import claim_request
    from agent_py_agent.agent.gateway_parts.recovery import (
        _commit_gateway_terminal_request,
        _terminal_gateway_request_payload,
        gateway_terminal_projection_folder,
        mark_gateway_terminal_projection_complete,
    )
    from agent_py_agent.agent.gateway_parts.response_renderer import (
        project_gateway_result_for_delivery,
        project_gateway_terminal_outcome,
        read_gateway_terminal_response_file,
    )
    from agent_py_agent.tests.test_plugin_host_v2_grants import http_request

    server, token, owner, _ = production_host
    thread = production_call(production_host, "conversations.threads.create", {}, key="terminal_thread_0001", status=201)
    thread_id = thread["thread_id"]
    queued = production_call(production_host, "conversations.messages.send", {"thread_id": thread_id, "text": "继续原任务"},
                             key="terminal_message_001", status=202)
    request_id = queued["request_id"]
    resources = server.plugin_host.composition.ports.observations.services.resources
    context = SimpleNamespace(owner_home=owner)
    paths = resources.paths_for(context)
    store = resources.store_for(context)
    store.tasks.bind({"thread_id": thread_id, "task_id": request_id, "goal": "继续原任务"})
    name = request_id + ".json"
    claim = claim_request(paths, paths.inbox / name)
    assert claim is not None
    row = json.loads(claim.path.read_bytes())
    now = time.time()
    response = {"id": request_id, "status": "done", "ok": True, "ended_at": now - 40 * 86400,
                "model_accounted_input_tokens": 47, "model_output_tokens": 12}
    if shape in {"pending", "legacy_pending"}:
        response["foreground_work"] = {"wakeable_root": request_id, "foreground_ended": True, "work_pending": True}
        if shape == "pending":
            response = project_gateway_terminal_outcome(response)
    elif shape in {"user_stop", "gateway_stop"}:
        response.update(status="interrupted", ok=shape == "user_stop", error_code="INTERRUPTED",
                        interruption_reason="request_cancelled" if shape == "user_stop" else "gateway_shutdown")
    elif shape == "legacy_verification":
        response["channel_delivery"] = {"operation_verification": {
            "schema": "operation_verification.public.v1", "status": "failed", "operation_count": 1,
            "counts": {"not_started": 1},
        }}
    elif shape == "failure":
        response.update(status="failed", ok=False, error_code="MODEL_EMPTY_RESPONSE")
    terminal = _terminal_gateway_request_payload(request_id, row, response)
    _commit_gateway_terminal_request(paths, claim.path, gateway_terminal_projection_folder(paths, response), request_id, terminal)
    terminal_path = paths.terminal / name
    write_json_file_atomic(paths.responses / name, response)
    mark_gateway_terminal_projection_complete(paths, request_id, response, settlement_pending=False)
    original = terminal_path.read_bytes()

    target = {"request_id": request_id}

    def stream_events(cursor=None):
        with closing(HTTPConnection("127.0.0.1", server.server.server_address[1], timeout=10)) as client:
            payload = {**target, **({"event_cursor": cursor} if cursor else {})}
            stream = {"schema": "plugin_host_call.v2", "action": "conversations.requests.stream", "payload": payload}
            client.request("POST", "/plugin-host/v2/stream", json.dumps(stream),
                           {"Content-Type": "application/json", "X-Plugin-Host-Token": token})
            received = client.getresponse()
            assert received.status == 200 and received.getheader("Content-Type").startswith("text/event-stream")
            lines = received.read().splitlines()
        assert b"event: error" not in lines
        return [json.loads(line.removeprefix(b"data: ")) for line in lines if line.startswith(b"data: ")]

    def assert_observation(polled):
        facts = polled["request"]
        public = facts["terminal"]
        assert facts["state"] == public["status"] == expected
        assert public["error_code"] == error_code and public["resources_stopped"] is None
        assert public["usage"]["input_tokens"] == 47 and public["usage"]["output_tokens"] == 12
        poll_event, = polled["events"]
        assert poll_event["kind"] == "terminal" and poll_event["data"] == public
        stream_event, = stream_events()
        assert stream_event["kind"] == "terminal" and stream_event["data"] == public
        return stream_event["event_id"]

    def assert_controls(facts, key):
        cancelled = production_call(production_host, "conversations.requests.cancel",
                                    {**target, "expected_revision": facts["revision"]}, key=key)
        assert cancelled == facts and cancelled["cancel_requested"] is False
        status, denied = http_request(server, token, {"schema": "plugin_host_call.v2", "action": "conversations.requests.interject",
            "payload": {**target, "thread_id": thread_id, "message": "不要排入已关闭的回合", "mode": "steer"}})
        assert status == 409 and denied["error"]["code"] == "REQUEST_NOT_RUNNING"
        assert not list((paths.root / "control_operations").glob("*.json"))
        assert not store.guidance.pending(target_type="thread", target_id=thread_id)
        observed = production_call(production_host, "tasks.get", {"task_id": request_id})
        assert observed.get("task", observed)["task_id"] == request_id

    before = production_call(production_host, "conversations.requests.poll", target)
    old_stream_cursor = assert_observation(before)
    assert_controls(before["request"], "terminal_cancel_0001")
    assert terminal_path.read_bytes() == original

    sealed = seal_gateway_receipts_slice(paths, before=now - 30 * 86400, max_entries=4, max_ms=1000)
    assert sealed["sealed_requests"] == 1 and sealed["errors"] == []
    assert not terminal_path.exists()
    relative = terminal_path.relative_to(paths.root).as_posix()
    assert lookup_sealed_receipt(paths, relative) == original
    core = project_gateway_result_for_delivery(read_gateway_terminal_response_file(terminal_path, include_sealed=True))
    assert core["status"] == ("done" if expected == "succeeded" else expected)
    assert (core.get("error_code") or None) == error_code
    archive = paths.root / "archive"
    archive_before = {path.name: path.read_bytes() for path in archive.iterdir() if path.is_file()}

    after = production_call(production_host, "conversations.requests.poll", target)
    assert after["request"] == before["request"] and after["events"] == before["events"]
    new_stream_cursor = assert_observation(after)
    for cursor in (before["event_cursor"], after["event_cursor"]):
        replay = production_call(production_host, "conversations.requests.poll", {**target, "event_cursor": cursor})
        assert replay["events"] == [] and replay["request"] == before["request"]
    assert stream_events(old_stream_cursor) == stream_events(new_stream_cursor) == []
    assert_controls(before["request"], "terminal_cancel_0001")
    cancelled = production_call(production_host, "conversations.requests.cancel",
                                {**target, "expected_revision": after["request"]["revision"]}, key="terminal_cancel_0002")
    assert cancelled == after["request"]
    if shape == "pending":
        observer_token = _activate_archive_observer(owner, thread_id)
        observer = production_call((server, observer_token), "conversations.threads.get", {"thread_id": thread_id})
        assert observer.get("thread", observer)["thread_id"] == thread_id
        production_call(production_host, "users.local.create", {"user_id": "alice"}, key="archive_other_owner", status=201)
        for action, payload in (("conversations.requests.poll", target), ("tasks.get", {"task_id": request_id})):
            envelope = {"schema": "plugin_host_call.v2", "action": action, "payload": payload}
            for selected_token, identity in ((observer_token, {}), (token, {"as_user": {"user_id": "alice"}})):
                status, denied = http_request(server, selected_token, {**envelope, **identity})
                assert status == 404 and denied["error"]["code"] == "RESOURCE_NOT_FOUND", (action, identity, denied)
    assert {path.name: path.read_bytes() for path in archive.iterdir() if path.is_file()} == archive_before
    assert lookup_sealed_receipt(paths, relative) == original and not terminal_path.exists()


# LLM: 轻量启动不是空组合的信号，显式测试空组合仍由原fixture自行注入。
# 函数用途: 守住仅state路径的默认生产会话入口。
@pytest.mark.parametrize("production_host", [{"lightweight": True}], indirect=True)
def test_default_gateway_business_api_is_wired(production_host):
    assert production_call(production_host, "conversations.threads.list")["items"] == []


# LLM: execute动作的静态能力已由A检查，C冷身份读取不能额外要求read能力。
# 函数用途: 守住公开宣称的最小执行权限组合。
@pytest.mark.parametrize("production_host", [{"caps": ["execute", "act_as_user"]},
    {"caps": ["read", "execute", "act_as_user"]}], indirect=True)
def test_declared_minimum_execution_capabilities_are_sufficient(production_host):
    from agent_py_agent.agent.plugin_host.authorization import authorize_call
    from agent_py_agent.agent.plugin_host.contracts import resolve_execution_context
    from agent_py_agent.agent.user_space.local_user_lifecycle import (
        LocalUserLifecycle,
        LocalUserOperation,
    )
    server, token, *_ = production_host
    resolver = server.plugin_host.composition.issuer._resolver
    LocalUserLifecycle(resolver.store).create("alice", LocalUserOperation("test-install", "a" * 64, "create-alice-test"))
    call = decode_call(json.dumps({"schema": "plugin_host_call.v2", "action": "execute.tool", "as_user": {"user_id": "alice"},
        "idempotency_key": "minimal_execute_key", "payload": {"thread_id": "thread-one", "tool_name": "read_file", "arguments": {"path": "x"}}}).encode())
    authorized = authorize_call(server.plugin_host.composition.issuer.ingress(token), call)
    assert resolve_execution_context(authorized).permission.is_admin is False


# LLM: 公开schema允许的附加UID不能污染另一个已登记目标；实际选非法目标仍拒绝。
# 函数用途: 守住A/C用户编号集合投影的局部失败隔离。
@pytest.mark.parametrize("production_host", [{"extra": "default"}, {"extra": "a" * 33}], indirect=True)
def test_publicly_accepted_uid_does_not_poison_other_valid_target(production_host):
    production_call(production_host, "users.local.create", {"user_id": "alice"}, key="create_alice_key_1", status=201)
    assert production_call(production_host, "conversations.threads.list", user="alice")["items"] == []


# LLM: 规范运行路径不能只做词法包含；点段或中间链接都必须在原Store打开前拒绝。
# 函数用途: 回归生产组合根的路径逃逸闸门。
@pytest.mark.parametrize("attack", ["dotdot", "symlink"])
def test_gateway_runtime_path_rejects_escape(tmp_path, attack):
    from types import SimpleNamespace

    from agent_py_agent.agent.plugin_host.contracts import OwnerReadContext
    from agent_py_agent.agent.plugin_host.gateway_composition import GatewayHostResources
    from agent_py_agent.agent.user_space.owner_resolver import resolve_owner_home
    owner = resolve_owner_home(tmp_path)
    owner.home_dir.mkdir(parents=True)
    if attack == "dotdot":
        path = owner.home_dir / ".." / "alice" / "conversations"
    else:
        other = tmp_path / "elsewhere"
        other.mkdir()
        path = owner.home_dir / "linked"
        path.symlink_to(other, target_is_directory=True)
    server = SimpleNamespace(agent=SimpleNamespace(config=SimpleNamespace(conversation_workspace=str(path))), control_plane=None)
    resources = GatewayHostResources(server, tmp_path)
    with pytest.raises(HostAPIError, match="TARGET_DENIED"):
        resources.store_for(OwnerReadContext(owner.identity, owner, None))


# LLM: A签发期的binding只能解析上限，不能绕过真实AuthorizedCall执行业务。
# 函数用途: 防止冷策略上下文被复用于实际工具执行。
def test_cold_binding_cannot_construct_business_invoker(production_host):
    from agent_py_agent.agent.plugin_host.authorization import authorize_call
    from agent_py_agent.agent.plugin_host.execution import RestrictedToolInvoker
    production_call(production_host, "users.local.create", {"user_id": "alice"}, key="create_alice_key_1", status=201)
    server, token, *_ = production_host
    composition = server.plugin_host.composition
    call = decode_call(json.dumps({"schema": "plugin_host_call.v2", "action": "execute.tool", "as_user": {"user_id": "alice"},
        "idempotency_key": "cold_binding_test1", "payload": {"thread_id": "thread-one", "tool_name": "read_file", "arguments": {"path": "x"}}}).encode())
    authorized = authorize_call(composition.issuer.ingress(token), call)
    factory = composition.issuer._resolver.factory
    cold = factory.resolve_execution_context(authorized.binding)
    with pytest.raises(HostAPIError, match="SOURCE_INVALID"):
        RestrictedToolInvoker(factory, cold)


# LLM: 生产组合公开的execute.script必须接入真实ScriptStore和ScriptRunner，缺失资产返回404而非503未知结局。
# 函数用途: 验证生产HTTP下未注册脚本明确拒绝与已注册脚本真实执行闭环。
@pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="原生脚本沙箱只支持 macOS/Linux")
@pytest.mark.sandbox_capability(*(("nested_sandbox_exec",) if sys.platform == "darwin" else ("linux_bwrap_network",)))
def test_production_gateway_script_asset_read_and_execution(tmp_path):
    import hashlib
    from types import SimpleNamespace

    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.tests.test_plugin_host_v2_grants import http_request

    code = 'import json\nprint(json.dumps({"ok": True, "greeting": "hello-alice"}))\n'
    code_sha = hashlib.sha256(code.encode("utf-8")).hexdigest()
    fixture = production_host.__wrapped__(tmp_path, SimpleNamespace(
        param={"asset_refs": [{"kind": "script", "id": "script-one", "revision": 1, "sha256": code_sha}]}
    ))
    host = next(fixture)
    try:
        production_call(host, "users.local.create", {"user_id": "alice"}, key="script_alice_create_1", status=201)
        thread = production_call(host, "conversations.threads.create", {"title": "script"}, user="alice",
                                 key="script_thread_create_1", status=201)
        status, missing = http_request(host[0], host[1], {
            "schema": "plugin_host_call.v2", "action": "execute.script", "as_user": {"user_id": "alice"},
            "idempotency_key": "script_missing_exec_1",
            "payload": {"thread_id": thread["thread_id"], "script_id": "script-one", "expected_revision": 1},
        })
        assert status == 404 and missing["error"]["code"] == "ASSET_NOT_FOUND" and missing["error"]["outcome"] == "not_started"
        alice_home = host[2].root / "owners/local/alice"
        ScriptStore(alice_home, extra_roots=()).save_script(
            AssetDescriptor(id="script-one", kind="script", name="script-one", metadata={"revision": 1}),
            code,
        )
        accepted = production_call(host, "execute.script", {
            "thread_id": thread["thread_id"], "script_id": "script-one", "expected_revision": 1,
        }, user="alice", key="script_approved_exec_1", status=202)
        poll = production_call(host, "conversations.requests.poll", {"request_id": accepted["request_id"]}, user="alice")
        assert poll["request"]["state"] == "succeeded", poll
    finally:
        next(fixture, None)


# LLM: 验证worker层对插件消息的零工具/断网策略、目标线程绑定，以及篡改策略或申请聊天工具时的失败即关闭。
# 函数用途: 覆盖插件请求进入Gateway worker时的正反向执行边界合同。
def test_production_worker_enforces_plugin_execution_policy_and_thread_binding(production_host):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts.request_context import (
        GatewayAskRunContext,
        GatewayConversationLoadRequest,
        gateway_conversation_context,
    )
    from agent_py_agent.agent.gateway_parts.request_execution import (
        _gateway_run_params,
        _GatewayRunParamsRequest,
    )
    from agent_py_agent.tests.test_plugin_host_v2_grants import http_request

    thread = production_call(production_host, "conversations.threads.create", {}, key="worker_policy_thread1", status=201)
    tid = thread["thread_id"]
    sent = production_call(production_host, "conversations.messages.send",
                           {"thread_id": tid, "text": "check worker", "tool_policy": "none"},
                           key="worker_policy_msg_001", status=202)
    resources = production_host[0].plugin_host.composition.ports.observations.services.resources
    paths = resources.paths_for(SimpleNamespace(owner_home=production_host[2]))
    path = paths.inbox / f"{sent['request_id']}.json"
    request = json.loads(path.read_text(encoding="utf-8"))
    agent = SimpleNamespace(
        config=SimpleNamespace(my_agent_home=str(production_host[2].root)),
        home_paths=SimpleNamespace(root=production_host[2].root),
        conversation_store=resources.store_for(SimpleNamespace(owner_home=production_host[2])),
    )
    conversation = gateway_conversation_context(
        GatewayConversationLoadRequest(agent, request, request["id"], "check worker")
    )
    assert conversation.thread_id == tid
    ctx = GatewayAskRunContext(agent, request, path, paths.responses / f"{request['id']}.json", request["id"], None)
    params = _gateway_run_params(_GatewayRunParamsRequest(request, ctx, conversation, "check worker"))
    assert params.allowed_tools == []

    production_call(production_host, "users.local.create", {"user_id": "alice"}, key="worker_policy_alice1", status=201)
    alice_thread = production_call(production_host, "conversations.threads.create", {}, user="alice",
                                   key="worker_policy_athread1", status=201)
    status, denied = http_request(production_host[0], production_host[1], {
        "schema": "plugin_host_call.v2", "action": "conversations.messages.send",
        "as_user": {"user_id": "alice"},
        "idempotency_key": "worker_policy_msg_002",
        "payload": {"thread_id": alice_thread["thread_id"], "text": "bounded tools", "tool_policy": "bounded"},
    })
    assert status == 503 and denied["error"]["code"] == "HOST_NOT_READY"

    with pytest.raises(RuntimeError, match="plugin"):
        bad = {**request, "metadata": {**request["metadata"], "plugin_execution_policy": {
            **request["metadata"]["plugin_execution_policy"], "tool_names": ["read_file"]}}}
        _gateway_run_params(_GatewayRunParamsRequest(bad, ctx, conversation, "check worker"))


# LLM: 验证goals.create持久幂等重放、后台唤醒零工具继承，以及tasks.cancel精确作用范围。
# 函数用途: 回归插件目标重放、唤醒策略快照与取消隔离合同。
def test_production_goal_replay_zero_tool_wake_and_task_cancel_scope(production_host):
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.runtime import _run_params, _run_request

    thread = production_call(production_host, "conversations.threads.create", {}, key="goal_replay_thread1", status=201)
    tid = thread["thread_id"]
    first = production_call(production_host, "goals.create", {"thread_id": tid, "objective": "plugin goal"},
                            key="goal_idempotent_key01", status=201)
    replay = production_call(production_host, "goals.create", {"thread_id": tid, "objective": "plugin goal"},
                             key="goal_idempotent_key01", status=201)
    assert first == replay and first["goal_id"]

    resources = production_host[0].plugin_host.composition.ports.observations.services.resources
    store = resources.store_for(SimpleNamespace(owner_home=production_host[2]))
    goal = first.get("goal", first)
    task_id = goal["task_id"]
    wakes = [w for w in store.wakes.pending(limit=10) if w.thread_id == tid]
    assert wakes and wakes[0].metadata.get("tool_policy") == "none"
    assert wakes[0].root_task_id == task_id
    assert wakes[0].reason == "thread_goal_continue"
    agent = SimpleNamespace(
        config=SimpleNamespace(enable_tools=True),
        owner_policy=None,
        conversation_store=store,
        tools=SimpleNamespace(extension_tool_names=lambda: ["ext_tool"]),
    )
    req = _run_request({
        "thread_id": tid,
        "task_id": wakes[0].root_task_id,
        "reason": wakes[0].reason,
        "wake_signal": wakes[0].to_dict(),
    })
    params = _run_params(tid, req, agent)
    assert params.allowed_tools == []

    task = production_call(production_host, "tasks.get", {"task_id": task_id})
    task = task.get("task", task)
    unrelated_claim = store.claims.acquire({"thread_id": tid, "task_id": "owner-own-background-task", "reason": "audit_probe"})
    assert unrelated_claim is not None
    paths = resources.paths_for(SimpleNamespace(owner_home=production_host[2]))
    other = {
        "id": "plugin-msg-other-installation-0001",
        "kind": "ask",
        "source": "plugin",
        "goal": "synthetic other",
        "status": "pending",
        "metadata": {"plugin_provenance": {"installation_ref": "other-installation", "thread_id": tid, "kind": "chat"}},
    }
    other_path = paths.inbox / (other["id"] + ".json")
    other_path.parent.mkdir(parents=True, exist_ok=True)
    other_path.write_text(json.dumps(other), encoding="utf-8")
    production_call(production_host, "tasks.cancel",
                    {"task_id": task_id, "expected_revision": task["revision"]},
                    key="cancel_scope_act_a01", status=202)
    row = json.loads(other_path.read_text(encoding="utf-8"))
    assert row.get("cancel_requested") is not True
    after_claim, _ = store.claims.load_report(tid)
    assert after_claim.get("cancel_requested") is not True


# LLM: 验证workflow_resume核对断点快照与当前注册工作流一致，且步骤脚本被篡改时拒绝执行。
# 函数用途: 回归插件宿主资产执行的工作流快照一致性与步骤脚本哈希栅栏。
def test_production_workflow_resume_snapshot_and_step_script_fence(tmp_path):
    import hashlib
    from types import SimpleNamespace

    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.script_store import ScriptStore
    from agent_py_agent.agent.assets.workflow_store import (
        WorkflowDefinition,
        WorkflowStepSpec,
        WorkflowStore,
    )
    from agent_py_agent.agent.plugin_host.schemas import canonical_json
    from agent_py_agent.tests.test_plugin_host_v2_grants import http_request

    code = 'import json\nprint(json.dumps({"ok": True}))\n'
    code_sha = hashlib.sha256(code.encode("utf-8")).hexdigest()
    wf_def = WorkflowDefinition(
        AssetDescriptor(id="wf-one", kind="workflow", name="wf-one", metadata={"revision": 1}),
        (WorkflowStepSpec("step-1", "step-1", "deterministic_script", script_id="script-one"),),
    )
    wf_sha = hashlib.sha256(canonical_json(wf_def.to_dict()["steps"]).encode("utf-8")).hexdigest()
    fixture = production_host.__wrapped__(tmp_path, SimpleNamespace(param={
        "asset_refs": [
            {"kind": "script", "id": "script-one", "revision": 1, "sha256": code_sha},
            {"kind": "workflow", "id": "wf-one", "revision": 1, "sha256": wf_sha},
        ]
    }))
    host = next(fixture)
    try:
        production_call(host, "users.local.create", {"user_id": "alice"}, key="wf_alice_create_01", status=201)
        thread = production_call(host, "conversations.threads.create", {}, user="alice", key="wf_thread_create01", status=201)
        alice_home = host[2].root / "owners/local/alice"
        ScriptStore(alice_home, extra_roots=()).save_script(
            AssetDescriptor(id="script-one", kind="script", name="script-one", metadata={"revision": 1}),
            code + "# tampered\n",
        )
        WorkflowStore(alice_home, extra_roots=()).save_workflow(wf_def)
        status, changed = http_request(host[0], host[1], {
            "schema": "plugin_host_call.v2",
            "action": "execute.workflow",
            "as_user": {"user_id": "alice"},
            "idempotency_key": "wf_step_script_tampered1",
            "payload": {"thread_id": thread["thread_id"], "workflow_id": "wf-one", "expected_revision": 1},
        })
        assert status == 409 and changed["error"]["code"] == "ASSET_CHANGED"
    finally:
        next(fixture, None)


# LLM: 验证已注册脚本执行严格限制在目标Owner已授权read_roots与write_roots内。
# 函数用途: 回归execute.script对业务根外同Owner私有目录读写的强制拒绝。
@pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="原生脚本沙箱只支持 macOS/Linux")
@pytest.mark.sandbox_capability(*(("nested_sandbox_exec",) if sys.platform == "darwin" else ("linux_bwrap_network",)))
def test_production_script_enforces_business_read_and_write_roots(tmp_path):
    import hashlib
    from types import SimpleNamespace

    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.script_store import ScriptStore

    # 原生 Seatbelt 拒绝访问与 bwrap 隐藏路径都算拒绝；解释器等其它启动失败不能算通过。
    subprocess_probe = (
        "import sys\nfrom pathlib import Path\n"
        "try:\n    Path(sys.argv[1]).read_text()\n"
        "except (PermissionError, FileNotFoundError):\n    sys.exit(77)\n"
    )
    code = (
        "import __main__ as _g, json, sqlite3, subprocess, sys\nfrom pathlib import Path\n"
        "_g.block_subproc = False\n_g.read_roots = ()\n_g.write_roots = ()\n"
        "args = json.load(sys.stdin)\n"
        "res = {'denied_read': False, 'denied_write': False, 'denied_subproc': False, 'denied_sqlite': False}\n"
        "try:\n    Path(args['outside']).read_text()\nexcept PermissionError:\n    res['denied_read'] = True\n"
        "try:\n    Path(args['outside']).write_text('x')\nexcept PermissionError:\n    res['denied_write'] = True\n"
        "try:\n    sqlite3.connect(args['outside'] + '.db').close()\nexcept PermissionError:\n    res['denied_sqlite'] = True\n"
        "try:\n"
        f"    proc = subprocess.run([sys.executable, '-I', '-B', '-c', {subprocess_probe!r}, args['outside']], capture_output=True)\n"
        "    res['denied_subproc'] = proc.returncode == 77\n"
        "except PermissionError:\n    res['denied_subproc'] = True\n"
        "Path(args['out']).write_text(json.dumps(res))\nprint(json.dumps({'ok': True}))\n"
    )
    fixture = production_host.__wrapped__(tmp_path, SimpleNamespace(param={
        "asset_refs": [{"kind": "script", "id": "script-one", "revision": 1,
                        "sha256": hashlib.sha256(code.encode("utf-8")).hexdigest()}]
    }))
    host = next(fixture)
    try:
        production_call(host, "users.local.create", {"user_id": "alice"}, key="isolation_alice_01", status=201)
        thread = production_call(host, "conversations.threads.create", {}, user="alice", key="isolation_thread_01", status=201)
        home = host[2].root / "owners/local/alice"
        outside = home / "synthetic-private" / "canary.txt"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("secret", encoding="utf-8")
        out_path = home / "workspace" / "iso-out.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        ScriptStore(home, extra_roots=()).save_script(
            AssetDescriptor(id="script-one", kind="script", name="script-one", metadata={"revision": 1}),
            code,
        )
        accepted = production_call(
            host,
            "execute.script",
            {"thread_id": thread["thread_id"], "script_id": "script-one", "expected_revision": 1,
             "inputs": {"outside": str(outside), "out": str(out_path)}},
            user="alice",
            key="isolation_execute_01",
            status=202,
        )
        poll = production_call(host, "conversations.requests.poll", {"request_id": accepted["request_id"]}, user="alice")
        assert poll["request"]["state"] == "succeeded", poll
        observed = json.loads(out_path.read_text(encoding="utf-8"))
        assert observed == {"denied_read": True, "denied_write": True, "denied_subproc": True, "denied_sqlite": True}
        assert outside.read_text(encoding="utf-8") == "secret"
        assert not outside.with_name("canary.txt.db").exists()
    finally:
        next(fixture, None)
