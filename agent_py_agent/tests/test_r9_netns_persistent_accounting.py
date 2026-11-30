"""以真实审计数据库和子网租约核对 L2 计数与释放边界。"""

from __future__ import annotations

import errno
import json
import subprocess
from pathlib import Path

import pytest

from agent_py_agent.agent.attempt import netns_egress
from agent_py_agent.agent.attempt.egress_audit import EgressAuditStore
from agent_py_agent.agent.attempt.netns_egress import (
    NetnsEgressConfig,
    NetnsEgressError,
    NetnsEgressHandle,
    acquire_netns_subnet_lease,
    plan_netns_egress,
)
from agent_py_agent.agent.contracts.gates.network_safety import NetworkEgressPolicy


class _Tables:
    def __init__(self):
        self.commands = []
        self.rules = []
        self.fail_table = ""
        self.table_generation = ""

    def __call__(self, argv, **_kwargs):
        self.commands.append(argv)
        if "list" not in argv:
            return subprocess.CompletedProcess(argv, 0, "", "")
        table = argv[-1]
        if table == self.fail_table:
            return subprocess.CompletedProcess(argv, 1, "", "temporary read error")
        rows = [{"table": {"family": "inet", "name": table}}]
        if self.table_generation:
            rows.append({"counter": {"family": "inet", "table": table, "name": f"myagent_{self.table_generation}"}})
        rows.extend(r for r in self.rules if r["rule"]["table"] == table)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"nftables": rows}), "")

    @property
    def deletions(self):
        return [c for c in self.commands if ("delete" in c or "del" in c)]


def _rule(table, identity, protocol, packets):
    return {"rule": {
        "table": table,
        "chain": "outbound",
        "handle": identity,
        "comment": "myagent:allow:EGRESS_ALLOWLISTED:10.10.0.0/16:9200",
        "expr": [
            {"match": {"left": {"payload": {"protocol": protocol, "field": "dport"}}, "right": 9200}},
            {"counter": {"packets": packets, "bytes": 50 * packets}},
        ],
    }}


def _new_handle(plan, table_runner, lease, *, recover_audit=False):
    handle = NetnsEgressHandle(
        plan, ip_path="ip", nft_path="nft", runner=table_runner, timeout_seconds=1,
        subnet_lease=lease, restore_audit=recover_audit,
    )
    handle.netns_created = True
    handle.veth_created = True
    handle.host_nft_loaded = True
    handle.ns_nft_loaded = True
    return handle


def _fixture(tmp_path, *, batch=256):
    cfg = NetnsEgressConfig(lease_dir=str(tmp_path / "leases"), audit_flush_max_events=batch)
    lease = acquire_netns_subnet_lease(config=cfg, host_addrs_probe=lambda: "")
    home = tmp_path / "home"
    home.mkdir()
    plan = plan_netns_egress(
        NetworkEgressPolicy("allowlist", ("10.10.0.0/16:9200",), (), (), "explicit"),
        topology=lease.topology, config=cfg, owner_id="local/main", attempt_id="r9-accounting", host_root=home,
    )
    table_runner = _Tables()
    return _new_handle(plan, table_runner, lease), table_runner, lease, EgressAuditStore(home)


def _entries(store):
    items = []
    cursor = None
    while True:
        page = store.page(owner_id="local/main", cursor=cursor)
        items.extend(page["entries"])
        cursor = page["next_cursor"]
        if cursor is None:
            return items


def test_native_identity_separates_transport_counters_across_restart(tmp_path):
    handle, runner, lease, store = _fixture(tmp_path)
    namespace_table = lease.topology.table_name
    runner.rules = [_rule(namespace_table, 21, "tcp", 9), _rule(namespace_table, 22, "udp", 9)]
    assert handle.flush_netns_audit()["emitted"] == 2
    handle._finalizer.detach()
    recovered = _new_handle(handle.plan, runner, lease, recover_audit=True)
    runner.rules[0]["rule"]["expr"][-1]["counter"]["packets"] = 11
    assert recovered.flush_netns_audit()["emitted"] == 1
    assert recovered.teardown().ok
    assert lease.released
    events = _entries(store)
    assert sorted((item["transport_protocol"], item["packets"]) for item in events) == [
        ("tcp", 2), ("tcp", 9), ("udp", 9),
    ]
    assert {y["rule_id"] for y in events if y["transport_protocol"] == "tcp"}.isdisjoint(
        y["rule_id"] for y in events if y["transport_protocol"] == "udp"
    )
    assert store.netns_counter_positions(recovered._audit_generation) == ({}, False)


def test_configured_batches_preserve_more_than_256_until_all_commit(tmp_path):
    handle, runner, lease, store = _fixture(tmp_path, batch=97)
    runner.rules = [_rule(lease.topology.table_name, index, "tcp", 1) for index in range(1, 301)]
    for remainder in (203, 106, 9):
        report = handle.teardown()
        assert not report.ok and report.audit_pending == remainder and report.audit_flushed == 97
        assert report.audit_dropped == 0 and not runner.deletions and not lease.released
    report = handle.teardown()
    assert report.ok and report.audit_flushed == 9 and report.audit_pending == 0
    assert lease.released and runner.deletions
    events = _entries(store)
    assert len(events) == len({event["rule_id"] for event in events}) == 300
    assert sum(event["packets"] for event in events) == 300


