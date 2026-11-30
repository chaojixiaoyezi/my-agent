from __future__ import annotations

import json
import os
import subprocess

import pytest

from agent_py_agent.agent.attempt import netns_egress, netns_recovery


def test_netns_teardown_waits_for_original_namespace_and_link(monkeypatch):
    identity = [4, 9]
    generation = "a" * 32
    topology = netns_egress.allocate_netns_topology(token="recoveryfixture")
    plan = netns_egress.NetnsEgressPlan(True, "open", "NETNS_READY", topology=topology)
    state = {"namespace": [4, 10], "pids": "42\n", "mac": "00:11:22:33:44:55"}
    commands = []

    def runner(argv, **kwargs):
        commands.append(argv)
        if argv[1:3] == ["netns", "pids"]:
            return subprocess.CompletedProcess(argv, 0, state["pids"], "")
        if argv[1:4] == ["-j", "link", "show"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps([{"address": state["mac"]}]), "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(netns_recovery, "named_namespace_id", lambda name: state["namespace"])
    manager = netns_egress.NetnsEgressManager(runner=runner)
    handle = netns_egress.NetnsEgressHandle(
        plan, ip_path="ip", nft_path="nft", runner=runner, timeout_seconds=1,
        terminal_probe=lambda: manager._quiesce_handle_network(handle, "ip", identity, generation),
    )
    handle.netns_created = handle.veth_created = True
    assert not handle.teardown().ok
    assert commands == []

    state["namespace"] = identity
    assert not handle.teardown().ok
    assert commands == [["ip", "netns", "pids", topology.netns_name]]

    state["pids"] = ""
    assert not handle.teardown().ok
    assert not any("down" in command or "del" in command for command in commands)

    state["mac"] = netns_recovery.peer_mac(generation, namespace=False)
    assert handle.teardown().ok
    assert commands[-3:] == [
        ["ip", "link", "set", "dev", topology.veth_host, "down"],
        ["ip", "link", "del", topology.veth_host],
        ["ip", "netns", "del", topology.netns_name],
    ]


@pytest.mark.skipif(os.name == "nt", reason="原代清理日志需要 POSIX no-follow 文件读取")
def test_late_teardown_callback_cannot_unlink_successor_intent(tmp_path):
    manager = netns_egress.NetnsEgressManager()
    path = netns_recovery.intent_path(tmp_path, "1")
    path.parent.mkdir(mode=0o700)
    successor = {"schema": netns_recovery.NETNS_CLEANUP_SCHEMA, "slot_key": "1",
                 "generation": "b" * 32, "reservation_id": "c" * 32}
    netns_recovery.write_intent(path, successor)
    prior = object()
    manager._intents[prior] = path, "a" * 32
    manager._unregister_handle(prior)
    assert netns_recovery.read_intent(path) == successor
    assert prior not in manager._intents


def test_final_audit_cut_must_persist_before_removing_namespace():
    topology = netns_egress.allocate_netns_topology(token="auditcutfixture")
    plan = netns_egress.NetnsEgressPlan(False, "closed", "NETNS_READY", topology=topology)
    events = []

    def runner(argv, **kwargs):
        events.append("deleted")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def persist_cut():
        if not events:
            events.append("fsync failed")
            raise OSError("injected commit failure")
        events.append("cut committed")

    handle = netns_egress.NetnsEgressHandle(plan, ip_path="ip", nft_path="nft", runner=runner, timeout_seconds=1)
    handle.netns_created = True
    handle._publish_final_audit = persist_cut
    assert handle.teardown().errors == ("persist_audit_cut:OSError",)
    assert events == ["fsync failed"]
    assert handle.teardown().ok
    assert events == ["fsync failed", "cut committed", "deleted"]
