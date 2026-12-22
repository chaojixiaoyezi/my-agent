"""通过真实 HTTP 往返复现 Gateway 控制面故障窗口。"""
import errno
import json
from http.client import HTTPConnection
from pathlib import Path

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import request_worker, stop_convergence
from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import (
    GatewayJsonReadReport,
    read_json_file,
    read_json_file_report,
    write_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    resolve_owner_home_location,
)
from agent_py_agent.tests.test_stop_convergence_state_machine import short_idle_stop_wait


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    short_idle_stop_wait(monkeypatch)
    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=True,
                                   owner_agent_pool_max_agents=1), tmp_path)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        yield agent, paths, server
    finally:
        server.stop()


def _post(gateway, channel, route, body, *, user=None, conversation="wave-session"):
    agent, _, server = gateway
    user = user or ("local-agent" if channel == "local" else "wave-user")
    headers = {"Content-Type": "application/json", "X-User-Id": user, "X-Channel": channel,
               "X-Conversation-Id": conversation, **GatewayClientCredentials(agent.home_paths.root).headers()}
    connection = HTTPConnection("127.0.0.1", server.server.server_address[1], timeout=10)
    try:
        connection.request("POST", route, json.dumps({"conversation_id": conversation, **body}), headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def _control(gateway, channel, command, message_id, **scope):
    return _post(gateway, channel, "/control",
                 {"command": command, "metadata": {"message_id": message_id}}, **scope)


def _ask(gateway, channel, message_id, **scope):
    code, reply = _post(gateway, channel, "/ask", {
        "goal": message_id, "delivery_intent": "queue", "metadata": {"message_id": message_id},
    }, **scope)
    assert code == 202, reply
    return gateway[1].inbox / f"{reply['request_id']}.json"



@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_worker_retries_the_exact_received_owner_claim(gateway, channel, monkeypatch):
    agent, paths, _ = gateway
    pending = _ask(gateway, channel, "worker-retry")
    claim = claim_request(paths, pending)
    assert claim is not None
    owner = OwnerIdentity.local_main() if channel == "local" else OwnerIdentity.provider_user("feishu", "wave-user")
    owner_home = resolve_owner_home_location(agent.home_paths.root, owner).owner_home_dir
    calls = []
    reads = []

    def read(path, **kwargs):
        if path == claim.path and kwargs.get("context") == "gateway.worker.request.read":
            reads.append(path)
            if len(reads) == 1:
                return GatewayJsonReadReport({}, {"reason": "transient read"}, transient=True)
        return read_json_file_report(path, **kwargs)

    def execute(context, _paths, _timing, expected):
        calls.append((context.agent.home_paths.owner_home_dir, expected))
        return True

    monkeypatch.setattr(request_worker, "read_json_file_report", read)
    monkeypatch.setattr(request_worker, "_execute_claimed_gateway_request", execute)
    assert request_worker._process_claimed_gateway_request_path(agent, paths, claim.path, "worker", claim=claim)
    assert len(reads) == 2
    assert calls == [(owner_home, (claim.execution_attempt_id, claim.lease_epoch))]
    assert not (paths.terminal / claim.path.name).exists()


@pytest.mark.parametrize("channel", ["local", "feishu"])
@pytest.mark.parametrize("original", ["queued", "settled", "empty", "legacy_unfrozen"])
def test_first_durable_stop_write_cannot_reselect_targets(gateway, monkeypatch, channel, original):
    paths = gateway[1]
    first = _ask(gateway, channel, "original-turn") if original in {"queued", "settled"} else None
    first_claim = claim_request(paths, first) if original == "settled" else None
    if original == "settled":
        assert first_claim is not None
    written = []
    writer = operations._write_control_operation_json

    def write_then_crash(path, payload):
        writer(path, payload)
        if payload.get("command_kind") == "stop" and not written:
            written.append(path)
            raise OSError(errno.EIO, "stopped after first durable receipt")

    route, body = "/client/turn-stop", {"message_id": "first-stop"}
    with monkeypatch.context() as fault:
        fault.setattr(operations, "_write_control_operation_json", write_then_crash)
        code, response = _post(gateway, channel, route, body)
        assert code == 500, response
    receipt_path, = written
    prepared = read_json_file(receipt_path)
    assert prepared["state"] == ("prepared" if first is not None else "executing")
    if original == "legacy_unfrozen":
        prepared["state"] = "prepared"
        prepared.pop("stop_manifest", None)
        write_json_file_atomic(receipt_path, prepared)

    if first_claim is not None:
        request_worker._finish_claimed_gateway_request(
            paths, first_claim.path, first_claim.request_id,
            {"id": first_claim.request_id, "status": "done", "ok": True, "response": "原回合已完成"},
            expected_execution_attempt_id=first_claim.execution_attempt_id,
            expected_lease_epoch=first_claim.lease_epoch,
        )
        assert not first_claim.path.exists()
        assert read_json_file(paths.terminal / first_claim.path.name)["terminal_response"]["status"] == "done"
    successor = _ask(gateway, channel, "successor-turn")
    if original == "settled":
        successor_claim = claim_request(paths, successor)
        assert successor_claim is not None
        successor = successor_claim.path
    before = successor.read_bytes()
    monkeypatch.setattr(stop_convergence, "_INDEXES", {})
    code, replay = _post(gateway, channel, route, body)
    assert replay["operation_id"] == prepared["operation_id"], replay
    assert successor.read_bytes() == before
    assert not (paths.terminal / successor.name).exists()
    if original == "legacy_unfrozen":
        assert replay["control_state"] == "physical_exit_unconfirmed", replay
    else:
        manifest = prepared["stop_manifest"]
        assert manifest["complete"] is True
        assert manifest["stop_requests"] == ([] if first is None else [first.stem])
        if original != "settled":
            assert code == 200 and replay["control_state"] == "completed", replay
        if original == "queued":
            assert not first.exists()
            terminal = read_json_file(paths.terminal / first.name)
            assert terminal["terminal_response"]["status"] == "cancelled"


def test_scoped_feishu_new_retries_same_message_after_pool_capacity_returns(gateway):
    agent, paths, _ = gateway
    pool = request_worker._owner_pool(agent)
    blocker = OwnerIdentity.provider_user("feishu", "other-owner")
    target = OwnerIdentity.provider_user("feishu", "wave-user")

    with pool.acquire_pinned(blocker):
        code, rejected = _control(gateway, "feishu", "/new", "retry-new")
        assert code == 503, rejected
        assert rejected["error_code"] == "OWNER_POOL_CAPACITY_EXCEEDED", rejected
        assert rejected["effect_outcome"] == "not_started" and rejected["retryable"] is True
        assert rejected["control_state"] == "prepared"
        assert "operation_id" not in rejected
        assert "status_path" not in rejected
        operation_id, _ = operations.gateway_control_operation_identity(
            GatewayControlScope(
                user_id="wave-user",
                channel="feishu",
                conversation_id="wave-session",
                metadata={"message_id": "retry-new"},
            ),
            "/new",
        )
        receipt_path = operations.gateway_control_operation_path(paths, operation_id)
        assert read_json_file(receipt_path)["state"] == "prepared"
        assert pool.peek(target) is None

    code, accepted = _control(gateway, "feishu", "/new", "retry-new")
    assert code == 200 and accepted["ok"] and accepted["operation_id"] == operation_id, accepted
    store = pool.peek(target).conversation_store
    binding = {"channel": "feishu", "channel_conversation_id": "wave-session", "channel_user_id": "wave-user"}
    current = store.threads.resolve(**binding)
    assert current is not None
    assert pool.pinned_count == 0
    assert _control(gateway, "feishu", "/new", "retry-new") == (code, accepted)
    assert store.threads.resolve(**binding).thread_id == current.thread_id
    assert read_json_file(receipt_path)["state"] == "completed"


def _queue_for_thread(gateway, channel, thread_id, message_id):
    path = _ask(gateway, channel, message_id)
    payload = read_json_file(path)
    payload["conversation_thread_id"] = thread_id
    write_json_file_atomic(path, payload)
    return path


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_plain_control_stop_redrives_the_original_thread_after_new(gateway, monkeypatch, channel):
    agent, paths, _ = gateway
    user = "local-agent" if channel == "local" else "wave-user"
    owner = (request_worker._owner_pool(agent).get(OwnerIdentity.provider_user("feishu", user))
             if channel == "feishu" else agent)
    home = owner.home_paths
    threads = owner.conversation_store.threads
    binding = {"channel": channel, "channel_conversation_id": "wave-session", "channel_user_id": user}
    original_thread = threads.get_or_create({
        **binding, "canonical_user_id": user, "owner_id": home.owner_id, "owner_home": str(home.owner_home_dir),
    })
    original = _queue_for_thread(gateway, channel, original_thread.thread_id, "plain-stop-original")
    recorded = []
    write = operations._write_control_operation_json

    def crash_after_first_stop_receipt(path, payload):
        write(path, payload)
        if payload["command_kind"] == "stop" and not recorded:
            recorded.append(path)
            raise OSError(errno.EIO, "interrupted after durable ordinary stop receipt")

    with monkeypatch.context() as fault:
        fault.setattr(operations, "_write_control_operation_json", crash_after_first_stop_receipt)
        code, result = _control(gateway, channel, "/stop", "plain-stop")
        assert code == 503, result
    receipt_path, = recorded
    receipt = read_json_file(receipt_path)
    assert receipt["state"] == "prepared"
    assert receipt["stop_manifest"]["thread_ids"] == [original_thread.thread_id]
    assert receipt["stop_manifest"]["stop_requests"] == [original.stem]
    assert original.exists() and not read_json_file(original).get("cancel_requested")

    code, result = _control(gateway, channel, "/new", "plain-stop-publish-successor")
    assert code == 200 and result["ok"], result
    next_thread = threads.resolve(**binding)
    assert next_thread.thread_id != original_thread.thread_id
    successor = _queue_for_thread(gateway, channel, next_thread.thread_id, "plain-stop-successor")
    before = successor.read_bytes()
    monkeypatch.setattr(stop_convergence, "_INDEXES", {})

    code, result = _control(gateway, channel, "/stop", "plain-stop")
    assert code == 200 and result["ok"] and result["operation_id"] == receipt["operation_id"], result
    assert not original.exists()
    terminal = read_json_file(paths.terminal / original.name)
    assert terminal["terminal_response"]["status"] == "cancelled"
    assert successor.read_bytes() == before and not (paths.terminal / successor.name).exists()
    assert threads.resolve(**binding).thread_id == next_thread.thread_id


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_targeted_stop_stops_search_at_first_verified_thread(gateway, channel):
    agent, paths, _ = gateway
    owner_agent = (request_worker._owner_pool(agent).get(OwnerIdentity.provider_user("feishu", "wave-user"))
                   if channel == "feishu" else agent)
    threads = owner_agent.conversation_store.threads
    user = "local-agent" if channel == "local" else "wave-user"
    info = {"channel": channel, "channel_conversation_id": "wave-session", "channel_user_id": user}
    home = owner_agent.home_paths
    first = threads.get_or_create({**info, "canonical_user_id": user, "owner_id": home.owner_id,
                                   "owner_home": str(home.owner_home_dir)})
    code, result = _control(gateway, channel, "/new", "publish-middle")
    assert code == 200 and result["ok"], result
    middle = threads.resolve(**info)
    middle_queue = _queue_for_thread(gateway, channel, middle.thread_id, "middle-turn")
    code, result = _control(gateway, channel, "/new", "publish-current")
    assert code == 200 and result["ok"], result
    current = threads.resolve(**info)
    assert len({first.thread_id, middle.thread_id, current.thread_id}) == 3
    current_queue = _queue_for_thread(gateway, channel, current.thread_id, "current-turn")

    first_path = threads.storage.thread_path(first.thread_id)
    first_path.write_bytes(b'{"invalid":')
    assert threads.load_report(first.thread_id)[1] is not None
    for target, target_queue in ((current, current_queue), (middle, middle_queue)):
        code, result = _post(gateway, channel, "/client/turn-stop",
                             {"message_id": f"stop-{target.thread_id}", "thread_id": target.thread_id})
        assert code == 200 and result["ok"], result
        assert result["target_thread_ids"] == [target.thread_id]
        assert result["queued_cancelled"] == 1 and not target_queue.exists()
        terminal = read_json_file(paths.terminal / target_queue.name)
        assert terminal["terminal_response"]["status"] == "cancelled"
        if target is current:
            assert middle_queue.exists() and not read_json_file(middle_queue).get("cancel_requested")
    code, result = _post(gateway, channel, "/client/turn-stop",
                         {"message_id": "session-does-require-ancestor", "scope": "session"})
    assert code == 403, result


@pytest.mark.parametrize("channel", ["local", "feishu"])
@pytest.mark.parametrize("command", ["/new", "/compact", "/btw 旁路问题"])
def test_control_does_not_enumerate_global_processing_spool(gateway, monkeypatch, channel, command):
    paths = gateway[1]
    foreign = _ask(gateway, "feishu", "foreign-turn", user="different-user", conversation="different-session")
    claim = claim_request(paths, foreign)
    assert claim is not None
    before = claim.path.read_bytes()
    native_glob = Path.glob
    enumerated = []

    def observe_glob(path, pattern, **kwargs):
        if path == paths.processing:
            enumerated.append(pattern)
        return native_glob(path, pattern, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "glob", observe_glob)
        code, result = _control(gateway, channel, command, "probe-control")
    assert enumerated == []
    assert claim.path.read_bytes() == before
    assert code < 500 and result.get("error_code") != "GATEWAY_CONTROL_ACTIVITY_UNAVAILABLE", result


@pytest.mark.parametrize("channel", ["local", "feishu"])
@pytest.mark.parametrize("command", ["/new", "/compact", "/btw 旁路问题"])
def test_control_reports_active_index_coverage_gap_without_acting(gateway, channel, command):
    paths = gateway[1]
    request_path = _ask(gateway, channel, "active-turn")
    claim = claim_request(paths, request_path)
    assert claim is not None
    original = claim.path.read_bytes()
    corrupt = b'{"unreadable":'
    claim.path.write_bytes(corrupt)

    code, result = _control(gateway, channel, command, "probe-with-gap")
    assert code == 503 and not result["ok"] and result["error_code"] == "GATEWAY_CONTROL_ACTIVITY_UNAVAILABLE", result
    assert result["details"]["effect_outcome"] == "not_started"
    assert result["details"]["retryable"] is True
    assert result["details"]["activity_error_code"] == "STATUS_PROCESSING_RECORD_UNREADABLE"
    assert "operation_id" not in result
    assert "status_path" not in result
    assert claim.path.read_bytes() == corrupt
    assert not (paths.terminal / claim.path.name).exists()

    user = "local-agent" if channel == "local" else "wave-user"
    operation_id, _ = operations.gateway_control_operation_identity(
        GatewayControlScope(
            user_id=user,
            channel=channel,
            conversation_id="wave-session",
            metadata={"message_id": "probe-with-gap"},
        ),
        command,
    )
    receipt_path = operations.gateway_control_operation_path(paths, operation_id)
    assert read_json_file(receipt_path)["state"] == "prepared"
    claim.path.write_bytes(original)
    _, resumed = _control(gateway, channel, command, "probe-with-gap")
    assert resumed["operation_id"] == operation_id, resumed
    assert resumed.get("error_code") != "GATEWAY_CONTROL_ACTIVITY_UNAVAILABLE", resumed
    assert read_json_file(receipt_path)["state"] != "prepared"


def _submit_control(gateway, channel, command, message):
    body = {"metadata": {"message_id": message}}
    if channel == "chat":
        body["metadata"]["client_capabilities"] = {"tui_streaming": True}
        return _post(gateway, channel, "/control", {**body, "command": command}, user="local-agent")
    return _post(gateway, channel, "/ask", {**body, "goal": command})


def _window_threads(gateway, channel):
    agent = gateway[0]
    if channel == "feishu":
        agent = request_worker._owner_pool(agent).peek(OwnerIdentity.provider_user("feishu", "wave-user"))
    return agent.conversation_store.threads


def _bound_thread(gateway, channel):
    return _window_threads(gateway, channel).resolve(
        channel=channel, channel_conversation_id="wave-session",
        channel_user_id="local-agent" if channel == "chat" else "wave-user",
    )


@pytest.mark.parametrize("channel", ["chat", "feishu"])
@pytest.mark.parametrize("failure", ["deadline", "io", "capacity", "after", "first_after"])
def test_new_recover_same_id(gateway, channel, monkeypatch, failure):
    from agent_py_agent.agent.conversation.store_threads import ThreadStore
    from agent_py_agent.agent.gateway_parts.io import GatewayLockDeadlineExpired
    from agent_py_agent.agent.owner_scoped_pool import PoolCapacityExceededError

    if failure != "first_after":
        assert _submit_control(gateway, channel, "/verbose on", "initial")[0] == 200
        old = _bound_thread(gateway, channel).thread_id
    succeed = ThreadStore.succeed
    attempts = []
    published = []

    def interrupt(store, thread_id, **kwargs):
        attempts.append(thread_id)
        if len(attempts) == 1:
            if failure == "deadline":
                raise GatewayLockDeadlineExpired()
            if failure == "io":
                raise BlockingIOError()
            if failure == "capacity":
                raise PoolCapacityExceededError()
        new = succeed(store, thread_id, **kwargs)
        published.append(new.thread_id)
        if len(attempts) == 1:
            raise OSError(errno.EIO, "lost response after publication")
        return new

    monkeypatch.setattr(ThreadStore, "succeed", interrupt)
    first_code, first = _submit_control(gateway, channel, "/new", "switch")
    if failure in {"deadline", "io", "capacity"}:
        assert first_code == 503 and first["control_state"] == "prepared", first
        assert first["retryable"] and first["effect_outcome"] == "not_started"
        assert "operation_id" not in first and "status_path" not in first
        assert _bound_thread(gateway, channel).thread_id == old
    code, result = _submit_control(gateway, channel, "/new", "switch")
    assert code == 200 and result["control_state"] == "completed" and result["ok"], result
    assert result["details"]["binding_confirmed"] and result["details"]["view_reset"]
    assert result["details"]["predecessor_thread_id"] == attempts[0]
    assert published == [result["details"]["thread_id"]]
    assert _bound_thread(gateway, channel).thread_id == published[0]
    assert _submit_control(gateway, channel, "/new", "switch") == (code, result)
    assert len(attempts) == (1 if failure.endswith("after") else 2)


@pytest.mark.parametrize("channel", ["chat", "feishu"])
@pytest.mark.parametrize("command", ["/new", "/verbose full", "/route true", "/effort high"])
def test_recover_orphan_receipt_by_status(gateway, channel, command, monkeypatch):
    assert _submit_control(gateway, channel, "/verbose on", "initial")[0] == 200
    old = _bound_thread(gateway, channel).thread_id
    operation_ids = []

    def lost_commit(paths, operation_id, receipt, result):
        operation_ids.append(operation_id)
        raise OSError(errno.EIO, "receipt unavailable")

    with monkeypatch.context() as fault:
        fault.setattr(operations, "_write_completed_control_receipt", lost_commit)
        assert _submit_control(gateway, channel, command, "lost")[0] == 503
    operation_id, = operation_ids
    agent, paths, _ = gateway
    assert operations.read_gateway_control_operation(paths, operation_id).state == "executing"
    recovered = operations.reconcile_gateway_control_operation(agent, paths, operation_id)
    assert recovered.state == "completed" and recovered.result["ok"]
    assert recovered.conversation_thread_id == old
    assert _submit_control(gateway, channel, command, "lost")[1]["operation_id"] == operation_id
    current = _bound_thread(gateway, channel)
    if command == "/new":
        assert recovered.result["details"]["thread_id"] == current.thread_id
        assert current.metadata["predecessor_thread_id"] == old
    else:
        assert current.thread_id == old
        if command == "/verbose full":
            assert current.verbose_level == "full"
        elif command == "/route true":
            assert recovered.result["details"]["revision"] == 1
        else:
            assert current.reasoning_effort == "high"


@pytest.mark.parametrize("channel", ["chat", "feishu"])
@pytest.mark.parametrize("move", [False, True])
def test_recover_interrupted_new_uses_frozen_predecessor(gateway, channel, move):
    agent, paths, _ = gateway
    assert _submit_control(gateway, channel, "/verbose on", "initial")[0] == 200
    old = _bound_thread(gateway, channel)
    _, result = _submit_control(gateway, channel, "/new", "prior")
    path = operations.gateway_control_operation_path(paths, result["operation_id"])
    interrupted = read_json_file(path)
    interrupted.update(state="terminal_unknown", result={}, error={"error_code": "CONTROL_OPERATION_INTERRUPTED"})
    if move:
        assert _submit_control(gateway, channel, "/new", "later")[0] == 200
        expected = _bound_thread(gateway, channel).thread_id
    else:
        interrupted["conversation_thread_id"] = _bound_thread(gateway, channel).thread_id
    write_json_file_atomic(path, interrupted)
    code, reply = _submit_control(gateway, channel, "/new", "prior")
    assert code == 200 and reply["control_state"] == "completed", reply
    if move:
        assert not reply["ok"] and reply["delivery_status"] == "rejected"
        assert reply["details"]["effect_outcome"] == "unknown"
        assert _bound_thread(gateway, channel).thread_id == expected
    else:
        assert reply["ok"] and reply["details"]["predecessor_thread_id"] == interrupted["conversation_thread_id"]
        assert reply["details"]["thread_id"] != old.thread_id
    assert _submit_control(gateway, channel, "/new", "prior") == (code, reply)


@pytest.mark.parametrize("channel", ["chat", "feishu"])
@pytest.mark.parametrize("stage", ["dispatch", "expired", "compact_capacity"])
def test_retry_before_publication(gateway, channel, stage, monkeypatch):
    from agent_py_agent.agent.conversation.store_threads import ThreadStore
    from agent_py_agent.agent.gateway_parts import control_service, io

    def before_dispatch(*args):
        raise BlockingIOError()

    def exhausted(*args, **kwargs):
        io._gateway_request_deadline().deadline = 0
        raise io.GatewayLockDeadlineExpired()

    command = {"dispatch": "/verbose on", "expired": "/new", "compact_capacity": "/compact"}[stage]
    assert _submit_control(gateway, channel, "/verbose off", "start")[0] == 200
    old = _bound_thread(gateway, channel).thread_id
    with monkeypatch.context() as fault:
        if stage == "dispatch":
            fault.setattr(control_service, "_control_reply_keeps_host_paths", before_dispatch)
        elif stage == "expired":
            fault.setattr(ThreadStore, "succeed", exhausted)
        else:
            fault.setattr(control_service._MANUAL_COMPACT_ADMISSION, "try_enter", lambda agent: False)
        code, body = _submit_control(gateway, channel, command, "refusal")
    assert code == 503 and body.get("control_state") == "prepared", body
    assert "operation_id" not in body and body["retryable"] and body["effect_outcome"] == "not_started"
    assert _bound_thread(gateway, channel).thread_id == old
    code, resumed = _submit_control(gateway, channel, command, "refusal")
    assert code == 200 and resumed["ok"] and resumed["control_state"] == "completed", resumed


@pytest.mark.parametrize("channel", ["chat", "feishu"])
@pytest.mark.parametrize("setting", ["model", "threshold"])
def test_readback_thread_selection(gateway, channel, setting, monkeypatch):
    from agent_py_agent.tests.test_model_profiles import add

    agent, paths, _ = gateway
    assert _submit_control(gateway, channel, "/verbose on", "start")[0] == 200
    current = _bound_thread(gateway, channel)
    metadata = {"message_id": "save"}
    command = "/compact threshold 74"
    if setting == "model":
        owner = agent if channel == "chat" else request_worker._owner_pool(agent).peek(
            OwnerIdentity.provider_user("feishu", "wave-user"))
        profile, _ = add(owner, model_name="model-B")
        command = f"/model {profile}"
        metadata["model_payload"] = {"profile_id": profile, "expected_revision": current.model_selection_revision,
                                     "expected_thread_id": current.thread_id}
    lost = []

    def lost_commit(paths, operation_id, receipt, result):
        lost.append((operation_id, result.ok))
        raise OSError(errno.EIO, "lost receipt")

    def submit():
        if channel == "chat":
            return _post(gateway, channel, "/control", {"command": command, "metadata": metadata}, user="local-agent")
        return _post(gateway, channel, "/ask", {"goal": command, "metadata": metadata})

    with monkeypatch.context() as fault:
        fault.setattr(operations, "_write_completed_control_receipt", lost_commit)
        assert submit()[0] == 503
    (operation, saved), = lost
    assert saved
    before = _bound_thread(gateway, channel)
    recovered = operations.reconcile_gateway_control_operation(agent, paths, operation)
    assert recovered.state == "completed" and recovered.result["ok"]
    assert submit()[0] == 200 and _bound_thread(gateway, channel) == before


@pytest.mark.parametrize("channel", ["chat", "feishu"])
@pytest.mark.parametrize("published", [False, True])
def test_new_status_recovers_exact_window_after_interruption(gateway, channel, published, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.store_threads import ThreadStore
    from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent

    agent, paths, server = gateway
    owner = OwnerIdentity.local_main() if channel == "chat" else OwnerIdentity.provider_user("feishu", "wave-user")
    client = GatewayChatClientAgent(None, SimpleNamespace(gateway_port=server.server.server_address[1]),
                                    agent.root, [agent.root], agent.home_paths, owner_identity=owner)
    assert _submit_control(gateway, channel, "/verbose on", "init")[0] == 200
    old = _bound_thread(gateway, channel).thread_id
    succeed = ThreadStore.succeed
    applied = []

    def interrupt(store, thread_id, **kwargs):
        if published:
            applied.append(succeed(store, thread_id, **kwargs).thread_id)
        raise OSError(errno.EIO, "interrupted switch")

    with monkeypatch.context() as fault:
        fault.setattr(ThreadStore, "succeed", interrupt)
        body = {"conversation_id": "wave-session", "metadata": {"message_id": "observe"}}
        if channel == "chat":
            _, reply = client.post_gateway_json("/control", {**body, "command": "/new"}, timeout=10)
        else:
            _, reply = _post(gateway, channel, "/ask", {**body, "goal": "/new"})
    operation = reply["operation_id"]
    receipt = operations.read_gateway_control_operation(paths, operation)
    assert receipt.conversation_thread_id == old
    assert (receipt.owner_provider, receipt.owner_id) == (owner.provider, owner.owner_id)
    code, polled = client.get_gateway_json(f"/control-status/{operation}", timeout=10, conversation_id="wave-session")
    assert code == 200 and polled["control_state"] == "completed" and polled["ok"], polled
    assert polled["details"]["predecessor_thread_id"] == old
    assert polled["details"]["thread_id"] == _bound_thread(gateway, channel).thread_id
    if published:
        assert applied == [polled["details"]["thread_id"]]


def _thread_content(thread):
    # get_or_create 重新确认原绑定时刷新活跃时间，设置值、版本、归属和绑定身份仍须逐项相等。
    row = thread.to_dict()
    row.pop("updated_at")
    for binding in row["channel_bindings"]:
        binding.pop("last_active_at")
    return row


@pytest.mark.parametrize("channel", ["chat", "feishu"])
@pytest.mark.parametrize("command", ["/verbose full", "/route true", "/effort high", "/model", "/compact threshold 74"])
@pytest.mark.parametrize("stage", ["thread_lock", "marker"])
def test_setting_deadline_before_thread_write(gateway, channel, command, stage, monkeypatch):
    from agent_py_agent.agent.conversation.store_threads import ThreadStore
    from agent_py_agent.agent.gateway_parts.io import GatewayLockDeadlineExpired
    from agent_py_agent.tests.test_model_profiles import add

    assert _submit_control(gateway, channel, "/verbose off", "initial")[0] == 200
    before = _bound_thread(gateway, channel)
    if command == "/model":
        owner = gateway[0] if channel == "chat" else request_worker._owner_pool(gateway[0]).peek(
            OwnerIdentity.provider_user("feishu", "wave-user"))
        profile, _ = add(owner, model_name="model-B")
        command = f"/model {profile}"

    write = operations._write_control_receipt

    def busy(*args, **kwargs):
        if stage == "marker" and args[2].state != "executing":
            return write(*args, **kwargs)
        raise GatewayLockDeadlineExpired()

    with monkeypatch.context() as fault:
        if stage == "marker":
            fault.setattr(operations, "_write_control_receipt", busy)
        else:
            fault.setattr(ThreadStore, "update_atomic", busy)
        code, refused = _submit_control(gateway, channel, command, "save")
    assert code == 503 and refused.get("retryable") and refused.get("effect_outcome") == "not_started", refused
    assert refused["error_code"] == "GATEWAY_LOCK_BUSY" and "operation_id" not in refused
    assert "等待会话锁超时" in refused["message"] and "自动重试" in refused["message"]
    assert "保留当前状态" not in refused["message"]
    assert _thread_content(_bound_thread(gateway, channel)) == _thread_content(before)
    code, result = _submit_control(gateway, channel, command, "save")
    assert code == 200 and result["ok"] and result["control_state"] == "completed", result
    saved = _bound_thread(gateway, channel)
    assert _thread_content(saved) != _thread_content(before)
    assert _submit_control(gateway, channel, command, "save") == (code, result)
    assert _bound_thread(gateway, channel) == saved


@pytest.mark.parametrize("channel", ["chat", "feishu"])
@pytest.mark.parametrize("mode", ["post", "poll", "no_predecessor", "legacy"])
def test_expired_new_never_publishes(gateway, channel, mode):
    agent, paths, _ = gateway
    assert _submit_control(gateway, channel, "/verbose on", "initial")[0] == 200
    _, result = _submit_control(gateway, channel, "/new", "prior")
    operation = result["operation_id"]
    path = operations.gateway_control_operation_path(paths, operation)
    row = read_json_file(path)
    current = _bound_thread(gateway, channel).thread_id
    row.update(state="prepared", result={}, conversation_thread_id="" if mode == "no_predecessor" else current)
    if mode == "legacy":
        row.pop("created_at", None)
    else:
        row["created_at"] = row["updated_at"] - 121
    write_json_file_atomic(path, row)
    if mode == "poll":
        recovered = operations.reconcile_gateway_control_operation(agent, paths, operation)
        assert recovered.state == "completed" and not recovered.result["ok"]
    code, reply = _submit_control(gateway, channel, "/new", "prior")
    assert code == 200 and reply["control_state"] == "completed" and not reply["ok"], reply
    assert reply["error_code"] == "THREAD_SUCCESSOR_BINDING_UNCONFIRMED" and not reply["details"]["view_reset"]
    assert ("两分钟" in reply["message"]) == (mode != "legacy")
    assert "已停止自动切换" in reply["message"]
    assert _bound_thread(gateway, channel).thread_id == current
    assert _submit_control(gateway, channel, "/new", "prior") == (code, reply)


@pytest.mark.parametrize("channel", ["chat", "feishu"])
@pytest.mark.parametrize("marker", [{"cancel_requested": True}, {"tool_stop_fence": "stop-operation"}])
def test_compact_stop_is_a_normal_cancellation(gateway, channel, caplog, marker):
    import logging

    from agent_py_agent.agent.conversation.compact_guard import raise_if_compact_interrupted
    from agent_py_agent.agent.gateway_parts import request_execution

    agent, paths, _ = gateway
    request_id = "compact-stop"
    path = paths.processing / f"{request_id}.json"
    request = {"id": request_id, "channel": channel, "execution_attempt_id": "attempt", **marker}
    write_json_file_atomic(path, request)
    context = {"request_id": request_id, "request": request, "request_path": path}
    with pytest.raises(InterruptedError) as raised:
        raise_if_compact_interrupted(lambda: True)
    response, expected = {}, {}
    request_execution._apply_cancelled_gateway_response(expected)
    with caplog.at_level(logging.ERROR, logger=request_execution.__name__):
        assert not request_execution._observe_gateway_execution_failure(agent, context, response, raised.value)
    assert response == {**expected, "interruption_reason": "request_cancelled"}
    assert not caplog.records
    # 相同异常文案不能把真正的程序错误伪装成用户停止。
    error = InterruptedError(str(raised.value))
    failed = {}
    assert not request_execution._observe_gateway_execution_failure(agent, context, failed, error)
    assert failed["error_code"] == "UNKNOWN_ERROR"
    assert any(record.exc_info and record.exc_info[1] is error for record in caplog.records)


@pytest.mark.parametrize("channel", ["chat", "feishu"])
def test_setting_marker_deadline_and_lost_write_reply(gateway, channel, monkeypatch):
    from agent_py_agent.agent.conversation.store_threads import ThreadStore
    from agent_py_agent.agent.gateway_parts.io import GatewayLockDeadlineExpired

    assert _submit_control(gateway, channel, "/verbose off", "initial")[0] == 200
    before = _bound_thread(gateway, channel)
    write = operations._write_control_receipt
    update = ThreadStore.update_atomic
    markers = []

    def expire_marker(paths, operation, receipt):
        if receipt.state == "executing":
            markers.append(operation)
            raise GatewayLockDeadlineExpired()
        return write(paths, operation, receipt)

    def expire_after_commit(store, thread_id, *args, **kwargs):
        changed = update(store, thread_id, *args, **kwargs)
        if "route_mode.v1" in changed.metadata:
            raise GatewayLockDeadlineExpired()
        return changed

    def save():
        return _submit_control(gateway, channel, "/route true", "route-once")

    with monkeypatch.context() as fault:
        fault.setattr(operations, "_write_control_receipt", expire_marker)
        code, first = save()
    assert code == 503 and first.get("retryable") and "operation_id" not in first
    assert _thread_content(_bound_thread(gateway, channel)) == _thread_content(before)
    with monkeypatch.context() as fault:
        fault.setattr(ThreadStore, "update_atomic", expire_after_commit)
        code, lost = save()
    assert code == 503 and not lost["retryable"] and markers == [lost["operation_id"]], lost
    saved = _bound_thread(gateway, channel)
    code, recovered = save()
    assert code == 200 and recovered["ok"] and recovered["details"]["revision"] == 1, recovered
    assert _bound_thread(gateway, channel) == saved


@pytest.mark.parametrize("channel", ["chat", "feishu"])
def test_stop_http_during_compact_check(gateway, channel, monkeypatch, caplog):
    from agent_py_agent.agent.conversation.compact_guard import raise_if_compact_interrupted
    from agent_py_agent.agent.gateway_parts import request_execution, request_history

    agent, paths, _ = gateway
    assert _submit_control(gateway, channel, "/verbose off", "initial")[0] == 200
    pending = _ask(gateway, channel, "compact-running", user="local-agent" if channel == "chat" else "wave-user")
    claim = claim_request(paths, pending)
    assert claim is not None
    stops = []

    def compact(context, _writer):
        stops.append(_submit_control(gateway, channel, "/stop", "compact-stop"))
        raise_if_compact_interrupted(lambda: read_json_file(context["request_path"])["cancel_requested"])

    monkeypatch.setattr(request_execution, "_execute_gateway_request_body", compact)
    assert request_worker._process_claimed_gateway_request_path(agent, paths, claim.path, "worker", claim=claim)
    (code, stop), = stops
    assert code in {200, 202} and stop["operation_id"], stop
    response = read_json_file(paths.terminal / pending.name)["terminal_response"]
    assert response["status"] == "interrupted" and response["error_code"] == "INTERRUPTED", response
    assert response["channel_delivery"] == request_history.silent_user_stop_delivery()
    assert not [r for r in caplog.records if r.name == request_execution.__name__ and r.levelno >= 40]
    operations.drain_stop_obligations(agent, paths)
    code, replay = _submit_control(gateway, channel, "/stop", "compact-stop")
    assert code == 200 and replay["control_state"] == "completed" and replay["operation_id"] == stop["operation_id"], replay


def test_setting_marker_skips_batch_wait_but_still_syncs(gateway, monkeypatch):
    import sys

    from agent_py_agent.agent.gateway_parts import durable_commit

    if sys.platform != "darwin":
        pytest.skip("仅 Darwin 受理写使用介质屏障")
    assert _submit_control(gateway, "chat", "/verbose off", "initial")[0] == 200
    ready = []
    finish = durable_commit._finish_sync_group

    def observe(fd, key, batch):
        if key[2] == "admission":
            ready.append(batch.ready.is_set())
        return finish(fd, key, batch)

    monkeypatch.setattr(durable_commit, "_finish_sync_group", observe)
    assert _submit_control(gateway, "chat", "/route true", "route-marker")[0] == 200
    assert ready == [True]