def test_partial_table_read_retains_original_until_full_read(tmp_path):
    handle, runner, lease, store = _fixture(tmp_path)
    runner.rules = [
        _rule(lease.topology.host_table_name, 1, "tcp", 5),
        _rule(lease.topology.table_name, 1, "udp", 7),
    ]
    runner.fail_table = lease.topology.table_name
    report = handle.teardown()
    assert not report.ok and report.audit_errors == 1 and report.audit_flushed == 0
    assert "NETNS_AUDIT_COUNTERS_UNAVAILABLE" in report.errors[0]
    assert not runner.deletions and not lease.released
    runner.fail_table = ""
    assert handle.teardown().ok
    assert sorted(event["packets"] for event in _entries(store)) == [5, 7]


def test_valid_json_missing_first_observation_rules_is_not_a_zero_snapshot(tmp_path):
    handle, runner, lease, store = _fixture(tmp_path)
    table = lease.topology.table_name
    handle._expected_audit_counts = {lease.topology.host_table_name: 0, table: 2}
    runner.rules = [_rule(table, 1, "udp", 3)]
    report = handle.teardown()
    assert not report.ok and report.audit_errors == 1
    assert not runner.deletions and not lease.released
    runner.rules.append(_rule(table, 2, "tcp", 0))
    assert handle.teardown().ok and lease.released
    assert [event["packets"] for event in _entries(store)] == [3]


def test_valid_rule_count_from_wrong_table_generation_is_rejected(tmp_path):
    handle, runner, lease, store = _fixture(tmp_path)
    table = lease.topology.table_name
    handle._native_generation = "original"
    handle._expected_audit_counts = {lease.topology.host_table_name: 0, table: 1}
    runner.rules = [_rule(table, 1, "udp", 3)]
    runner.table_generation = "foreign"
    assert not handle.teardown().ok
    assert not runner.deletions and not lease.released and not _entries(store)
    runner.table_generation = "original"
    assert handle.teardown().ok and lease.released
    assert [event["packets"] for event in _entries(store)] == [3]


def test_spool_enospc_retains_counts_and_lease_for_retry(tmp_path, monkeypatch):
    handle, runner, lease, store = _fixture(tmp_path)
    runner.rules = [_rule(lease.topology.table_name, 1, "tcp", 1)]
    real_write = netns_egress.write_private_text_file_atomic_unlocked

    def out_of_space(path, content, **kwargs):
        if path == handle._spool_path:
            raise OSError(errno.ENOSPC, "no space")
        return real_write(path, content, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(netns_egress, "write_private_text_file_atomic_unlocked", out_of_space)
        report = handle.teardown()
        assert not report.ok and report.audit_errors == 1 and report.audit_pending == 1
        assert not runner.deletions and not lease.released
    assert handle.teardown().ok
    assert [event["packets"] for event in _entries(store)] == [1]


def test_restart_replays_frozen_batch_after_sqlite_commit_once(tmp_path, monkeypatch):
    handle, runner, lease, store = _fixture(tmp_path)
    runner.rules = [_rule(lease.topology.table_name, 1, "tcp", 11)]
    sync = handle._sync_audit_spool_locked

    def fail_only_at_ack(batch):
        if not batch:
            raise OSError(errno.EIO, "acknowledgement failed")
        sync(batch)

    with monkeypatch.context() as patch:
        patch.setattr(handle, "_sync_audit_spool_locked", fail_only_at_ack)
        first = handle.teardown()
        assert not first.ok and first.audit_errors == 1 and first.audit_flushed == 1
        assert [event["packets"] for event in _entries(store)] == [11]
        assert not runner.deletions and not lease.released and handle._spool_path.is_file()
    handle._finalizer.detach()
    recovered = _new_handle(handle.plan, runner, lease, recover_audit=True)
    assert recovered.teardown().ok and lease.released
    assert [event["packets"] for event in _entries(store)] == [11]
    assert not recovered._spool_path.exists()


def test_lease_read_fault_preserves_reservation_and_unlocks(tmp_path, monkeypatch):
    cfg = NetnsEgressConfig(lease_dir=str(tmp_path / "leases"))
    first = acquire_netns_subnet_lease(config=cfg, host_addrs_probe=lambda: "")
    path = Path(cfg.lease_dir) / "leases.json"
    original = path.read_bytes()

    def cannot_read(*_args, **_kwargs):
        raise OSError(errno.EIO, "read failure")

    with monkeypatch.context() as patch:
        patch.setattr(netns_egress, "read_bytes_beneath", cannot_read)
        with pytest.raises(NetnsEgressError, match="NETNS_SUBNET_LEASE_UNAVAILABLE"):
            acquire_netns_subnet_lease(config=cfg, host_addrs_probe=lambda: "")
        assert path.read_bytes() == original
        with pytest.raises(NetnsEgressError, match="NETNS_SUBNET_LEASE_UNAVAILABLE"):
            first.release()
        assert not first.released and path.read_bytes() == original
    second = acquire_netns_subnet_lease(config=cfg, host_addrs_probe=lambda: "")
    assert second.topology.host_ipv4 != first.topology.host_ipv4
    assert first.release() and second.release()
    assert json.loads(path.read_bytes()) == {}


def test_invalid_leases_are_not_reinterpreted_as_empty(tmp_path):
    cfg = NetnsEgressConfig(lease_dir=str(tmp_path / "leases"))
    directory = Path(cfg.lease_dir)
    directory.mkdir()
    state = directory / "leases.json"
    for content in (b"invalid", b"[]", b'{"1":{"pid":1,"veth_host":"a"}}'):
        state.write_bytes(content)
        with pytest.raises(NetnsEgressError, match="NETNS_SUBNET_LEASE_UNAVAILABLE"):
            acquire_netns_subnet_lease(config=cfg, host_addrs_probe=lambda: "")
        assert state.read_bytes() == content
