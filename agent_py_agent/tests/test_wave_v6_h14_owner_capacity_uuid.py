"""预约的创建者域须跨主机名变化稳定，旧预约只能凭同一进程域的退出证据回收。"""

import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import daemon_metadata
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.test_wave_p_owner_capacity_cursor import _project, _write_reservations


def _domain(source, namespace):
    return hashlib.sha256(os.fsencode(f"{source}\0{namespace}")).hexdigest()


def _exited_creator(project):
    # 子进程经正式入口持久化自己的 PID 和出生值，再退出且不结清预约。
    program = """\
import json, sys
from pathlib import Path
from types import SimpleNamespace
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
workspace, owner = map(Path, sys.argv[1:])
manager = SimpleNamespace(workspace=workspace, owner_workspace_dir=owner,
                          persistence=SimpleNamespace(run_index=oc.SubagentRunIndex(workspace), open_subagent_stores=lambda: None))
tokens = {}
for name in ("stable", "old-start", "old-current", "foreign"):
    decision = oc.reserve_owner_batch(manager, count=1, run_ids=[name], caps={"owner": 4}, now=1000)
    assert decision.admitted
    tokens[name] = decision.reservation.reservation_id
print(json.dumps(tokens))
"""
    output = subprocess.run([sys.executable, "-c", program, str(project.workspace), str(project.owner_workspace_dir)],
                            capture_output=True, text=True, check=True, timeout=30)
    return json.loads(output.stdout)


@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_h14")],
                         ids=["local-main", "feishu-scoped"])
@pytest.mark.parametrize("project_state", ["missing", "changed-generation"])
def test_exited_creator_releases_only_local_slots_after_hostname_change(tmp_path, monkeypatch, identity, project_state):
    owner = ensure_owner_home(tmp_path / "host", identity)
    project = _project(owner, "previous")
    requester = _project(owner, "requester")
    directory = oc.owner_capacity_dir(project)
    generation = oc._index_generation(project.persistence.run_index)
    tokens = _exited_creator(project)
    rows = oc._read_ledger(directory)["reservations"]
    assert {row["creator_domain"] for row in rows.values()} == {oc._reservation_creator_domain()}

    namespace = os.readlink("/proc/self/ns/pid") if sys.platform == "linux" else ""
    before, after = socket.gethostname(), "h14-after-network-change"
    # 两行使用升级前原样的 hostname + NUL + namespace 编码，外机行保留同一个真实已退出 PID。
    for key, hostname in (("old-start", before), ("old-current", after), ("foreign", "other-h14-host")):
        rows[tokens[key]]["creator_domain"] = _domain(hostname, namespace)
    _write_reservations(directory, rows)
    monkeypatch.setattr(socket, "gethostname", lambda: after)
    project.workspace.rename(owner.root / "previous-generation")
    if project_state == "changed-generation":
        requester = _project(owner, "previous")
        assert oc._index_generation(requester.persistence.run_index) != generation

    decision = oc.reserve_owner_batch(requester, count=1, run_ids=["replacement"], caps={"owner": 4}, now=1301)
    assert decision.admitted and decision.reclaimed == 3
    assert decision.owner_active == decision.reserved == 1
    remaining = oc._read_ledger(directory)["reservations"]
    assert set(remaining) == {tokens["foreign"], decision.reservation.reservation_id}
    assert remaining[tokens["foreign"]] == rows[tokens["foreign"]]
    if project_state == "missing":
        assert not project.workspace.exists()


