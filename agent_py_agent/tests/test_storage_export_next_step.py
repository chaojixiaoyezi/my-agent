"""临时双户上的手动导回与包内导回；盘点、停服和安装沿用 wiring 的替身。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.cli import storage_export
from agent_py_agent.tests import test_storage_wiring as wiring

_NEXT = ("已停止的服务保持停止。下一步二选一：回退到旧版本，运行 my-agent update --package <旧版 .run 文件>；"
         "不回退，运行 my-agent gateway start 恢复服务。")
_CMD = ["storage", "export-back", "--all"]


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("package", [False, True])
@pytest.mark.parametrize("outcome", ["ok", "nothing_to_export", "handed_off"])
def test_only_manual_final_handoff_has_next_step(tmp_path, monkeypatch, capsys, outcome, package, as_json):
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    wiring.seed(ctx.home, wiring.LOCAL, None)
    wiring.seed(ctx.home, wiring.USER, "2")
    if outcome != "nothing_to_export":
        wiring.finish(ctx)
    if outcome == "handed_off":
        assert wiring.main(_CMD) == 0
        capsys.readouterr()
    ctx.events.clear()
    if package:
        args = SimpleNamespace(json=as_json, package=ctx.prefix / "inert.run")
        assert storage_export.rollback(args, prefix=ctx.prefix, expected=storage_export.package_scope(ctx.prefix)) == 0
    else:
        assert wiring.main([*_CMD, "--json"] if as_json else _CMD) == 0
    lines = capsys.readouterr().out.splitlines()
    assert ctx.events.count("fast_stop") == 1
    assert not any("无需操作" in line for line in lines)
    assert not any(_NEXT in line for line in lines[:-1])
    last = lines[-1]
    if as_json:
        rows = [json.loads(line) for line in lines]
        assert [row["step"] for row in rows] == wiring.STEPS
        row = rows[-1]
        assert row["reason"] == outcome
        receipt = {"owners", "at", "batch"} if outcome == "handed_off" else set()
        assert row.keys() == {"step", "reason", "message"} | receipt
        last = row["message"]
    else:
        assert [line.split()[0] for line in lines] == wiring.STEPS
        assert last.startswith(f"handoff {outcome}：")
        if outcome == "handed_off":
            assert "批次摘要=" in last
    assert last.count(_NEXT) == int(not package)
    if not package:
        assert last.endswith(_NEXT)


@pytest.mark.parametrize("as_json", [False, True])
def test_refused_run_has_no_next_step(tmp_path, monkeypatch, capsys, as_json):
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    wiring.seed(ctx.home, wiring.LOCAL, None)
    ctx.result = wiring.fence.FenceResult("inventory_gap")
    assert wiring.main([*_CMD, "--json"] if as_json else _CMD) == 1
    out = capsys.readouterr().out
    assert "discover_failed" in out and _NEXT not in out
    assert "fast_stop" not in ctx.events


def test_next_step_names_every_stopped_service():
    # 飞书适配器和监护单元也被停时，只给网关的启动命令会让飞书一直断着。
    plan = [("网关", 1, ("gateway", "start", "--ready-timeout", "60")),
            ("适配器", 2, ("adapter", "start", "--daemon", "--channel", "feishu")),
            ("监护服务", None, ())]
    services = SimpleNamespace(unit="my-agent-supervisor.service", restore_plan=lambda: plan)
    assert storage_export._next_step(services).endswith(
        "不回退，运行 my-agent gateway start，再运行 my-agent adapter start --daemon --channel feishu，"
        "再运行 systemctl --user start my-agent-supervisor.service 恢复服务。")
    supervised = SimpleNamespace(unit=None, restore_plan=lambda: [("监护", 3, ("gateway", "supervisor-start"))])
    assert storage_export._next_step(supervised).endswith("不回退，运行 my-agent gateway supervisor-start 恢复服务。")
    nothing = SimpleNamespace(unit=None, restore_plan=lambda: [])
    assert storage_export._next_step(nothing) == _NEXT
