# LLM: 全部写入隔离在tmp_path；systemctl只经subprocess替身，不触真实unit；只起并回收本测试自己的sleep子进程充当另一监护。
# 模块用途: 回归rel/20261208 F4（前台监护不覆盖在位监护、stop/start经本安装用户unit）与F5（适配器停止原因及自动拉起）。
"""F4 supervisor singleton without locks + F5 adapter auto-restart; no real services, units or homes are touched."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.gateway_parts import supervisor as sv
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.cli import adapter, adapter_daemon
from agent_py_agent.cli import supervisor as cli

UNIT = "my-agent-gw-supervisor.service"


# LLM: 等待/接管会向本进程安装真实SIGTERM/SIGINT处理器；用例结束必须用真实signal.signal还原（不受用例内替身影响），避免泄漏到pytest。
# 函数用途: 保存并还原本进程两个退出信号的处理器。
@pytest.fixture
def restore_signals():
    install = signal.signal
    saved = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
    yield
    for number, handler in saved.items():
        install(number, handler)


# LLM: 子进程只是本测试自己起的sleep，PID逐个跟踪并在收尾kill+wait回收，不按模式查找或触碰其它进程。
# 函数用途: 提供可起多个受控子进程的工厂，并保证收尾。
@pytest.fixture
def sleepers():
    children = []

    # LLM: 只启动隔离解释器的sleep，不导入项目代码。
    # 函数用途: 起一个长睡子进程并登记以便回收。
    def spawn():
        child = subprocess.Popen([sys.executable, "-I", "-S", "-c", "import time; time.sleep(120)"])
        children.append(child)
        return child

    yield spawn
    for child in children:
        if child.poll() is None:
            child.kill()
        child.wait()


# LLM: 与维护测试同构的隔离监护实例；Gateway启停全部替身，不启动真实Gateway。
# 函数用途: 构造tmp根下的GatewaySupervisor及可观察的Gateway启停替身。
@pytest.fixture
def case(tmp_path, monkeypatch, restore_signals):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    config = tmp_path / "config" / "agent.yaml"
    agent = SimpleNamespace(config=SimpleNamespace(config_path=str(config)), home_paths=SimpleNamespace(root=tmp_path))
    value = sv.GatewaySupervisor(str(config), agent=agent)
    value._paths = paths
    monkeypatch.setattr(value, "_is_gateway_healthy", lambda **kwargs: False)
    monkeypatch.setattr(value, "_start_gateway", Mock(return_value=None))
    monkeypatch.setattr(value, "_stop_gateway", Mock(return_value=True))
    monkeypatch.setattr(sv, "_monitor_until_stopped", Mock())
    return value


# LLM: 用子进程真实出生身份写原格式监护记录，使身份读口按真实存活判定。
# 函数用途: 把指定子进程登记为在位监护。
def _record_supervisor(paths, child, kind="my-agent-supervisor"):
    write_json_file_atomic(paths.supervisor_pid, {**build_process_identity(child.pid), "kind": kind, "updated_at": "t"})


# LLM: 接管只能在另一监护退出之后；包装真实登记函数，断言此刻对方已死，并记下登记后的记录PID（收尾会删除本进程记录）。
# 函数用途: 安装"不得覆盖活监护记录"的登记守卫并返回登记结果列表。
def _guard_prepare(monkeypatch, other=None):
    real_prepare = sv._prepare_supervisor_run
    taken = []

    # LLM: 保持原登记副作用，只在调用瞬间核对对方已退出并读回登记。
    # 函数用途: 拦截活监护在位时的覆盖登记。
    def guarded(supervisor, pid_path):
        assert other is None or other.poll() is not None, "overwrote the record of a live supervisor"
        real_prepare(supervisor, pid_path)
        taken.append(json.loads(pid_path.read_text(encoding="utf-8"))["pid"])

    monkeypatch.setattr(sv, "_prepare_supervisor_run", guarded)
    return taken


# (a) systemd ExecStart路径遇另一活监护：等待、不覆盖；对方退出后正常接管。
def test_foreground_supervisor_waits_for_live_supervisor_then_takes_over(case, sleepers, monkeypatch, capsys):
    other = sleepers()
    _record_supervisor(case._paths, other)
    recorded = case._paths.supervisor_pid.read_text()
    taken = _guard_prepare(monkeypatch, other)
    sleeps = []

    # LLM: 替代等待片：核对等待中记录未被改写且已装原退出处理器，第4片时让另一监护退出。
    # 函数用途: 驱动等待循环而不真实睡眠。
    def fake_sleep(seconds):
        assert case._paths.supervisor_pid.read_text() == recorded
        assert signal.getsignal(signal.SIGTERM) == case._handle_signal
        sleeps.append(seconds)
        if len(sleeps) == 4:
            other.terminate()
            other.wait()

    monkeypatch.setattr(sv.time, "sleep", fake_sleep)
    assert sv.run_supervisor_loop(case) == 0
    assert len(sleeps) == 6 and set(sleeps) == {1.0}
    assert taken == [os.getpid()]
    case._start_gateway.assert_called_once()
    case._stop_gateway.assert_called_once()
    log = capsys.readouterr().out
    assert log.count("另一个监护进程仍在运行") == 1
    assert f"原监护进程 pid={other.pid} 已退出" in log


# (a) 等待中收到SIGTERM/SIGINT：干净退出，不登记、不启停Gateway、不走收尾，在位监护不受影响。
@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_foreground_supervisor_exits_cleanly_on_signal_while_waiting(case, sleepers, monkeypatch, number):
    other = sleepers()
    _record_supervisor(case._paths, other)
    recorded = case._paths.supervisor_pid.read_text()
    prepare, finish = Mock(), Mock()
    monkeypatch.setattr(sv, "_prepare_supervisor_run", prepare)
    monkeypatch.setattr(sv, "_finish_supervisor_run", finish)
    sleeps = []

    # LLM: 只有确认产品已装自身处理器才向本进程发真实信号，否则断言失败而不发信号，绝不杀pytest。
    # 函数用途: 在第一个等待片中投递真实退出信号并等处理器执行。
    def fake_sleep(seconds):
        sleeps.append(seconds)
        assert signal.getsignal(number) == case._handle_signal
        os.kill(os.getpid(), number)
        deadline = time.monotonic() + 5.0
        while not case._stop_requested and time.monotonic() < deadline:
            pass

    monkeypatch.setattr(sv.time, "sleep", fake_sleep)
    assert sv.run_supervisor_loop(case) == 0
    assert len(sleeps) == 1 and case._stop_requested is True
    prepare.assert_not_called()
    finish.assert_not_called()
    case._start_gateway.assert_not_called()
    case._stop_gateway.assert_not_called()
    assert case._paths.supervisor_pid.read_text() == recorded
    assert not case._paths.supervisor_state.exists()
    assert other.poll() is None


# (b) 坏记录/旧数字PID/角色不符/已死/本进程/缺失：照旧立即接管，绝不等待。
@pytest.mark.parametrize("record", ["corrupt", "legacy_live_pid", "wrong_role", "dead", "own_pid", "absent"])
def test_unverified_or_dead_record_takes_over_immediately(case, sleepers, monkeypatch, record):
    if record == "corrupt":
        case._paths.supervisor_pid.write_text("{bad", encoding="utf-8")
    elif record == "legacy_live_pid":
        case._paths.supervisor_pid.write_text(str(sleepers().pid), encoding="utf-8")
    elif record == "wrong_role":
        _record_supervisor(case._paths, sleepers(), kind="my-agent-gateway")
    elif record == "dead":
        child = sleepers()
        _record_supervisor(case._paths, child)
        child.kill()
        child.wait()
    elif record == "own_pid":
        write_json_file_atomic(case._paths.supervisor_pid, {**build_process_identity(), "kind": "my-agent-supervisor"})
    monkeypatch.setattr(sv.time, "sleep", Mock(side_effect=AssertionError("must not wait")))
    monkeypatch.setattr(sv, "wait_for_pid_exit", Mock(side_effect=AssertionError("must not wait")))
    taken = _guard_prepare(monkeypatch)
    assert sv.run_supervisor_loop(case) == 0
    assert taken == [os.getpid()]
    case._start_gateway.assert_called_once()
    case._stop_gateway.assert_called_once()


# LLM: systemctl只经subprocess.run替身应答查询并记录动作；平台/which同样替身，回执只写tmp根。
# 函数用途: 构造CLI管理命令的隔离运行环境及可观察的systemctl调用。
@pytest.fixture
def cli_case(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    agent = SimpleNamespace(config=SimpleNamespace(config_path=str(tmp_path / "agent.yaml")))
    state = SimpleNamespace(paths=paths, calls=[], answers={"is-active": "active", "is-enabled": "enabled"},
                            failing=set(), platform="linux")

    # LLM: 查询按预设状态应答，动作按预设失败集合给退出码；不执行任何真实命令。
    # 函数用途: 替代systemctl子进程。
    def fake_run(argv, **kwargs):
        assert argv[:2] == ["/usr/bin/systemctl", "--user"] and kwargs.get("timeout") == 15
        state.calls.append(argv[2:])
        code = 1 if argv[2] in state.failing else 0
        return subprocess.CompletedProcess(argv, code, stdout=state.answers.get(argv[2], "") + "\n", stderr="denied")

    monkeypatch.setattr(cli, "_supervisor_cli_runtime", lambda args: (agent, paths))
    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/systemctl" if name == "systemctl" else None)
    monkeypatch.setattr(cli.sys, "platform", "linux")
    monkeypatch.setattr(cli, "is_supervisor_running", lambda selected: False)
    monkeypatch.setattr(cli, "ensure_private_dir", Mock())
    monkeypatch.setattr(cli, "_wait_for_supervisor_start", Mock(return_value=True))
    monkeypatch.setattr(cli, "_wait_for_gateway_ready", Mock(return_value=(4242, True)))
    state.spawn = Mock(return_value=SimpleNamespace(pid=4343))
    state.stop = Mock(return_value=True)
    monkeypatch.setattr(cli, "_spawn_daemon", state.spawn)
    monkeypatch.setattr(cli, "stop_supervisor", state.stop)
    state.args = SimpleNamespace(config=str(tmp_path / "agent.yaml"), timeout=None, adapter_channel="none")
    return state


# LLM: 回执与install-service同一路径/字段。
# 函数用途: 登记本安装的supervisor用户unit。
def _write_unit_receipt(paths, unit=UNIT):
    paths.supervisor_service.write_text(json.dumps({"schema": "my-agent.supervisor-service.v1", "unit_name": unit}))


# (c) unit活动（含Restart=always等待期activating）时stop先排队systemctl stop，再按原记录停止；返回原码。
@pytest.mark.parametrize("active", ["active", "activating"])
def test_supervisor_stop_routes_through_active_unit(cli_case, active):
    _write_unit_receipt(cli_case.paths)
    cli_case.answers["is-active"] = active
    assert cli.cmd_supervisor_stop(cli_case.args) == 0
    assert cli_case.calls == [["is-active", UNIT], ["stop", "--no-block", UNIT]]
    cli_case.stop.assert_called_once_with(cli_case.paths, timeout=25.0)


# (c) systemctl stop失败如实返回2，不宣称已停止。
def test_supervisor_stop_reports_unit_stop_failure(cli_case):
    _write_unit_receipt(cli_case.paths)
    cli_case.failing.add("stop")
    assert cli.cmd_supervisor_stop(cli_case.args) == 2
    cli_case.stop.assert_not_called()


# (c) unit未活动、无回执、非Linux：保持原stop行为（无systemctl动作）。
@pytest.mark.parametrize("variant", ["inactive", "no_receipt", "bad_unit_name", "not_linux"])
def test_supervisor_stop_without_active_unit_keeps_old_behaviour(cli_case, monkeypatch, variant):
    if variant != "no_receipt":
        _write_unit_receipt(cli_case.paths, "../evil.service" if variant == "bad_unit_name" else UNIT)
    cli_case.answers["is-active"] = "inactive"
    if variant != "inactive":
        cli_case.answers["is-active"] = "active"
    if variant == "not_linux":
        monkeypatch.setattr(cli.sys, "platform", "darwin")
    assert cli.cmd_supervisor_stop(cli_case.args) == 0
    assert [call for call in cli_case.calls if call[0] != "is-active"] == []
    if variant in ("no_receipt", "bad_unit_name", "not_linux"):
        assert cli_case.calls == []
    cli_case.stop.assert_called_once_with(cli_case.paths, timeout=25.0)


# (c) 已启用unit时supervisor-start交systemctl start，不另起CLI后台监护；失败返回2且不退回CLI。
@pytest.mark.parametrize("enabled,fails,code", [("enabled", False, 0), ("enabled-runtime", False, 0), ("enabled", True, 2)])
def test_supervisor_start_routes_through_enabled_unit(cli_case, enabled, fails, code):
    _write_unit_receipt(cli_case.paths)
    cli_case.answers["is-enabled"] = enabled
    if fails:
        cli_case.failing.add("start")
    assert cli.cmd_supervisor_start(cli_case.args) == code
    assert cli_case.calls == [["is-enabled", UNIT], ["start", UNIT]]
    cli_case.spawn.assert_not_called()


# (c) start-all同样经已启用unit启动监护，随后沿原Gateway就绪等待。
def test_start_all_routes_supervisor_through_enabled_unit(cli_case):
    _write_unit_receipt(cli_case.paths)
    assert cli.cmd_start_all(cli_case.args) == 0
    assert cli_case.calls == [["is-enabled", UNIT], ["start", UNIT]]
    cli_case.spawn.assert_not_called()
    cli._wait_for_gateway_ready.assert_called_once()


# (c) 无已启用unit（停用/无回执/非Linux）时start与start-all保持原CLI后台启动。
@pytest.mark.parametrize("variant", ["disabled", "no_receipt", "not_linux"])
@pytest.mark.parametrize("command", ["start", "start_all"])
def test_start_without_enabled_unit_keeps_old_behaviour(cli_case, monkeypatch, variant, command):
    if variant != "no_receipt":
        _write_unit_receipt(cli_case.paths)
    if variant == "disabled":
        cli_case.answers["is-enabled"] = "disabled"
    if variant == "not_linux":
        monkeypatch.setattr(cli.sys, "platform", "darwin")
    call = cli.cmd_supervisor_start if command == "start" else cli.cmd_start_all
    assert call(cli_case.args) == 0
    assert [entry for entry in cli_case.calls if entry[0] == "start"] == []
    cli_case.spawn.assert_called_once()
    assert cli_case.spawn.call_args.args[0][-2:] == ["gateway", "supervisor"]


# LLM: 只提供前台入口用到的manager方法；on_start在启动后模拟外部停止请求或信号。
# 类用途: 适配器管理器替身，不连接飞书或Gateway。
class _Manager:

    # LLM: 只保存回调与计数。
    # 函数用途: 初始化替身。
    def __init__(self, on_start=None, start_error=None):
        self.on_start, self.start_error, self.stopped = on_start, start_error, 0

    # LLM: 按用例抛错或触发回调。
    # 函数用途: 模拟启动全部通道。
    def start_all(self):
        if self.start_error is not None:
            raise self.start_error
        if self.on_start is not None:
            self.on_start()

    # LLM: 固定通道状态。
    # 函数用途: 返回运行通道状态。
    def runtime_channel_statuses(self):
        return [{"name": "feishu", "running": True}]

    # LLM: 固定通道名。
    # 函数用途: 返回已注册通道。
    def list_adapters(self):
        return ["feishu"]

    # LLM: 只计数。
    # 函数用途: 模拟停止全部通道。
    def stop_all(self):
        self.stopped += 1


# LLM: 真实前台入口+真实停止文件协议；信号处理器被捕获而非装入本进程，"信号"由调用捕获的产品处理器模拟。
# 函数用途: 以指定停止来源运行一次前台适配器并返回状态文件内容。
def _run_adapter(monkeypatch, gpaths, trigger):
    handlers = {}
    monkeypatch.setattr(adapter.signal, "signal", lambda number, handler: handlers.__setitem__(number, handler))

    # LLM: 启动后模拟外部停止来源：adapter stop写的真实请求文件，和/或服务管理器的SIGTERM。
    # 函数用途: 在等待循环前发布停止来源。
    def on_start():
        if trigger in ("stop_request", "both"):
            adapter_daemon._write_stop_request(gpaths, pid=os.getpid())
        if trigger in ("signal", "both"):
            monkeypatch.setattr(adapter.signal, "signal", lambda number, handler: (
                handlers.__setitem__(number, handler), handler(number, None) if number == signal.SIGTERM else None))

    manager = _Manager(on_start=on_start, start_error=RuntimeError("feishu ws failed") if trigger == "error" else None)
    monkeypatch.setattr(adapter, "ChannelManager", lambda **kwargs: manager)
    monkeypatch.setattr("agent_py_agent.agent.adapter.manager.configure_gateway_client", lambda manager, agent: None)
    monkeypatch.setattr(adapter, "_register_requested_adapters", lambda manager, channel, agent: None)
    agent = SimpleNamespace(config=SimpleNamespace(gateway_port=1, im_stream_preview_max_chars=100))
    if trigger == "error":
        with pytest.raises(RuntimeError, match="feishu ws failed"):
            adapter._run_adapter_foreground(agent, SimpleNamespace(channel="feishu"), gpaths)
    else:
        assert adapter._run_adapter_foreground(agent, SimpleNamespace(channel="feishu"), gpaths) == 0
    assert manager.stopped == 1 and not gpaths.adapter_pid.exists()
    assert not adapter_daemon.adapter_stop_path(gpaths.root).exists()
    return json.loads((gpaths.root / "adapter_state.json").read_text(encoding="utf-8"))


# (d)+(e) 停止原因如实记录，并驱动真实监护恢复：信号停止/异常退出被拉起，显式adapter stop（含同时收到信号）保持停止。
@pytest.mark.parametrize("trigger,state,reason,restarted", [
    ("signal", "stopped", "signal", True),
    ("stop_request", "stopped", "user request", False),
    ("both", "stopped", "user request", False),
    ("error", "failed", "unhandled_error", True),
])
def test_adapter_stop_reason_is_recorded_and_drives_supervisor_restart(case, monkeypatch, trigger, state, reason, restarted):
    payload = _run_adapter(monkeypatch, case._paths, trigger)
    assert (payload["state"], payload["reason"]) == (state, reason)
    monkeypatch.setattr(case, "_is_gateway_healthy", lambda **kwargs: True)
    spawn = Mock()
    monkeypatch.setattr(sv.subprocess, "Popen", spawn)
    assert sv._run_health_check(case, 0) == 0
    assert spawn.called is restarted
    if restarted:
        command = spawn.call_args.args[0]
        assert command[-5:-1] == ["adapter", "start", "--daemon", "--channel"]


# (e) 恢复判定：running照旧、failed与非用户原因stopped恢复；用户停止、缺原因、starting不恢复。
@pytest.mark.parametrize("record,expected", [
    ({"state": "running"}, True),
    ({"state": "failed", "reason": "unhandled_error"}, True),
    ({"state": "stopped", "reason": "signal"}, True),
    ({"state": "stopped", "reason": "user request"}, False),
    ({"state": "stopped"}, False),
    ({"state": "stopped", "reason": ""}, False),
    ({"state": "starting"}, False),
])
def test_supervisor_adapter_restart_decision(case, monkeypatch, record, expected):
    (case._paths.root / "adapter_state.json").write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(case, "_is_gateway_healthy", lambda **kwargs: True)
    monkeypatch.setattr(case, "_check_adapter_health", lambda: False)
    spawn = Mock()
    monkeypatch.setattr(sv.subprocess, "Popen", spawn)
    assert sv._run_health_check(case, 0) == 0
    assert spawn.called is expected
    assert case._restart_adapter() is False
