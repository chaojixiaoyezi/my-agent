"""#195 原代收尾收敛：身份发布前退出、创建命令超时与跨启动恢复。

只替换原生调用（命名空间句柄、启动域、进程出生信息、命令执行与就绪探测），下发与恢复都走生产
``provision`` / ``recover_pending``。需要保留的场景必须不删除任何内核对象、不释放任何租约。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.attempt import netns_egress, netns_recovery
from agent_py_agent.agent.attempt.egress_audit import EgressAuditStore
from agent_py_agent.agent.contracts.gates.network_safety import NetworkEgressPolicy
from agent_py_agent.agent.settings.netns_egress_config import NetnsEgressConfig

pytestmark = pytest.mark.skipif(os.name == "nt", reason="原代清理日志需要 POSIX no-follow 文件读取")

ROOT = Path(__file__).resolve().parents[2]
NS_ID = [7, 4242]
STALE_NS_ID = [7, 4343]
HOST_EXIT = 137
READY = netns_egress.NetnsEgressReadiness(True, "NETNS_READY", "ok", ip_path="ip", nft_path="nft")
COMPLETED = {"examined": 1, "completed": 1, "deferred": 0, "errors": 0, "more": 0}
DEFERRED = {"examined": 1, "completed": 0, "deferred": 1, "errors": 0, "more": 0}

_CHILD = (
    "import sys\n"
    "from agent_py_agent.tests.test_r9_netns_recovery_convergence import _provision_until_host_exit\n"
    "_provision_until_host_exit(*sys.argv[1:])\n"
)


class _Native:
    """文件承载的内核替身：子进程与本进程共享命名空间、链路和表状态。"""

    def __init__(self, path: Path, *, reset: bool = True) -> None:
        self.path = path
        self.calls: list[list[str]] = []
        if reset:
            self._write({"namespace": None, "pids": "", "veth": False, "host_table": False, "ns_table": False,
                         "generation": ""})

    def _write(self, state: dict) -> None:
        self.path.write_text(json.dumps(state))

    def state(self) -> dict:
        return json.loads(self.path.read_text())

    def update(self, **changes) -> None:
        self._write({**self.state(), **changes})

    def restart_host(self) -> None:
        # 重启清空全部内核对象；租约目录和原代意图在持久存储上保留。
        self.update(namespace=None, pids="", veth=False, host_table=False, ns_table=False)

    def runner(self, argv, *, input_text=None, timeout=None):
        argv = list(argv)
        self.calls.append(argv)
        state = self.state()
        table = "ns_table" if "exec" in argv else "host_table"
        if argv[1:3] == ["netns", "add"]:
            self.update(namespace=NS_ID)
        elif argv[1:3] == ["netns", "pids"]:
            return subprocess.CompletedProcess(argv, 0, state["pids"], "")
        elif argv[1:3] == ["netns", "del"]:
            self.update(namespace=None, ns_table=False)
        elif argv[1:3] == ["link", "add"]:
            self.update(veth=True)
        elif argv[1:3] == ["link", "del"]:
            self.update(veth=False)
        elif argv[1:4] == ["-j", "link", "show"]:
            if not state["veth"]:
                return subprocess.CompletedProcess(argv, 1, "", "Cannot find device")
            mac = netns_recovery.peer_mac(state["generation"], namespace=False)
            return subprocess.CompletedProcess(argv, 0, json.dumps([{"address": mac}]), "")
        elif argv[-2:] == ["-f", "-"]:
            generation = re.search(r"counter myagent_([0-9a-f]{32})", input_text or "")[1]
            self.update(**{table: True, "generation": generation})
        elif argv[-5:-1] == ["-j", "list", "table", "inet"]:
            if not state[table]:
                return subprocess.CompletedProcess(argv, 1, "", "Error: No such file or directory")
            doc = {"nftables": [{"table": {"family": "inet", "name": argv[-1]}},
                                {"counter": {"family": "inet", "table": argv[-1],
                                             "name": f"myagent_{state['generation']}"}}]}
            return subprocess.CompletedProcess(argv, 0, json.dumps(doc), "")
        elif argv[1:4] == ["delete", "table", "inet"]:
            self.update(host_table=False)
        return subprocess.CompletedProcess(argv, 0, "", "")


def _domain(env: dict) -> list:
    if isinstance(env["boot"], OSError):
        raise env["boot"]
    return [env["boot"], [1, 11], [1, env["net"]], [1, 13]]


@pytest.fixture
def host(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    (root / "home").mkdir()
    native = _Native(root / "native.json")
    env = {"boot": "boot-a", "net": 12, "birth": 4242}
    monkeypatch.setattr(netns_recovery, "network_domain", lambda: _domain(env))
    monkeypatch.setattr(netns_recovery, "named_namespace_id", lambda name: native.state()["namespace"])
    monkeypatch.setattr(netns_recovery, "process_birth", lambda pid: env["birth"])
    return SimpleNamespace(root=root, lease_dir=root / "leases", native=native, env=env)


def _manager(host, runner=None) -> netns_egress.NetnsEgressManager:
    manager = netns_egress.NetnsEgressManager(
        config=NetnsEgressConfig(lease_dir=str(host.lease_dir)), runner=runner or host.native.runner,
        readiness_probe=lambda: READY, host_addrs_probe=lambda: "",
    )
    manager._native = True  # 原生分支照常执行，内核调用全部落到替身
    manager.set_gateway_maintenance(True)  # 待清理句柄只经 retry_pending 推进，不另起后台线程
    return manager


def _plan(host, *, network: bool = False, audit: bool = False) -> netns_egress.NetnsEgressPlan:
    config = NetnsEgressConfig(lease_dir=str(host.lease_dir))
    scope = ({"owner_id": "local/c2", "host_root": str(host.root / "home"), "attempt_id": "attempt-c2"}
             if audit else {})
    if network:
        return netns_egress.plan_netns_egress(NetworkEgressPolicy("public_only", source="explicit"),
                                              config=config, **scope)
    return netns_egress.plan_netns_egress(None, network_enabled=False, config=config, **scope)


def _provisioned(host, *, network: bool = False, audit: bool = False) -> netns_egress.NetnsEgressHandle:
    """完整下发后宿主停止：句柄不再收尾，原代意图和租约留在磁盘。"""
    handle = _manager(host).provision(_plan(host, network=network, audit=audit))
    handle._finalizer.detach()
    return handle


def _pre_identity(host, *, network: bool = False) -> dict:
    """用生产步骤写入身份发布前的原代意图，`ip netns add` 生效后宿主停止。"""
    lease = netns_egress.acquire_netns_subnet_lease(config=NetnsEgressConfig(lease_dir=str(host.lease_dir)),
                                                    host_addrs_probe=lambda: "")
    plan = replace(_plan(host, network=network), topology=lease.topology, explicit_topology=True)
    handle = netns_egress.NetnsEgressHandle(plan, ip_path="ip", nft_path="nft", runner=host.native.runner,
                                            timeout_seconds=1, subnet_lease=lease)
    handle._finalizer.detach()
    record = _manager(host)._prepare_recovery_intent(lease, handle)
    host.native.runner(["ip", "netns", "add", lease.topology.netns_name])
    return record


def _provision_until_host_exit(root: str, repo: str) -> None:
    """子进程入口：生产 provision 在 `ip netns add` 返回后、身份落盘前以 os._exit 结束，不运行任何收尾。"""
    import agent_py_agent

    if not Path(agent_py_agent.__file__).resolve().is_relative_to(Path(repo).resolve()):
        os._exit(3)
    native = _Native(Path(root) / "native.json", reset=False)
    netns_recovery.network_domain = lambda: _domain({"boot": "boot-a", "net": 12})
    netns_recovery.named_namespace_id = lambda name: native.state()["namespace"]
    netns_recovery.process_birth = lambda pid: 4242

    def runner(argv, **kwargs):
        result = native.runner(argv, **kwargs)
        if argv[1:3] == ["netns", "add"]:
            os._exit(HOST_EXIT)
        return result

    host = SimpleNamespace(root=Path(root), lease_dir=Path(root) / "leases", native=native)
    _manager(host, runner).provision(_plan(host))
    os._exit(4)


def _intents(host) -> list[Path]:
    return sorted((host.lease_dir / "cleanup").glob("*.json"))


def _record(host) -> dict:
    (path,) = _intents(host)
    return netns_recovery.read_intent(path)


def _lease_rows(host) -> list[str]:
    return sorted(json.loads((host.lease_dir / "leases.json").read_text()))


def _recover(host) -> dict[str, int]:
    host.native.calls.clear()
    return _manager(host).recover_pending(host.lease_dir, max_entries=16, deadline=time.monotonic() + 30)


def _deleted(host) -> list[list[str]]:
    return [argv for argv in host.native.calls if {"del", "delete"} & set(argv)]


def _assert_retained(host, *, namespace=NS_ID) -> None:
    assert _deleted(host) == []
    assert _lease_rows(host) == ["1"] and len(_intents(host)) == 1
    assert host.native.state()["namespace"] == namespace


def _probed_before_delete(host, name: str) -> bool:
    calls = host.native.calls
    return calls.index(["ip", "netns", "pids", name]) < calls.index(["ip", "netns", "del", name])


def _timeout_after_create(host, *, drop_reservation: bool = False):
    def runner(argv, **kwargs):
        result = host.native.runner(argv, **kwargs)
        if argv[1:3] == ["netns", "add"]:
            if drop_reservation:
                netns_egress._write_leases_file(host.lease_dir / "leases.json", {})
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout") or 1)
        return result

    return runner


# ---- 收敛 ----

def test_host_exit_between_netns_add_and_identity_publication_converges(host):
    gil = [] if getattr(sys, "_is_gil_enabled", lambda: True)() else ["-X", "gil=0"]
    proc = subprocess.run([sys.executable, *gil, "-c", _CHILD, str(host.root), str(ROOT)],
                          cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert proc.returncode == HOST_EXIT, proc.stderr[-2000:]
    record = _record(host)
    assert record["namespace_id"] is None and not record["provisioned"]
    assert host.native.state()["namespace"] == NS_ID and _lease_rows(host) == ["1"]

    host.env["birth"] = None  # 子进程已回收：出生信息不可读时由内核退出状态判定
    assert _recover(host) == COMPLETED
    assert _probed_before_delete(host, record["topology"]["netns_name"])
    assert host.native.state()["namespace"] is None and _lease_rows(host) == [] and _intents(host) == []


def test_netns_add_timeout_adopts_created_namespace_in_process(host):
    manager = _manager(host, _timeout_after_create(host))
    with pytest.raises(netns_egress.NetnsEgressError):
        manager.provision(_plan(host))
    name = next(argv[3] for argv in host.native.calls if argv[1:3] == ["netns", "add"])
    assert _probed_before_delete(host, name)
    assert host.native.state()["namespace"] is None and _lease_rows(host) == [] and _intents(host) == []
    assert manager.active_count() == 0 and not manager._pending


def test_cross_boot_finalized_intent_converges(host):
    handle = _provisioned(host)
    handle._publish_final_audit()  # 审计截点已发布，删除内核对象前宿主停止
    assert _record(host)["audit_finalized"]
    host.native.restart_host()
    host.env["boot"] = "boot-b"
    assert _recover(host) == COMPLETED
    assert _deleted(host) == [] and _lease_rows(host) == [] and _intents(host) == []


def test_cross_boot_pre_identity_intent_converges(host):
    _pre_identity(host)
    host.native.restart_host()
    host.env["boot"] = "boot-b"
    assert _recover(host) == COMPLETED
    assert _deleted(host) == [] and _lease_rows(host) == [] and _intents(host) == []


@pytest.mark.parametrize("network", [False, True])
def test_cross_boot_running_attempt_converges_and_replays_spooled_audit(host, monkeypatch, network):
    handle = _provisioned(host, network=network, audit=True)
    table = handle.topology.table_name

    def counters(packets):
        rule = {"family": "inet", "table": table, "chain": "output", "handle": 7,
                "comment": f"{netns_egress._AUDIT_COMMENT_PREFIX}deny:NETWORK_DENIED:default",
                "expr": [{"counter": {"packets": packets, "bytes": packets * 60}}]}
        return lambda _handle: {"nftables": [{"table": {"family": "inet", "name": table}}, {"rule": rule}]}

    assert handle.flush_netns_audit(counter_source=counters(3))["emitted"] == 1
    original = EgressAuditStore.append_netns_counter_batch
    unavailable = {"active": True}

    def append(store, generation, batch):
        if unavailable["active"]:
            raise OSError("audit store unavailable")
        return original(store, generation, batch)

    monkeypatch.setattr(EgressAuditStore, "append_netns_counter_batch", append)
    assert handle.flush_netns_audit(counter_source=counters(5))["errors"] == 1
    spool = handle._spool_path
    assert spool.exists()  # 冻结批次只留在本地，随后宿主停止并重启
    unavailable["active"] = False
    host.native.restart_host()
    host.env["boot"] = "boot-b"

    assert _recover(host) == COMPLETED
    assert _deleted(host) == [] and _lease_rows(host) == [] and _intents(host) == [] and not spool.exists()
    entries = EgressAuditStore(host.root / "home").page(owner_id="local/c2")["entries"]
    packets = sorted(entry.get("packets") or (entry.get("payload") or {}).get("packets") for entry in entries)
    assert packets == [2, 3]


# ---- 保留 ----

def test_live_producer_keeps_pre_identity_intent(host):
    _pre_identity(host)
    assert _recover(host) == DEFERRED
    _assert_retained(host)


def test_same_boot_namespace_domain_mismatch_keeps_intent(host):
    _pre_identity(host)
    host.env.update(birth=4343, net=99)
    assert _recover(host) == DEFERRED
    _assert_retained(host)


def test_processes_in_namespace_block_adoption(host):
    _pre_identity(host)
    host.env["birth"] = 4343
    host.native.update(pids="42\n")
    assert _recover(host) == DEFERRED
    _assert_retained(host)


@pytest.mark.parametrize("tagged", ["ns_table", "veth", "host_table"])
def test_tagged_kernel_objects_block_adoption(host, tagged):
    record = _pre_identity(host, network=True)
    host.env["birth"] = 4343
    host.native.update(**{tagged: True, "generation": record["generation"]})
    assert _recover(host) == DEFERRED
    _assert_retained(host)


def test_adoption_requires_reservation_row(host):
    _pre_identity(host)
    host.env["birth"] = 4343
    netns_egress._write_leases_file(host.lease_dir / "leases.json", {})
    assert _recover(host) == DEFERRED
    assert _deleted(host) == [] and len(_intents(host)) == 1 and host.native.state()["namespace"] == NS_ID


@pytest.mark.parametrize("blocker", ["processes", "reservation"])
def test_netns_add_timeout_keeps_namespace_while_adoption_is_unproven(host, blocker):
    if blocker == "processes":
        host.native.update(pids="42\n")
    manager = _manager(host, _timeout_after_create(host, drop_reservation=blocker == "reservation"))
    with pytest.raises(netns_egress.NetnsEgressError):
        manager.provision(_plan(host))
    (handle,) = list(manager._pending)
    manager.retry_pending(max_entries=4, deadline=time.monotonic() + 30)
    assert handle.teardown().errors == ("NETNS_EXIT_NOT_CONFIRMED",)
    assert _deleted(host) == [] and host.native.state()["namespace"] == NS_ID
    assert _record(host)["namespace_id"] is None
    if blocker == "processes":
        host.native.update(pids="")
        manager.retry_pending(max_entries=4, deadline=time.monotonic() + 30)
        assert handle.torn_down and host.native.state()["namespace"] is None
        assert _lease_rows(host) == [] and _intents(host) == []


@pytest.mark.parametrize("present", ["namespace", "stale_namespace", "veth", "host_table", "pre_identity_namespace"])
def test_objects_present_after_boot_change_keep_intent(host, present):
    if present == "pre_identity_namespace":
        _pre_identity(host)
    else:
        _provisioned(host, network=True)
    generation = host.native.state()["generation"]
    host.native.restart_host()
    host.env["boot"] = "boot-b"
    if present in ("namespace", "pre_identity_namespace"):
        host.native.update(namespace=NS_ID)
    elif present == "stale_namespace":
        host.native.update(namespace=STALE_NS_ID)
    else:
        host.native.update(**{present: True, "generation": generation})
    assert _recover(host) == DEFERRED
    assert _deleted(host) == [] and _lease_rows(host) == ["1"] and len(_intents(host)) == 1


def test_same_boot_provisioned_intent_without_namespace_keeps_deferring(host):
    _provisioned(host)
    host.env["birth"] = 4343
    host.native.update(namespace=None, ns_table=False)  # 同一启动内对象在原代之外消失，计数无从收口
    assert _recover(host) == DEFERRED
    assert _lease_rows(host) == ["1"] and len(_intents(host)) == 1


@pytest.mark.parametrize("recorded", [
    "missing", None, "boot-a", ["boot-a"], ["", [1, 11], [1, 12], [1, 13]], [123, [1, 11], [1, 12], [1, 13]],
    [None, [1, 11], [1, 12], [1, 13]], ["boot-a", [1], [1, 12], [1, 13]], ["boot-a", [1, "11"], [1, 12], [1, 13]],
])
def test_malformed_recorded_domain_stays_deferred(host, recorded):
    _provisioned(host)
    host.native.restart_host()
    host.env.update(boot="boot-b", birth=4343)
    (path,) = _intents(host)
    record = netns_recovery.read_intent(path)
    if recorded == "missing":
        del record["domain"]
    else:
        record["domain"] = recorded
    netns_recovery.write_intent(path, record)
    assert not netns_recovery.boot_changed(record) and not netns_recovery.producer_has_exited(record)
    assert _recover(host) == DEFERRED
    assert _deleted(host) == [] and _lease_rows(host) == ["1"] and len(_intents(host)) == 1


@pytest.mark.parametrize("current", ["", None, OSError("boot id unavailable")])
def test_unknown_current_boot_stays_deferred(host, current):
    _provisioned(host)
    record = _record(host)
    host.env["boot"] = "boot-b"
    assert netns_recovery.boot_changed(record)  # 两侧启动标识都已知且不同才算跨启动
    host.native.restart_host()
    host.env.update(boot=current, birth=4343)
    assert not netns_recovery.boot_changed(record) and not netns_recovery.producer_has_exited(record)
    assert _recover(host) == DEFERRED
    assert _deleted(host) == [] and _lease_rows(host) == ["1"] and len(_intents(host)) == 1
