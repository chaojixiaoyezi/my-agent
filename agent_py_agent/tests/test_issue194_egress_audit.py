"""验证真实出站连接裁决与持久审计使用相同的受信 owner。"""

import os
import socket
import sqlite3
import tempfile
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.attempt import egress_broker as egress
from agent_py_agent.agent.attempt.egress_audit import (
    EgressAuditCursorError,
    EgressAuditStore,
    EgressAuditUnavailable,
)
from agent_py_agent.agent.common import global_write_guard
from agent_py_agent.agent.contracts.gates.network_safety import NetworkEgressPolicy
from agent_py_agent.agent.user_space import owner_policy


def _append(store, owner_id="local/alice", decision="allow", host="ordinary.example"):
    store.append_broker_decision(owner_id=owner_id, decision=decision, code="EGRESS_ALLOWED",
                                 policy_mode="allowlist", host=host, port=80)


def _append_update(store):
    store.append_policy_update(owner_id="local/alice", actor_owner_id="local/main",
                               old_sha256="a" * 64, new_sha256="b" * 64,
                               network_enabled=True, policy_mode="allowlist")


def test_audit_rows_are_persistent_filtered_and_keyset_paged(tmp_path):
    store = EgressAuditStore(tmp_path)
    assert store.page()["entries"] == []
    assert not store.path.exists()
    _append(store)
    _append_update(store)
    _append(store, "local/bob")
    _append(store, decision="deny", host="https://ordinary.example/dummy-text")

    recreated = EgressAuditStore(tmp_path)
    page = recreated.page(owner_id="local/alice", limit=1)
    denied = page["entries"][0]
    assert denied["decision"] == "deny"
    assert "host" not in denied and "port" not in denied
    assert page["coverage"] == {"state": "persisted_events_only"}
    assert page["next_cursor"]
    _append(store)
    following = recreated.page(owner_id="local/alice", limit=2, cursor=page["next_cursor"])
    assert [row["kind"] for row in following["entries"]] == ["policy_update", "broker_decision"]
    assert following["entries"][0]["actor_owner_id"] == "local/main"
    assert following["next_cursor"] is None
    assert [row["owner_id"] for row in recreated.page(owner_id="local/bob", decision="allow")["entries"]] == ["local/bob"]
    assert [row["decision"] for row in recreated.page(owner_id="local/alice", decision="allow")["entries"]] == [
        "allow", "allow",
    ]
    with pytest.raises(EgressAuditCursorError):
        recreated.page(owner_id="local/bob", cursor=page["next_cursor"])
    with pytest.raises(EgressAuditCursorError):
        recreated.page(owner_id="local/alice", cursor=page["next_cursor"][:-1] + ":")
    with pytest.raises(ValueError):
        recreated.page(limit=101)

    with closing(sqlite3.connect(f"{store.path.as_uri()}?mode=ro", uri=True)) as db:
        search = db.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM egress_events WHERE owner_id=? AND decision=? AND id <? "
            "ORDER BY id DESC LIMIT ?", ("local/alice", "allow", denied["id"], 2),
        ).fetchall()
    assert any("SEARCH" in str(item) and "egress_by_owner_decision" in str(item) for item in search)


def test_initial_policy_update_and_operation_replay_append_once(tmp_path):
    store = EgressAuditStore(tmp_path)
    operation_id = uuid.uuid4()
    values = {"owner_id": "local/alice", "actor_owner_id": "local/main", "old_sha256": "absent",
              "new_sha256": "b" * 64, "network_enabled": False, "policy_mode": "allowlist"}
    store.append_policy_update(**values, operation_id=operation_id.hex)
    EgressAuditStore(tmp_path).append_policy_update(**values, operation_id=str(operation_id))
    rows = store.page()["entries"]
    assert len(rows) == 1 and rows[0]["old_sha256"] == "absent"
    assert "operation_id" not in rows[0]
    with pytest.raises(EgressAuditUnavailable):
        store.append_policy_update(**{**values, "network_enabled": True}, operation_id=operation_id.hex)
    with pytest.raises(ValueError):
        store.append_policy_update(**{**values, "new_sha256": "absent"})
    assert store.page()["entries"] == rows


def test_audit_writer_and_reader_reject_linked_database(tmp_path):
    store = EgressAuditStore(tmp_path)
    target = tmp_path / "control-file"
    target.write_text("unchanged", encoding="utf-8")
    store.path.parent.mkdir(parents=True, mode=0o700)
    store.path.symlink_to(target)
    with pytest.raises(EgressAuditUnavailable):
        _append(store)
    with pytest.raises(EgressAuditUnavailable):
        store.page()
    assert target.read_text(encoding="utf-8") == "unchanged"


