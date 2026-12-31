"""用临时 owner 目录、固定前任代次和虚拟墙钟验证接班；不访问真实进程。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import daemon_metadata, restart_service
from agent_py_agent.agent.gateway_parts.gateway_state_bounds import refs_digest
from agent_py_agent.agent.gateway_parts.inbox_fairness import GatewayInboxPolicy
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.runtime_paths import resolve_runtime_paths_for_agent
from agent_py_agent.cli import gateway_restart_handover as handover

_KINDS = ("checkpoint", "155d6e71a-clean", "legacy")


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "clock-fixture")],
                ids=["local-main", "feishu-user"])
def host(tmp_path, request, monkeypatch):
    home = home_paths_with_owner(home_paths(tmp_path), resolve_owner_home(tmp_path, request.param))
    root = resolve_runtime_paths_for_agent(SimpleNamespace(), tmp_path, home).paths["gateway_workspace"]
    root.mkdir(parents=True)
    paths = gateway_paths_from_root(root, inbox_policy=GatewayInboxPolicy(0, 0, 0, 0))
    identity = {"pid": 27, "host_id": "clock-host", "start_time": 1100}
    state = SimpleNamespace(paths=paths, path=restart_service.restart_completed_path(paths),
                            identity=identity, now=2000.0, observations=[])

    def exited(observed):
        assert observed == identity
        state.observations.append("generation")
        return False

    def legacy_exited(pid):
        assert pid == identity["pid"]
        state.observations.append("pid")
        return False

    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", exited)
    monkeypatch.setattr(handover, "is_pid_alive", legacy_exited)
    monkeypatch.setattr(restart_service, "time", SimpleNamespace(time=lambda: state.now))
    return state


def _publish(host, kind, stamp=2000.0):
    # 固定旧版 v1 写入字段，不依赖当前发布器。单阶段旧标记没有代次或收尾字段。
    pid = host.identity["pid"]
    marker = {"schema": "gateway_restart_completed.v1", "operation": "restart", "request_id": "clock-request",
              "old_pid": pid, "old_process_started_at": 1200.0, "drained_at": stamp, "active_turns_at_exit": 0}
    if kind != "legacy":
        cleanup = {"pid": pid, "status": "clean_drain", "drain_complete": True, "handover_allowed": True}
        marker.update(target_pid=pid, target_process_identity=host.identity, old_process_identity=host.identity,
                      cleanup_result=cleanup)
        if kind == "checkpoint":
            refs = [{"lane": "clock-lane", "resume": True}]
            marker.update(operation="stop_for_update", update_policy="gateway_update_checkpoint.v1",
                          update_resume_refs=refs)
            cleanup.update(status="update_checkpoint", predecessor_exit_required=True,
                           checkpoint_count=len(refs), checkpoint_digest=refs_digest(refs))
            write_json_file_atomic(host.paths.state, {
                "restart_request_id": marker["request_id"], "pid": pid, "process_identity": host.identity,
                "started_at": marker["old_process_started_at"], "cleanup_result": cleanup,
            })
    write_json_file_atomic(host.path, marker)
    return marker


@pytest.mark.parametrize("kind", _KINDS)
@pytest.mark.parametrize("step", [0.5, 30.0, 60.0])
def test_successor_accepts_bounded_clock_step_once(host, kind, step):
    marker = _publish(host, kind)
    host.now -= step
    assert handover.take_restart_marker(host.paths) == marker
    if kind == "checkpoint":
        assert host.path.exists()  # 交接点留给恢复完成后的消费。
        assert restart_service.consume_restart_marker(
            host.paths, old_pid_alive=handover.is_pid_alive, expected_marker=marker, now=host.now,
        ) == marker
    assert host.observations == ["pid" if kind == "legacy" else "generation"] * 2
    assert not host.path.exists()
    assert handover.take_restart_marker(host.paths) is None


@pytest.mark.parametrize("kind", _KINDS)
def test_future_clock_limit_is_inclusive_even_for_checkpoint(host, kind, caplog):
    marker = _publish(host, kind)
    host.now -= 60.001
    before = host.path.read_bytes()
    assert handover.take_restart_marker(host.paths) is None
    assert "drained_at_too_far_in_future" in caplog.text
    assert host.path.read_bytes() == before
    host.now = marker["drained_at"] - 60
    assert handover.take_restart_marker(host.paths, consume=False) == marker


@pytest.mark.parametrize("kind", _KINDS)
def test_clock_allowance_does_not_extend_age_ttl(host, kind):
    marker = _publish(host, kind)
    host.now += 600
    assert handover.take_restart_marker(host.paths, consume=False) == marker
    host.now += 0.001
    expected = marker if kind == "checkpoint" else None
    assert handover.take_restart_marker(host.paths, consume=False) == expected
    assert host.path.exists()


@pytest.mark.parametrize("stamp", [float("inf"), float("-inf"), float("nan"), 0, -1, True])
def test_invalid_drain_times_never_select_checkpoint(host, stamp):
    _publish(host, "checkpoint", stamp)
    assert handover.take_restart_marker(host.paths) is None
    assert host.path.exists()


def test_fresh_and_earlier_checkpoint_observations_remain_distinct(host):
    marker = _publish(host, "checkpoint")
    assert handover.take_restart_marker(host.paths) == marker
    assert host.observations == ["generation"] and host.path.exists()

    boot = SimpleNamespace(restart_marker=marker, process_started_at=host.now)
    context = handover.GatewayRunContext(None, host.paths, host.path, startup_recovery=SimpleNamespace(launch=boot))
    assert handover.take_restart_marker(context) == marker
    assert host.observations == ["generation", "generation"] and host.path.exists()
    replacement = {**marker, "request_id": "another-clock-request"}
    write_json_file_atomic(host.path, replacement)
    with pytest.raises(RuntimeError, match="交接标记已变更"):
        handover.take_restart_marker(context)
    assert host.path.exists()
