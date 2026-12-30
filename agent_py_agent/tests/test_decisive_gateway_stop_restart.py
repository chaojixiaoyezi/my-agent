"""果断停止/重启与启动续跑。

默认 `gateway restart` 先停后起（kill=True、保留托管后台进程）、默认 `gateway stop` 超时即强制结束，普通停止立即中断在跑回合；
fast 计划重启到期仍有执行中工具或后台片时带未结事实强制交接。被宿主停机打断的回合（停在模型等待或工具上）不写终态，
由下一代 Gateway 启动恢复重排续跑，TUI（local/main）与飞书 per-user owner 同一规则。`--drain`、graceful 与 stop_for_update
仍按原合同排空超时即取消；用户停止、未确认写入与非计划续跑上限照旧 fail-closed，已提交的终态不重放。
"""
from __future__ import annotations

import itertools
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.backends import gateway_helpers, http
from agent_py_agent.agent.concurrency import restart_gate
from agent_py_agent.agent.contracts import model_call_ledger
from agent_py_agent.agent.conversation import background_shutdown as background_shutdown_module
from agent_py_agent.agent.conversation import decision_policy, store_claims
from agent_py_agent.agent.conversation.background_shutdown import (
    BackgroundShutdown,
    BackgroundSlice,
)
from agent_py_agent.agent.gateway_parts import (
    daemon_control,
    daemon_metadata,
    queue_service,
    read_json_file,
    recover_gateway_processing_requests,
    request_worker,
    restart_service,
)
from agent_py_agent.agent.gateway_parts.io import update_json_file_atomic, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths, gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery import MAX_UNPLANNED_RESUME_COUNT
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.request_continuation import (
    GatewayRequestContinuations,
    _record_model_wait,
    read_model_wait_closeout,
)
from agent_py_agent.agent.gateway_parts.request_worker import (
    _process_claimed_gateway_request_path_steps,
)
from agent_py_agent.agent.gateway_parts.restart_service import HOSTING_GATEWAY_PID_ENV
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.config import load_config
from agent_py_agent.agent.settings.model_profiles import (
    execute_model_profile_operation,
    model_profiles_path,
    read_model_profiles,
)
from agent_py_agent.agent.settings.parameter_registry import parameter_registry
from agent_py_agent.agent.tooling._filesystem_list import ListFilesTool
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.cli import gateway_process
from agent_py_agent.cli import gateway_restart_handover as handover
from agent_py_agent.cli.models import GatewayRunCleanupRequest
from agent_py_agent.cli.parser import build_parser
from agent_py_agent.tests._restart_marker import consume_for_generation
from agent_py_agent.tests.test_rework_restart_parked_turn_handover import (
    _context as _standalone_context,
)
from agent_py_agent.tests.test_rework_restart_parked_turn_handover import _standalone
from agent_py_agent.tests.test_shutdown_turn_resume import _SR_PROFILE_ID, _real_agent, _reply
from agent_py_agent.tests.test_w3_bulkhead_effect_and_im_deferral import _seed_runtime_attempt
from agent_py_agent.tests.test_wave_s_graceful_shutdown_drain import _OWNER_KEYS, _Clock, _Thread

# 线程、子进程与轮询等待的上界（秒），只作失败兜底；正常路径由事件立即唤醒。
_WAIT = 30
_PID = 4242
_FEISHU_USER = "ou-decisive-restart"
_SUCCESSOR_TEXT = "RESUMED 续跑完成"
_PACKAGED_CONFIG = Path(__file__).resolve().parents[1] / "config" / "agent_config.yaml"


@pytest.fixture(autouse=True)
def _isolated_process_state(monkeypatch):
    # 真实停机收尾会关模型准入、置宿主关闭标记、关工具关口；逐例复位，用例之间互不影响。
    monkeypatch.setattr(model_call_ledger, "_ADMISSION_REGISTRY", model_call_ledger._ModelCallAdmissionRegistry())
    monkeypatch.setattr(decision_policy, "_HOST_SHUTDOWN", False)
    restart_service.reset_restart_drain_state()
    yield
    restart_service.reset_restart_drain_state()


def _wait_for(check, label: str) -> None:
    deadline = time.monotonic() + _WAIT
    while not check():
        assert time.monotonic() < deadline, label
        time.sleep(0.02)


def _cli_config(tmp_path: Path) -> Path:
    path = tmp_path / "agent_config.yaml"
    path.write_text(f'model_backend: echo\nmy_agent_home: "{tmp_path / "home"}"\n', encoding="utf-8")
    return path


def _cli_args(tmp_path: Path, *argv: str):
    return build_parser().parse_args(["--config", str(_cli_config(tmp_path)), "gateway", *argv])


# ---------------------------------------------------------------- 1. 终端 restart：默认果断先停后起，--drain 才走安全重启


