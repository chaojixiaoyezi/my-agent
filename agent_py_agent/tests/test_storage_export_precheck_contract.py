"""只验停前判定及原服务恢复清单；不盘点主机，不调用 CLI、服务或存储。"""
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.common.runtime_process_discovery import FenceResult, RuntimeProcess
from agent_py_agent.cli import storage_export as cli

_VERSION = Path("release")
_SELF = RuntimeProcess(11, 4_000_000_000, _VERSION, "target", "exec_path")


def _member(pid):
    return cli._ServiceIdentity(pid, "test", f"2:{pid:06d}", -2_000_000_000 + pid * 1_000)


def _target(member):
    return RuntimeProcess(member.pid, _SELF.start_ns + member.relative_ns, _VERSION, "target", "exec_path")


def _decide(result, members=()):
    return cli._precheck(result, _VERSION, _SELF.pid, members)


def test_only_the_recorded_services_and_the_exporter_are_expected():
    members = (_member(12), _member(13), _member(14))
    scan = FenceResult("ready", targets=(*map(_target, members), _SELF), foreign_python=((15, 123),))
    assert _decide(scan, members) == (_SELF, "")
    assert _decide(FenceResult("ready", targets=(_SELF,))) == (_SELF, "")


def test_service_must_be_the_same_generation_on_the_inventory_clock():
    gateway = cli._ServiceIdentity(12, "test", 125, -1_750_000_000)
    process = RuntimeProcess(12, 2_250_000_000, _VERSION, "target", "exec_path")
    scan = FenceResult("ready", targets=(_SELF, process))
    assert _decide(scan, (gateway,)) == (_SELF, "")
    previous = cli._ServiceIdentity(12, "test", 124, -1_760_000_000)
    assert _decide(scan, (previous,))[0] is None


def test_open_session_and_previous_version_are_explained_without_identifiers():
    current = FenceResult("ready", targets=(_SELF, _target(_member(12))))
    old = RuntimeProcess(14, 123, _VERSION, "old_runtime", "started_before_release")
    previous = FenceResult("old_runtime_alive", old=(old,), targets=(_SELF,))
    for result, detail in ((current, "当前版本"), (previous, "版本未核实")):
        accepted, notice = _decide(result)
        assert accepted is None and detail in notice and "管理员" in notice
        assert not any(value in notice for value in ("release", "exec_path", "started_before_release"))


def test_incomplete_inventory_and_unconfirmed_service_remain_undecided():
    for result in (FenceResult("visibility_unknown"), FenceResult("ready", targets=(_SELF,))):
        accepted, notice = _decide(result, (_member(12),))
        assert accepted is None and "核实" in notice


def test_a_process_nobody_can_place_is_named():
    accepted, notice = _decide(FenceResult("visibility_unknown", targets=(_SELF,), unclear=(41,)))
    assert accepted is None and notice.endswith("没认清的进程：PID 41。")


def test_restore_plan_is_limited_to_the_original_roles_and_channel():
    paths = SimpleNamespace(pid=Path("gateway.pid"), adapter_pid=Path("adapter.pid"),
                            supervisor_pid=Path("supervisor.pid"))
    services = cli._Services(paths, None, _member(12), channel="feishu",
                             adapter=_member(13), supervisor=_member(14))
    plan = services.restore_plan()
    assert [name for name, _, _ in plan] == ["网关", "适配器", "监护"]
    assert plan[1][2][-1] == "feishu"
    partial = cli._Services(paths, None, None, channel="feishu", adapter=_member(13))
    assert partial.restore_plan() == [plan[1]]
    assert cli._Services(paths, None, None).restore_plan() == []