def test_stable_source_is_observed_once_on_concurrent_first_use(monkeypatch):
    host = ["startup"]
    monkeypatch.setattr(socket, "gethostname", lambda: host[0])
    monkeypatch.setattr(oc, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(oc, "_reservation_host", oc._ReservationHostDomain(host[0]))
    calls = []
    started, release = threading.Event(), threading.Event()
    barrier = threading.Barrier(8)

    def stable_source(*, read_macos_uuid):
        calls.append(None)
        started.set()
        assert release.wait(5)
        return "hardware-uuid"

    def read_domain():
        barrier.wait(5)
        return oc._reservation_creator_domain()

    monkeypatch.setattr(oc.host_identity, "stable_host_source", stable_source)
    with ThreadPoolExecutor(8) as executor:
        reads = [executor.submit(read_domain) for _ in range(8)]
        try:
            assert started.wait(5)
            host[0] = "renamed"
        finally:
            release.set()
        assert {read.result() for read in reads} == {_domain("hardware-uuid", "")}
    assert oc._reservation_creator_domain() == _domain("hardware-uuid", "")
    assert len(calls) == 1


def test_hostname_fallback_and_pid_namespace_isolation(monkeypatch):
    host, namespace = ["startup"], ["pid:[100]"]
    monkeypatch.setattr(socket, "gethostname", lambda: host[0])
    monkeypatch.setattr(oc, "sys", SimpleNamespace(platform="linux"))
    readlink = os.readlink

    def read_namespace(path):
        if path != "/proc/self/ns/pid":
            return readlink(path)
        if namespace[0] is None:
            raise FileNotFoundError(path)
        return namespace[0]

    monkeypatch.setattr(os, "readlink", read_namespace)
    monkeypatch.setattr(oc.host_identity, "stable_host_source", lambda *, read_macos_uuid: "")
    monkeypatch.setattr(oc, "_reservation_host", oc._ReservationHostDomain(host[0]))
    old = oc._reservation_creator_domain()
    assert old == _domain("startup", namespace[0])
    host[0] = "renamed"
    assert oc._reservation_creator_domain() == old

    def gone(pid, sig):
        raise ProcessLookupError(pid)

    monkeypatch.setattr(os, "kill", gone)
    monkeypatch.setattr(oc, "windows_process_alive", lambda pid: False)
    assert oc._reservation_creator_gone({"pid": 100, "creator_domain": old})
    assert oc._reservation_creator_gone({"pid": 100, "creator_domain": _domain("renamed", namespace[0])})
    namespace[0] = "pid:[200]"
    monkeypatch.setattr(oc, "_reservation_host", oc._ReservationHostDomain(host[0]))
    assert oc._reservation_creator_domain() == _domain("renamed", namespace[0])
    assert not oc._reservation_creator_gone({"pid": 100, "creator_domain": old})
    assert not oc._reservation_creator_gone({"pid": 100, "creator_domain": _domain("renamed", "pid:[100]")})
    namespace[0] = None
    monkeypatch.setattr(oc, "_reservation_host", oc._ReservationHostDomain(host[0]))
    assert not oc._reservation_creator_domain()
    assert not oc._reservation_creator_gone({"pid": 100, "creator_domain": _domain("renamed", "")})


def test_unverified_identity_never_probes_pid(monkeypatch):
    def unexpected(pid, sig=None):
        pytest.fail(f"未核对创建者域就查询了 PID {pid}")

    monkeypatch.setattr(os, "kill", unexpected)
    monkeypatch.setattr(oc, "windows_process_alive", unexpected)
    for domain in (None, "", "malformed", "f" * 64, [], {}, 12):
        assert not oc._reservation_creator_gone({"pid": 123, "creator_domain": domain})
    for pid in (None, 0, -1, True, "123"):
        assert not oc._reservation_creator_gone({"pid": pid, "creator_domain": oc._reservation_creator_domain()})


def test_legacy_startup_domain_survives_delayed_capacity_import():
    program = """\
import hashlib, os, socket, sys
socket.gethostname = lambda: "gateway-start"
from agent_py_agent.agent.gateway_parts import daemon_metadata
assert "agent_py_agent.agent.subagents.services.persistence.owner_capacity" not in sys.modules
socket.gethostname = lambda: "renamed-before-capacity-import"
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
def exited(pid, sig):
    raise ProcessLookupError(pid)
os.kill = exited
oc.windows_process_alive = lambda pid: False
namespace = os.readlink("/proc/self/ns/pid") if sys.platform == "linux" else ""
legacy = hashlib.sha256(os.fsencode("gateway-start") + bytes(1) + os.fsencode(namespace)).hexdigest()
assert oc._reservation_creator_gone({"pid": 123, "creator_domain": legacy})
"""
    subprocess.run([sys.executable, "-c", program], check=True, timeout=15)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="需要真正的 POSIX fork")
def test_fork_observes_child_domain_even_if_parent_holds_initialization_lock():
    program = """\
import os, socket
socket.gethostname = lambda: "parent-start"
from agent_py_agent.agent.subagents.services.persistence import owner_capacity as oc
oc.host_identity.stable_host_source = lambda *, read_macos_uuid: ""
parent_domain = oc._reservation_creator_identity(os.getpid())[0]
socket.gethostname = lambda: "child-start"
with oc._reservation_host._lock:
    child = os.fork()
    if child == 0:
        observed = oc._reservation_creator_identity(os.getpid())[0]
        os._exit(0 if observed and observed != parent_domain else 1)
assert os.waitpid(child, 0)[1] == 0
"""
    subprocess.run([sys.executable, "-c", program], check=True, timeout=15)


def test_uuid_probe_rejects_an_unbounded_native_timeout(monkeypatch):
    def unexpected(library):
        pytest.fail("零 timespec 会使 gethostuuid 无限等待")

    monkeypatch.setattr(oc.host_identity.ctypes, "CDLL", unexpected)
    assert oc.host_identity.macos_platform_uuid(0) == ""


def test_gateway_keeps_machine_id_digest_and_cache(tmp_path, monkeypatch):
    machine_id = tmp_path / "machine-id"
    machine_id.write_text("host-one\n")
    monkeypatch.setattr(daemon_metadata, "_MACHINE_ID_PATHS", (machine_id,))
    parts = ["host-one"]
    try:
        parts.append(os.readlink("/proc/self/ns/pid"))
    except OSError:
        pass
    expected = hashlib.sha256("\n".join(parts).encode()).hexdigest()[:32]
    daemon_metadata._cached_process_host_id.cache_clear()
    try:
        assert daemon_metadata._stable_host_source() == "host-one"
        assert daemon_metadata.process_host_id() == expected
        machine_id.write_text("host-two\n")
        assert daemon_metadata._stable_host_source() == "host-two"
        assert daemon_metadata.process_host_id() == expected
    finally:
        daemon_metadata._cached_process_host_id.cache_clear()