def _restart_cli(tmp_path, monkeypatch, argv, *, safe_code=0):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    agent = SimpleNamespace(config=SimpleNamespace())
    calls = []
    monkeypatch.setattr(gateway_process, "make_lightweight_cli_agent_context", lambda *_args, **_kwargs: agent)
    monkeypatch.setattr(gateway_process, "gateway_paths", lambda _agent: paths)
    monkeypatch.setattr(gateway_process, "safe_restart_from_cli",
                        lambda *args: calls.append(("safe", args)) or safe_code)
    monkeypatch.setattr(gateway_process, "cmd_gateway_stop", lambda args: calls.append(("stop", args)) or 0)
    monkeypatch.setattr(gateway_process, "cmd_gateway_start", lambda args: calls.append(("start", args)) or 0)
    code = gateway_process.cmd_gateway_restart(_cli_args(tmp_path, "restart", *argv))
    return code, calls, agent, paths


@pytest.mark.parametrize("argv,timeout,ready", [
    ([], None, None),
    (["--force"], None, None),
    (["--drain", "--force"], None, None),
    (["--timeout", "7"], 7.0, 7.0),
    (["--timeout", "7", "--ready-timeout", "42"], 7.0, 42.0),
])
def test_default_restart_stops_decisively_then_starts(tmp_path, monkeypatch, argv, timeout, ready):
    code, calls, _agent, _paths = _restart_cli(tmp_path, monkeypatch, argv)

    assert code == 0
    assert [name for name, _ in calls] == ["stop", "start"], "默认、--force 与 --drain --force 都不走安全重启"
    stop, start = calls[0][1], calls[1][1]
    assert (stop.kill, stop.stop_background, stop.timeout, stop.background_timeout) == (True, False, timeout, None)
    assert getattr(stop, "drain", False) is False and stop.reason == "gateway restart"
    assert (start.force, start.ready_timeout) == (False, ready)  # 不二次强停接班者


@pytest.mark.parametrize("safe_code", [0, 2])
def test_explicit_drain_restart_uses_safe_restart_only(tmp_path, monkeypatch, safe_code):
    code, calls, agent, paths = _restart_cli(tmp_path, monkeypatch, ["--drain"], safe_code=safe_code)

    assert code == safe_code
    assert calls == [("safe", (agent, paths, None))], "--drain 沿原安全重启（冷却、防循环、排空），不另起先停后起"


def test_drain_restart_starts_when_gateway_is_not_running(tmp_path, monkeypatch):
    code, calls, _agent, _paths = _restart_cli(tmp_path, monkeypatch, ["--drain"], safe_code=None)

    assert code == 0 and [name for name, _ in calls] == ["safe", "stop", "start"]


@pytest.mark.parametrize("argv", [[], ["--drain"]])
def test_retired_gateway_guard_refuses_restart_before_any_stop(tmp_path, monkeypatch, argv):
    monkeypatch.setattr(gateway_process, "_refuse_retired_gateway_replacement", lambda _paths: True)

    code, calls, _agent, _paths = _restart_cli(tmp_path, monkeypatch, argv)

    assert code == 2 and calls == []


# ---------------------------------------------------------------- 2. 终端 stop：默认超时即强制结束，--drain 仍不强杀


def _stop_cli(tmp_path, monkeypatch, argv, *, exits):
    """真实 cmd_gateway_stop 与停止请求文件；只替换进程查询、等待与信号。exits 依次给出每次等待进程退出的结果。"""
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir(parents=True)
    agent = SimpleNamespace(config=AgentConfig())
    waits, terminated = [], []
    outcomes = iter(exits)
    monkeypatch.delenv(HOSTING_GATEWAY_PID_ENV, raising=False)
    identity = {"host_id": "fixture", "pid": _PID, "start_time": "old"}
    paths.pid.write_text(json.dumps({**identity, "kind": "my-agent-gateway"}))
    monkeypatch.setattr(daemon_control, "build_process_identity", lambda pid: identity)
    monkeypatch.setattr(daemon_control, "process_identity_is_live", lambda value: value == identity)
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda value: value == identity)
    monkeypatch.setattr(gateway_process, "make_lightweight_cli_agent_context", lambda *_args, **_kwargs: agent)
    monkeypatch.setattr(gateway_process, "gateway_paths", lambda _agent: paths)
    monkeypatch.setattr(gateway_process, "_background_processes_for_stop", lambda _agent: ([], []))
    monkeypatch.setattr(gateway_process, "get_running_pid", lambda _path, **kw: _PID)
    monkeypatch.setattr(gateway_process, "wait_for_pid_exit",
                        lambda pid, timeout: waits.append((pid, timeout)) or next(outcomes))
    monkeypatch.setattr(gateway_process, "terminate_pid", terminated.append)
    code = gateway_process.cmd_gateway_stop(_cli_args(tmp_path, "stop", *argv))
    return code, waits, terminated, paths


