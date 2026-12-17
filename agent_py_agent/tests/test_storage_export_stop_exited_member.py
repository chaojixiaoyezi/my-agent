"""临时双户的正式 export-back 入口。只登记本例子进程，systemctl 和服务命令均用替身。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import build_identity, process_spawn
from agent_py_agent.agent.gateway_parts import daemon_control, daemon_metadata
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.cli import supervisor
from agent_py_agent.tests import test_storage_wiring as wiring

_UNIT = "fixture-supervisor.service"
_GATEWAY_STOP = ("gateway", "stop", "--timeout", "10")


@pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="需要 POSIX 服务和原生进程出生观察")
@pytest.mark.parametrize(("role", "outcome", "accepted"), [
    ("adapter", "exited-unregistered", True),
    ("supervisor", "exited-registered", True),
    ("adapter", "alive", False),
    ("adapter", "alive-unregistered", False),
    ("supervisor", "observation-unknown", False),
    ("adapter", "unreadable-record", False),
    ("supervisor", "foreign-record", False),
    ("adapter", "replacement", False),
    pytest.param("adapter", "zombie", True, marks=pytest.mark.skipif(
        sys.platform != "linux", reason="未回收的 Linux 僵尸进程")),
])
def test_failed_member_stop_requires_proof_of_exit(tmp_path, monkeypatch, capsys, role, outcome, accepted):
    monkeypatch.setattr(build_identity, "get_build_identity", lambda: {"version": "synthetic"})
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    prior = {owner: wiring.seed(ctx.home, owner, gen) for owner, gen in ((wiring.LOCAL, None), (wiring.USER, "2"))}
    wiring.finish(ctx)
    service = ctx.prefix / "fixture-service"
    service.mkdir(mode=0o700)
    (ctx.home / "config").mkdir(exist_ok=True)
    (ctx.home / "config/agent_config.yaml").write_text(f'gateway_workspace: "{service}"\n')
    (service / "supervisor_service.json").write_text(json.dumps({"unit_name": _UNIT}))
    pidfile = service / f"{role}.pid"
    kind = "my-agent-gateway" if role == "adapter" else "my-agent-supervisor"
    member_stop = ("adapter", "stop") if role == "adapter" else ("gateway", "supervisor-stop")
    calls = []
    active = True
    children = []

    with ExitStack() as stack:
        def child():
            proc = stack.enter_context(subprocess.Popen(
                ["/bin/cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                cwd=ctx.prefix, env={},
            ))
            children.append(proc)
            return proc

        original = child()
        record = {**daemon_metadata.build_process_identity(original.pid), "kind": kind}
        pidfile.write_text(json.dumps(record))
        if role == "adapter":
            (service / "adapter_state.json").write_text(json.dumps({
                **record, "kind": "my-agent-adapter", "channels": [{"name": "feishu"}],
            }))

        def inventory(layout, *, inventory_factory):
            # 与正式登记核验用同一原生出生时钟，仅观察本例父、子，不扫描宿主进程清单。
            own, = ctx.result.targets
            clock = inventory_factory()
            anchor = clock.start_ns(own.pid)
            peers = tuple(replace(own, pid=p.pid, start_ns=own.start_ns + clock.start_ns(p.pid) - anchor)
                          for p in children if p.poll() is None)
            return replace(ctx.result, targets=(own, *peers))

        def unit(actions):
            nonlocal active
            (action, name), = actions
            assert name == _UNIT and action in ("stop", "start")
            active = action == "start"
            if active:  # 原有失败补启计划仍用替身，不创建服务。
                return True, []
            calls.append(("stop", _UNIT))
            if outcome not in ("alive", "alive-unregistered", "observation-unknown"):
                original.stdin.close()  # 本例 cat 在 EOF 后自行退出。
                if outcome == "zombie":
                    os.waitid(os.P_PID, original.pid, os.WEXITED | os.WNOWAIT)
                else:
                    assert original.wait(timeout=10) == 0
            if outcome.endswith("-unregistered") or outcome == "observation-unknown":
                pidfile.unlink()
            if outcome == "observation-unknown":
                check = daemon_control.check_running_pid_record

                def unknown(saved):
                    if saved and saved["pid"] == original.pid:
                        return daemon_control.RunningPidReport(None, {"reason": "liveness_unverifiable"})
                    return check(saved)

                monkeypatch.setattr(daemon_control, "check_running_pid_record", unknown)
            elif outcome == "unreadable-record":
                pidfile.write_text("{")
            elif outcome == "foreign-record":
                pidfile.write_text(json.dumps({**record, "host_id": "fixture-other-host"}))
            elif outcome == "replacement":
                pidfile.write_text(json.dumps({**daemon_metadata.build_process_identity(child().pid), "kind": kind}))
            return True, []

        def cli_run(command, **kwargs):
            assert command[0] == str(ctx.prefix / "bin/my-agent")
            action = tuple(command[1:])
            if action in (member_stop, _GATEWAY_STOP):
                calls.append(action)
            else:
                assert action in (("adapter", "start", "--daemon", "--channel", "feishu"),
                                  ("gateway", "supervisor-start"))
            return SimpleNamespace(returncode=int(action == member_stop))

        monkeypatch.setattr(wiring.fence, "discover_runtime_processes", inventory)
        monkeypatch.setattr(supervisor, "_user_systemctl_output", lambda *_a, **_kw: "active" if active else "inactive")
        monkeypatch.setattr(supervisor, "_run_user_systemctl", unit)
        monkeypatch.setattr(process_spawn, "spawn_run", cli_run)
        rc = wiring.main(["storage", "export-back", "--all", "--json"])
        rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        with control.snapshot(ctx.home) as db:
            receipt = control.read(db, "handoff")
        if not accepted:
            assert (rc, rows[-1]["step"], rows[-1]["reason"], rows[-1]["code"]) == (
                1, "fast_stop", "fast_stop_failed", "RuntimeError")
            assert not receipt and calls == [("stop", _UNIT), member_stop]
        else:
            assert (rc, rows[-1]["step"], rows[-1]["reason"]) == (0, "handoff", "ok")
            assert [row["step"] for row in rows] == wiring.STEPS and receipt["owners"] == 2
            assert {key: wiring.markers(ctx.home / "owners" / key) for key in prior} == prior
            assert calls == [("stop", _UNIT), member_stop, _GATEWAY_STOP]