def test_worker_can_only_append_broker_facts_and_maintenance_preserves_owner_rows(tmp_path, monkeypatch):
    store = EgressAuditStore(tmp_path)
    _append_update(store)
    _append(store, "local/bob")
    monkeypatch.setattr(global_write_guard, "_restricted_writer", lambda: "worker")
    _append(store)
    with pytest.raises(global_write_guard.GlobalWriteInWorkerError):
        _append_update(store)
    with pytest.raises(global_write_guard.GlobalWriteInWorkerError):
        store.maintenance_step(owner_id="local/alice")
    monkeypatch.setattr(global_write_guard, "_restricted_writer", lambda: None)
    assert store.maintenance_step(owner_id="local/alice", legal_hold=True)["reason"] == "legal_hold"
    assert store.maintenance_step(owner_id="local/alice")["state"] == "preserved"
    assert len(store.page()["entries"]) == 3


def _read_head(stream):
    parts = []
    while line := stream.readline():
        parts.append(line)
        if line == b"\r\n":
            break
    return b"".join(parts)


@contextmanager
def _broker_origin(tmp_path, resolve_live, monkeypatch):
    # 分片的依赖签名由 policy 写者提供；此处只替换该源，测试真实 broker、SQLite 和 UDS/TCP。
    monkeypatch.setattr(owner_policy, "read_owner_network_authority", resolve_live, raising=False)
    with tempfile.TemporaryDirectory(prefix="es-", dir=os.environ["TMPDIR"]) as short_root:
        with socket.socket() as origin:
            origin.bind(("127.0.0.1", 0))
            origin.listen()
            origin.settimeout(3)
            port = origin.getsockname()[1]
            policy = NetworkEgressPolicy("allowlist", (f"127.0.0.1:{port}",), (), (), "explicit")
            broker = egress.EgressBroker(socket_root=Path(short_root), gateway_endpoint=lambda: ((), "not_applicable"))
            lease = broker.acquire_route(policy, owner_id="local/alice", kind="uds", host_root=tmp_path)
            try:
                yield broker, lease.route, origin, port
            finally:
                lease.release()
                broker.close()


def _client(route):
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.settimeout(3)
        sock.connect(route.socket_path)
    except BaseException:
        sock.close()
        raise
    return sock


def _send_get(client, port):
    client.sendall(f"GET http://127.0.0.1:{port}/ordinary HTTP/1.1\r\n\r\n".encode())


def _respond(origin, client_file):
    with origin.accept()[0] as peer, peer.makefile("rb") as req:
        peer.settimeout(3)
        assert _read_head(req).startswith(b"GET /ordinary HTTP/1.1\r\n")
        peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        assert _read_head(client_file).startswith(b"HTTP/1.1 200 OK\r\n")
        assert client_file.read(2) == b"ok"


def test_same_route_rechecks_policy_on_keepalive_and_new_connection(tmp_path, monkeypatch):
    current = [NetworkEgressPolicy("open", (), (), (), "explicit")]
    calls = []

    def resolve(root, owner_id):
        calls.append((root, owner_id))
        return current[0], "" if current[0] is not None else "NETWORK_DISABLED"

    with _broker_origin(tmp_path, resolve, monkeypatch) as (_, route, origin, port):
        with _client(route) as client, client.makefile("rb") as response:
            _send_get(client, port)
            _respond(origin, response)
            current[0] = None
            _send_get(client, port)
            assert _read_head(response).startswith(b"HTTP/1.1 403")
        with socket.socket() as other_origin:
            other_origin.bind(("127.0.0.1", 0))
            other_origin.listen()
            other_origin.settimeout(0.2)
            # 运行期放宽不扩张既有路由上界；新连接仍只可接触原授权目标。
            current[0] = NetworkEgressPolicy("open", (), (), (), "explicit")
            with _client(route) as client, client.makefile("rb") as response:
                _send_get(client, other_origin.getsockname()[1])
                assert _read_head(response).startswith(b"HTTP/1.1 403")
            with pytest.raises(TimeoutError):
                other_origin.accept()
        assert calls == [(tmp_path, "local/alice")] * 3
    rows = EgressAuditStore(tmp_path).page(owner_id="local/alice")["entries"]
    assert [row["decision"] for row in rows] == ["deny", "deny", "allow"]
    assert rows[1]["code"] == "NETWORK_DISABLED"


def test_audit_failure_keeps_approved_io_with_explicit_gap(tmp_path, monkeypatch, caplog):
    def unavailable(*args, **kwargs):
        raise EgressAuditUnavailable("dummy audit unavailable")

    monkeypatch.setattr(EgressAuditStore, "append_broker_decision", unavailable)
    policy = NetworkEgressPolicy("open", (), (), (), "explicit")
    with _broker_origin(tmp_path, lambda root, owner_id: (policy, ""), monkeypatch) as (broker, route, origin, port):
        with _client(route) as client, client.makefile("rb") as response:
            _send_get(client, port)
            _respond(origin, response)
        assert broker.snapshot()["audit_write_failures_total"] == 1
    assert "EGRESS_AUDIT_UNAVAILABLE" in caplog.text
    assert "dummy audit unavailable" not in caplog.text
    assert EgressAuditStore(tmp_path).page()["entries"] == []