@pytest.mark.parametrize("argv", [[], ["--kill"]])
def test_default_stop_escalates_to_force_kill_after_timeout(tmp_path, monkeypatch, argv):
    code, waits, terminated, paths = _stop_cli(tmp_path, monkeypatch, argv, exits=[False, True])

    assert code == 0, "超时后默认升级强制结束，不再以 2 退出把 Gateway 留在运行态"
    assert terminated == [_PID]
    assert waits[0] == (_PID, AgentConfig().gateway_stop_timeout), "等待预算取配置默认值"
    assert json.loads(paths.stop_request.read_text(encoding="utf-8"))["target_process"]["pid"] == _PID
    assert read_json_file(paths.state)["status"] == "killed"


def test_default_stop_reports_failure_when_forced_end_does_not_exit(tmp_path, monkeypatch, capsys):
    code, _waits, terminated, _paths = _stop_cli(tmp_path, monkeypatch, [], exits=[False, False])

    assert code == 2 and terminated == [_PID]
    assert "still running" in capsys.readouterr().err


def test_stop_that_exits_in_time_sends_no_signal(tmp_path, monkeypatch):
    code, waits, terminated, _paths = _stop_cli(tmp_path, monkeypatch, ["--timeout", "3"], exits=[True])

    assert (code, waits, terminated) == (0, [(_PID, 3.0)], [])


def test_drain_stop_keeps_its_no_force_contract(tmp_path, monkeypatch):
    monkeypatch.setattr(handover, "safe_stop_for_update", lambda *_args: 2)

    code, waits, terminated, paths = _stop_cli(tmp_path, monkeypatch, ["--drain"], exits=[])

    assert (code, waits, terminated) == (2, [], [])
    assert not paths.stop_request.exists()


# ---------------------------------------------------------------- 3. 配置单一来源：YAML、AgentConfig 与参数登记表同为 5 秒


def test_gateway_stop_timeout_default_is_five_seconds_in_every_source(monkeypatch):
    monkeypatch.delenv("AGENT_API_KEY", raising=False)
    spec = parameter_registry()["gateway_stop_timeout"]

    assert load_config(_PACKAGED_CONFIG).gateway_stop_timeout == AgentConfig().gateway_stop_timeout == spec.default == 5
    assert "5 秒" in spec.description


# ---------------------------------------------------------------- 4. 普通停止收尾：立即中断在跑回合，受停止预算约束


@pytest.mark.parametrize("owner", _OWNER_KEYS)
def test_normal_stop_cancels_active_turns_at_once_within_stop_budget(tmp_path, monkeypatch, owner):
    clock = _Clock()
    monkeypatch.setattr(gateway_process, "time", clock)
    admission = request_worker.GatewayAdmission()
    monkeypatch.setattr(request_worker, "admission", admission)
    assert admission.try_acquire(owner, 1, 1)
    stop = gateway_process._GatewayHostStop()
    seen = []

    def on_join(thread):
        # 请求循环据 cancel_active 选择 dispatcher.shutdown(cancel_active=...)；普通停止也立即中断在跑回合。
        seen.append((stop.is_set(), stop.cancel_active))
        admission.release(owner)
        thread.alive = False

    context = SimpleNamespace(agent=SimpleNamespace(config=SimpleNamespace()), paths=gateway_paths_from_root(tmp_path),
                              process_started_at=0, process_identity={})
    request = GatewayRunCleanupRequest(
        context, 123, stop, _Thread(clock), _Thread(clock, on_join=on_join), _Thread(clock), None,
    )
    for name, value in (("_cancel_active_decisions", Mock()), ("_mark_host_shutdown_executors", lambda: 0),
                        ("_record_surviving_background_sessions", lambda _request: 0),
                        ("_flush_decision_reach_counts", lambda: None), ("_write_gateway_heartbeat", Mock()),
                        ("_settle_interrupted_model_calls", lambda: 0)):
        monkeypatch.setattr(gateway_process, name, value)
    monkeypatch.setattr(restart_gate, "executing_tool_snapshot", lambda **_kwargs: [])
    monkeypatch.setattr(background_shutdown_module, "model_shutdown_blockers", lambda: [])

    report = gateway_process._cmd_gateway_run_cleanup(request)

    budget = AgentConfig.gateway_stop_timeout
    assert seen == [(True, True)], "普通停止不再空等回合自然结束"
    assert report["drain_complete"] is True and admission.snapshot()["total"] == 0
    assert stop.cleanup_deadline < budget and clock.now < budget, "收尾受 gateway_stop_timeout（默认 5 秒）约束"


# ---------------------------------------------------------------- 5. fast 计划重启到期强制交接；graceful 与 stop_for_update 排空即取消

_DRAIN_CASES = [("fast", "restart", True), ("graceful", "restart", False), ("fast", "stop_for_update", False)]


@contextmanager
def _executing_tool(label: dict):
    """另一回合的写工具：持真实工具执行准入，直到退出 with 才结束。"""
    entered, release = threading.Event(), threading.Event()

    def run():
        with restart_gate.tool_execution_admission(label):
            entered.set()
            release.wait(_WAIT)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    try:
        assert entered.wait(_WAIT)
        yield
    finally:
        release.set()
        worker.join(_WAIT)


@pytest.mark.parametrize("mode,operation,forced", _DRAIN_CASES)
def test_restart_drain_fast_hands_over_executing_tool_and_strict_modes_cancel(mode, operation, forced):
    with _executing_tool({"request_id": "original", "operation_id": "write-original"}):
        result = restart_service.run_restart_drain(
            {"request_id": "drain-case", "operation": operation}, active_turns=lambda: 0, turn_wait_seconds=0,
            drain_timeout_seconds=.05, mode=mode, fast_timeout_seconds=.05, handover_timeout_seconds=_WAIT)

        if forced:
            assert result["ok"] is True and result["restart_mode"] == "fast"
            assert result["forced_after_drain_timeout"] is True and result["executing_tools_at_exit"] == 1
            assert result["unresolved_operation_refs"] == result["executing_tools"]
            assert result["executing_tools"][0]["operation_id"] == "write-original"
            assert restart_gate.tool_gate_closed() and restart_service.restart_phase()["phase"] == "exiting"
        else:
            assert result["ok"] is False and result["reason"] == "drain_timeout"
            assert result["error_code"] == "GATEWAY_RESTART_WRITES_UNSETTLED"
            assert result["side_effect_state"] == "unknown"
            assert not restart_gate.tool_gate_closed() and restart_service.restart_phase()["phase"] == "idle"


def _handover_context(tmp_path: Path, mode: str):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir(parents=True)
    identity = {"pid": os.getpid(), "start_time": "predecessor-birth", "host_id": "fixture"}
    write_json_file_atomic(paths.state, {"pid": os.getpid(), "process_identity": identity, "started_at": 1.0})
    config = SimpleNamespace(gateway_restart_mode=mode, gateway_restart_fast_timeout_seconds=.05,
                             gateway_restart_turn_wait_seconds=0, gateway_restart_drain_timeout_seconds=.05,
                             gateway_restart_handover_timeout_seconds=.5)
    return SimpleNamespace(paths=paths, process_identity=identity, process_started_at=1.0,
                           background_shutdown=BackgroundShutdown(),
                           agent=SimpleNamespace(config=config, home_paths=SimpleNamespace(root=tmp_path)))


@pytest.mark.parametrize("mode,operation,forced", _DRAIN_CASES)
def test_fast_handover_carries_unsettled_background_and_strict_modes_cancel(
    tmp_path, monkeypatch, mode, operation, forced,
):
    context = _handover_context(tmp_path, mode)
    # 已结束的后台片仍持一笔结果未确认的 claim：无法证明可续跑，严格模式据此取消，fast 带着它强制交接。
    item = BackgroundSlice(context.background_shutdown, None)
    item.finished = True
    item.claims.append(SimpleNamespace(claim_id="original-claim"))
    monkeypatch.setattr(item, "_claim_blocker", lambda _claim: "background_operation_unsettled")
    context.background_shutdown.slices.add(item)
    restart_service.submit_restart_request(context.paths, target_pid=os.getpid(), requester={"kind": "cli"},
                                           reason="fixture", cooldown_seconds=0, operation=operation)

    report = handover.drain_for_requested_restart(context, context.process_identity)

    if not forced:
        assert report is None
        drain = read_json_file(context.paths.state)["restart_drain"]
        assert drain["phase"] == "cancelled" and drain["reason"] == "background_unsettled"
        assert not restart_gate.tool_gate_closed() and not context.background_shutdown.restart_paused
        assert not restart_service.restart_completed_path(context.paths).exists()
        return
    marker = report["restart"]
    assert marker["forced_after_drain_timeout"] is True and marker["restart_mode"] == "fast"
    assert "background_resume_refs" not in marker
    assert any(row.get("reason") == "background_operation_unsettled" for row in marker["unresolved_operation_refs"])
    cleanup = {"drain_complete": False, "alive_threads": [], "unresolved_operation_refs": [],
               "background_blockers": context.background_shutdown.blockers()}
    result = handover.finalize_restart_cleanup(context, marker, cleanup)
    assert (result["status"], result["handover_allowed"], result["predecessor_exit_required"]) == (
        "forced_after_drain_timeout", True, True)
    assert consume_for_generation(monkeypatch, context, alive=True) is None, \
        "接班须等旧进程真正退出"
    successor = consume_for_generation(monkeypatch, context, alive=False)
    assert successor["cleanup_result"]["status"] == "forced_after_drain_timeout"
    assert item.claims and item.finished, "强制交接不撤销、也不伪造结清原后台责任"


def test_fast_forced_handover_spawns_successor_after_real_cleanup(tmp_path, monkeypatch):
    context = _standalone_context(tmp_path, monkeypatch, force=False)
    context.agent.config.gateway_restart_mode = "fast"
    context.agent.config.gateway_restart_fast_timeout_seconds = .05

    def service_loop(run_context, *, memory_tracing=None):
        restart_service.submit_restart_request(run_context.paths, target_pid=os.getpid(), requester={"kind": "cli"},
                                               reason="fixture", cooldown_seconds=0)
        return handover.drain_for_requested_restart(run_context, dict(run_context.process_identity))

    with _executing_tool({"operation_id": "slow-write"}):
        code, spawned = _standalone(context, monkeypatch, service_loop)

    assert code == 0 and len(spawned) == 1
    cleanup = read_json_file(restart_service.restart_completed_path(context.paths))["cleanup_result"]
    assert (cleanup["status"], cleanup["handover_allowed"], cleanup["predecessor_exit_required"]) == (
        "forced_after_drain_timeout", True, True)
    assert [row.get("operation_id") for row in cleanup["unresolved_operation_refs"]] == ["slow-write"]
    assert consume_for_generation(monkeypatch, context, alive=True) is None
    assert consume_for_generation(monkeypatch, context, alive=False) is not None


# ---------------------------------------------------------------- 6. 启动续跑：真实链路，旧代被果断重启 / fast 强制交接打断后由接班进程续跑


def _probe_reply(payload: dict, seq: int) -> dict | None:
    names = [str((row.get("function") or {}).get("name") or "") for row in payload.get("tools") or []]
    if names != ["my_agent_capability_probe"]:
        return None
    nonce = re.search(r"nonce ([0-9a-f]+)", json.dumps(payload, ensure_ascii=False))
    return _reply(payload, None, ("my_agent_capability_probe", {"nonce": nonce.group(1) if nonce else ""}), seq)


# 类用途: 假供应商。旧代第一次主调用按 hold 停在模型上（被放行前不返回）或回一次只读工具调用；接班代（hold=None）直接收尾。
class _Wire:
    def __init__(self, hold: str | None) -> None:
        self.hold = hold
        self.ids = itertools.count(1)
        self.main_calls = 0
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self, request) -> dict:
        payload = json.loads(json.dumps(request.payload))
        seq = next(self.ids)
        gateway_helpers._emit_provider_attempt({"attempt_id": f"decisive-{seq}", "status": "started"})
        probe = _probe_reply(payload, seq)
        if probe is not None:
            return probe
        self.main_calls += 1
        if self.hold == "model":
            self.entered.set()
            self.release.wait(_WAIT)
            return _reply(payload, "LATE 迟到正文", None, seq)
        if self.hold == "tool":
            return _reply(payload, None, ("list_files", {"path": "."}), seq)
        return _reply(payload, _SUCCESSOR_TEXT, None, seq)


def _owner_agent(root: Path, owner: str):
    agent = _real_agent(root)
    if owner == "feishu":
        # 飞书私聊按 per-user owner 运行：给该 owner 目录登记并选中同一假线模型。
        home = resolve_owner_home(agent.home_paths.root, OwnerIdentity.provider_user("feishu", _FEISHU_USER))
        host = SimpleNamespace(config=agent.config, home_paths=home_paths_with_owner(agent.home_paths, home))
        if _SR_PROFILE_ID not in read_model_profiles(model_profiles_path(host.home_paths))["profiles"]:
            execute_model_profile_operation(host, "add", {"profile_id": _SR_PROFILE_ID, "profile": {
                "model_backend": "openai_compatible", "api_base": "http://127.0.0.1:9/v1", "model_name": "sr-scripted",
                "api_key": "sr-fake-key-not-a-credential", "model_context_window_tokens": 200_000}})
            execute_model_profile_operation(host, "set_default", {"profile_id": _SR_PROFILE_ID})
    return agent


def _ask(paths, agent, owner: str, prompt: str):
    user = _FEISHU_USER if owner == "feishu" else agent.home_paths.owner_id
    channel = {"channel": "feishu", "tui_streaming": False} if owner == "feishu" else {}
    return submit_gateway_ask(paths, params=GatewayAskParams(
        prompt=prompt, chat_session_id="decisive-session", canonical_user_id=user, channel_user_id=user, **channel))


def _closeout(path: Path) -> dict | None:
    from agent_py_agent.tests.kept_helpers import kept_exists

    return read_model_wait_closeout(read_json_file(path)) if kept_exists(path) else None


# 函数用途: 旧 Gateway 的真实回合（真实 SimpleAgent、请求续片与 worker 入口，只替换供应商传输与慢工具），停到 hold 处再返回。
def _start_old_gateway(root: Path, owner: str, hold: str, patch):
    wire = _Wire(hold)
    patch(http, "post_json", wire)
    tool_entered = threading.Event()
    if hold == "tool":
        original = ListFilesTool.execute

        def slow_list_files(self, params):
            tool_entered.set()
            wire.release.wait(_WAIT)
            return original(self, params)

        patch(ListFilesTool, "execute", slow_list_files)
    agent = _owner_agent(root, owner)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    request_id, pending, _ = _ask(paths, agent, owner, "DECISIVE 看一下当前目录")
    claim = claim_request(paths, pending)
    assert claim is not None
    body = ThreadPoolExecutor(max_workers=4)
    continuations = GatewayRequestContinuations(body)
    result = continuations.submit(claim, lambda: _process_claimed_gateway_request_path_steps(
        agent, paths, claim.path, "old-gateway", claim=claim), owner_key=owner)
    assert (wire.entered if hold == "model" else tool_entered).wait(_WAIT), "旧回合没有停到模型等待或工具上"
    return SimpleNamespace(paths=paths, wire=wire, hold=hold, request_id=request_id, claim=claim, body=body,
                           continuations=continuations, result=result, drained=None, forced=None)


# 类用途: 旧代的 fast 计划重启：另一回合的写工具到 fast_timeout 仍在执行，真实排空强制交接并在收尾后发表接班许可。
class _ForcedFastHandover:
    def __init__(self, paths) -> None:
        self.paths = paths
        self.identity = daemon_metadata.build_process_identity()
        config = SimpleNamespace(gateway_restart_mode="fast", gateway_restart_fast_timeout_seconds=.05,
                                 gateway_restart_handover_timeout_seconds=_WAIT)
        self.context = SimpleNamespace(paths=paths, process_identity=self.identity, process_started_at=1.0,
                                       background_shutdown=None, agent=SimpleNamespace(config=config))
        self.writer = _executing_tool({"operation_id": "slow-write"})
        self.marker = None

    def drain(self) -> None:
        write_json_file_atomic(self.paths.state, {"pid": os.getpid(), "process_identity": self.identity,
                                                  "started_at": 1.0})
        self.writer.__enter__()
        restart_service.submit_restart_request(self.paths, target_pid=os.getpid(), requester={"kind": "cli"},
                                               reason="decisive-test", cooldown_seconds=0)
        report = handover.drain_for_requested_restart(self.context, self.identity)
        assert report is not None and report["restart"]["forced_after_drain_timeout"] is True
        self.marker = report["restart"]

    def finalize(self) -> None:
        cleanup = {"drain_complete": False, "alive_threads": [], "background_blockers": [],
                   "unresolved_operation_refs": restart_gate.executing_tool_snapshot(limit=None)}
        result = handover.finalize_restart_cleanup(self.context, self.marker, cleanup)
        assert (result["status"], result["handover_allowed"]) == ("forced_after_drain_timeout", True)

    def close(self) -> None:
        self.writer.__exit__(None, None, None)
        restart_service.reset_restart_drain_state()


# 函数用途: 按真实停机机制打断旧代：两种重启都由收尾的 dispatcher.shutdown(cancel_active=True) 排空在途续片；
#   fast_forced 先跑真实 fast 计划重启排空，收尾后再发表强制交接许可。
def _interrupt_old_gateway(old, restart: str) -> None:
    if restart == "fast_forced":
        old.forced = _ForcedFastHandover(old.paths)
        old.forced.drain()
    old.drained = old.continuations.drain(cancel_active=True)
    if old.hold == "model":
        _wait_for(lambda: (_closeout(old.claim.path) or {}).get("phase") == "stop", "模型等待没有记成停机检查点")
        assert _closeout(old.claim.path)["reason"] == "gateway_shutdown"
    if old.forced is not None:
        old.forced.finalize()


def _old_gateway_process_main(root: Path, owner: str, hold: str, restart: str) -> None:
    """子进程入口：旧代被打断后在回合返回前退出（真实进程死亡），线程与在途调用随进程消失。"""
    from agent_py_agent.agent.user_space import kept_files

    kept_files.declare_writable_process()
    old = _start_old_gateway(root, owner, hold, setattr)
    _interrupt_old_gateway(old, restart)
    print(json.dumps({"old_gateway_request_id": old.request_id}), flush=True)
    os._exit(0)


def _run_old_gateway_until_process_exit(root: Path, owner: str, hold: str, restart: str) -> str:
    script = ("import sys; from pathlib import Path; "
              "from agent_py_agent.tests.test_decisive_gateway_stop_restart import _old_gateway_process_main; "
              "_old_gateway_process_main(Path(sys.argv[1]), *sys.argv[2:])")
    proc = subprocess.run([sys.executable, "-c", script, str(root), owner, hold, restart],
                          cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr[-4000:]
    rows = [json.loads(line) for line in proc.stdout.splitlines() if line.startswith('{"old_gateway_request_id"')]
    assert len(rows) == 1, proc.stdout[-2000:]
    return rows[0]["old_gateway_request_id"]


def _run_old_gateway_until_worker_returns(root: Path, owner: str, hold: str, restart: str, monkeypatch) -> str:
    old = _start_old_gateway(root, owner, hold, monkeypatch.setattr)
    _interrupt_old_gateway(old, restart)
    old.wire.release.set()
    old.drained.result(timeout=_WAIT)
    assert old.result.result(timeout=_WAIT) is True
    old.body.shutdown(wait=True)
    assert old.claim.path.exists() and not (old.paths.terminal / f"{old.request_id}.json").exists(), \
        "被宿主停机打断的回合不写 interrupted 终态，原样留给重启恢复"
    if old.forced is not None:
        old.forced.close()
    # 同一测试进程里模拟旧进程已退出：接班进程有自己的准入表，旧回合的车道与交接标记按“持有进程已死”接管。
    monkeypatch.setattr(model_call_ledger, "_ADMISSION_REGISTRY", model_call_ledger._ModelCallAdmissionRegistry())
    monkeypatch.setattr(store_claims, "process_identity_is_live", lambda _identity: False)
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _identity: False)
    monkeypatch.setattr(handover, "is_pid_alive", lambda _pid: False)
    return old.request_id


# 覆盖阵列：每种 hold 各跑两种“旧进程收场”，两种重启方式在两种收场下各出现一次；TUI 与飞书 owner 全量同跑。
@pytest.mark.parametrize("hold,exit_kind,restart", [
    ("model", "worker_returns", "decisive"),
    ("model", "process_exits", "fast_forced"),
    ("tool", "worker_returns", "fast_forced"),
    ("tool", "process_exits", "decisive"),
])
@pytest.mark.parametrize("owner", ["tui", "feishu"])
def test_interrupted_turn_resumes_on_successor_after_decisive_or_fast_forced_restart(
    tmp_path, monkeypatch, owner, hold, exit_kind, restart,
):
    if exit_kind == "process_exits":
        request_id = _run_old_gateway_until_process_exit(tmp_path, owner, hold, restart)
    else:
        request_id = _run_old_gateway_until_worker_returns(tmp_path, owner, hold, restart, monkeypatch)

    successor_wire = _Wire(None)
    monkeypatch.setattr(http, "post_json", successor_wire)
    successor = _owner_agent(tmp_path, owner)
    paths = gateway_paths(successor)
    name = f"{request_id}.json"
    assert request_worker._resolve_request_owner_identity(successor, read_json_file(paths.processing / name)) == (
        OwnerIdentity.provider_user("feishu", _FEISHU_USER) if owner == "feishu"
        else request_worker._resolve_request_owner_identity(successor, {})), "飞书请求按 per-user owner 执行"
    # 与 _cmd_gateway_run_setup 同一判定：消费到接班许可才按计划重启恢复。
    planned = handover.take_restart_marker(paths) is not None
    assert planned is (restart == "fast_forced")
    cause = "gateway_safe_restart" if planned else "gateway_restart"

    recovered = recover_gateway_processing_requests(
        paths, startup=True, max_attempts=2, timeout_seconds=900, agent=successor, planned_restart=planned)

    assert (recovered["requeued"], recovered["failed"]) == (1, 0)
    pending = read_json_file(paths.inbox / name)
    assert pending["status"] == "pending" and "model_wait_closeout" not in pending
    assert pending.get("status_phase") != "closing"
    assert pending["active_turn_recovery"]["cause"] == cause
    assert pending["active_turn_recovery"]["unplanned_resume_count"] == (0 if planned else 1), \
        "计划交接不计入非计划续跑上限，果断重启计一次"
    eligible_at = pending.get("not_before_at") or time.time()
    monkeypatch.setattr(queue_service, "_claim_wall_now", lambda now=None: eligible_at if now is None else now)
    claimed = claim_request(paths, paths.inbox / name)
    assert claimed is not None and claimed.lease_epoch == 2
    assert request_worker._process_claimed_gateway_request_path(successor, paths, claimed.path, "successor",
                                                                claim=claimed) is True

    terminal_path = paths.terminal / name
    terminal = read_json_file(terminal_path)["terminal_response"]
    assert terminal["ok"] is True and _SUCCESSOR_TEXT in terminal["response"]
    assert terminal["channel_delivery"]["host_notices"][0]["code"] == cause, "续跑回合带同一续跑提示"
    assert successor_wire.main_calls == 1, "续跑只多发一次模型调用"
    committed = terminal_path.read_bytes()
    again = recover_gateway_processing_requests(
        paths, startup=True, max_attempts=2, timeout_seconds=900, agent=successor, planned_restart=False)
    assert (again["requeued"], again["failed"]) == (0, 0)
    assert terminal_path.read_bytes() == committed and not (paths.inbox / name).exists(), "已提交终态不重放"


# ---------------------------------------------------------------- 7. 停机打断的模型等待：续跑仍过原安全核对（TUI 与飞书同规则）


# 函数用途: 已领取的回合在模型等待中被宿主停机打断后进程退出：真实领取与检查点写入；进程死亡由存活判定替身表达。
def _host_stopped_model_wait(root: Path, monkeypatch, owner: str, *, cancelled=False, resumes=0):
    agent = _owner_agent(root, owner)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    request_id, pending, _ = _ask(paths, agent, owner, "DECISIVE 停机时还在等模型")
    if resumes:
        update_json_file_atomic(pending, lambda row: {**row, "active_turn_recovery": {
            "schema_version": "gateway_active_turn_recovery.v1", "request_id": request_id,
            "cause": "gateway_restart", "unplanned_resume_count": resumes}})
    claim = claim_request(paths, pending)
    assert claim is not None
    assert _record_model_wait(claim, "original-model-call", "prepared") == "recorded"
    if cancelled:
        update_json_file_atomic(claim.path, lambda row: {**row, "cancel_requested": True})
    assert _record_model_wait(claim, "original-model-call", "stop", shutdown=True) == "recorded"
    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", lambda _identity: False)
    identity = (OwnerIdentity.provider_user("feishu", _FEISHU_USER) if owner == "feishu"
                else OwnerIdentity.local_main())
    return agent, paths, request_id, runtime_db_path(resolve_owner_home(agent.home_paths.root, identity).home_dir)


@pytest.mark.parametrize("case", ["read_only", "unconfirmed_write", "user_stopped"])
@pytest.mark.parametrize("owner", ["tui", "feishu"])
def test_host_stopped_model_wait_requeues_only_when_safe(tmp_path, monkeypatch, owner, case):
    agent, paths, request_id, db_path = _host_stopped_model_wait(
        tmp_path, monkeypatch, owner, cancelled=case == "user_stopped")
    ops = {"read_only": [("read_file", "SUCCEEDED")], "unconfirmed_write": [("write_file", "EXECUTING")],
           "user_stopped": []}[case]
    _seed_runtime_attempt(db_path, request_id, ops=ops)
    name = f"{request_id}.json"

    recovered = recover_gateway_processing_requests(
        paths, startup=True, max_attempts=2, timeout_seconds=900, agent=agent, planned_restart=False)

    if case == "read_only":
        assert (recovered["requeued"], recovered["failed"]) == (1, 0)
        assert read_json_file(paths.inbox / name)["active_turn_recovery"]["cause"] == "gateway_restart"
        return
    assert (recovered["requeued"], recovered["failed"]) == (0, 1)
    assert not (paths.inbox / name).exists()
    response = read_json_file(paths.terminal / name)["terminal_response"]
    assert (response["status"], response["error_code"]) == ("interrupted", "INTERRUPTED")
    assert response["interruption_reason"] == ("request_cancelled" if case == "user_stopped" else "gateway_shutdown")
    assert response["side_effect_state"] == "unknown", "未确认写入不重放，按结果未知收口"


@pytest.mark.parametrize("planned", [False, True])
@pytest.mark.parametrize("owner", ["tui", "feishu"])
def test_host_stopped_model_wait_keeps_unplanned_resume_limit(tmp_path, monkeypatch, owner, planned):
    agent, paths, request_id, db_path = _host_stopped_model_wait(
        tmp_path, monkeypatch, owner, resumes=MAX_UNPLANNED_RESUME_COUNT)
    _seed_runtime_attempt(db_path, request_id)
    name = f"{request_id}.json"

    recovered = recover_gateway_processing_requests(
        paths, startup=True, max_attempts=2, timeout_seconds=900, agent=agent, planned_restart=planned)

    if planned:
        assert (recovered["requeued"], recovered["failed"]) == (1, 0), "计划交接不消耗、也不受非计划续跑上限"
        assert read_json_file(paths.inbox / name)["active_turn_recovery"]["unplanned_resume_count"] == (
            MAX_UNPLANNED_RESUME_COUNT)
    else:
        assert (recovered["requeued"], recovered["failed"]) == (0, 1), "非计划重启续跑到上限后不再自动续跑"
        assert read_json_file(paths.terminal / name)["terminal_response"]["status"] == "interrupted"
