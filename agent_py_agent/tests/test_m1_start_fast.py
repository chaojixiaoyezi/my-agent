"""启动器只做管理动作；接班门开放后才允许预订到期轮次。"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
from agent_py_agent.cli import gateway_loops as loops


def test_start_for_same_live_generation_never_imports_serving_stack(tmp_path):
    # 独立解释器检查真实 CLI 路由。登记的就是测试子进程，不发信号、不启动监听器。
    script = """
        import os, sys
        from pathlib import Path
        from agent_py_agent.agent.gateway_parts.daemon_control import get_running_pid, write_pid_record
        from agent_py_agent.cli.common import cold_gateway_paths, frozen_gateway_arguments
        from agent_py_agent.cli.parser import build_parser, main

        root = Path(sys.argv[1])
        config = root / "start.yaml"
        config.write_text(f"my_agent_home: {root}\\ngateway_workspace: {root / 'gateway'}\\n"
                          "gateway_port: 0\\nenable_plugins: false\\n", encoding="utf-8")
        argv = ["--config", str(config), "gateway", "start", "--ready-timeout", "45"]
        args = frozen_gateway_arguments(build_parser().parse_args(argv))
        paths = cold_gateway_paths(args)
        assert paths.root == root / "gateway"
        write_pid_record(paths.pid)
        assert get_running_pid(paths.pid) == os.getpid()
        assert main(argv) == 0
        assert get_running_pid(paths.pid) == os.getpid()
        assert "agent_py_agent.agent.gateway_parts.http_service" not in sys.modules
        assert "agent_py_agent.cli.gateway_loops" not in sys.modules
        assert "agent_py_agent.agent.core" not in sys.modules
    """
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script), str(tmp_path)],
        env={**os.environ, "MY_AGENT_HOME": str(tmp_path)},
        cwd=Path(__file__).resolve().parents[2], timeout=150, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr[-1200:]
    assert "pid=" in result.stdout


@pytest.mark.parametrize("phase", ["absent", "ready", "finishing", "interrupted"])
def test_background_due_lease_starts_after_publication_in_order(tmp_path, monkeypatch, phase):
    index = SchedulerDueIndex(tmp_path / "scheduler_due.sqlite3")
    owners = [
        {"provider": "feishu", "kind": "user", "id": "ou_early"},
        {"provider": "local", "kind": "main", "id": "main"},
        {"provider": "feishu", "kind": "user", "id": "ou_later"},
    ]
    for i in (2, 1, 0):
        index.publish_due(owners[i], 10.0 + i, now=1.0)
    index.publish_due({"provider": "feishu", "kind": "user", "id": "ou_future"}, 90.0, now=1.0)
    seen, ticks, closed = [], [], []
    stop = SimpleNamespace(stopped=False)
    stop.is_set = lambda: stop.stopped
    ready = SimpleNamespace(published=phase in {"ready", "absent"})
    ready.is_set = lambda: ready.published

    def publish_or_cancel(timeout):
        assert timeout > 0 and not seen and not ticks
        stop.stopped = phase == "interrupted"
        ready.published = not stop.stopped
        return ready.published

    ready.wait = publish_or_cancel
    context = SimpleNamespace()
    if phase != "absent":
        context.cold_start_ready_event = ready
    monkeypatch.setattr(loops, "_BackgroundMainSupervisor", lambda ctx: SimpleNamespace(poll_interval=1))
    for name in ("_start_orphan_reconcile_loop", "_start_owner_maintenance_loop", "_start_storage_migration_loop",
                 "_start_older_data_pass"):
        monkeypatch.setattr(loops, name, lambda *args: None)

    def due(*args):
        assert ready.published and not stop.is_set()
        # 旧代关停后成熟的三项，沿真实投影按两行翻页；原租约阻止同一拍重复领取。
        for _ in range(3):
            seen.extend(row.owner_id for row in index.claim_due_owners(now=15, limit=2, lease_seconds=30))

    monkeypatch.setattr(loops, "_start_scheduler_due_loop", due)
    monkeypatch.setattr(loops, "_run_background_main_ticks", lambda *args: ticks.append(ready.published))
    monkeypatch.setattr(loops, "_shutdown_background_main", lambda *args: closed.append(True))
    loops._gateway_background_main_loop(context, stop)
    assert closed == [True]
    assert ticks == ([] if stop.stopped else [True])
    if stop.stopped:
        assert not seen
        assert len(index.claim_due_owners(now=16, limit=10)) == 3
    else:
        assert seen == ["ou_early", "main", "ou_later"]


@pytest.mark.parametrize("bind_ok", [True, False])
def test_standalone_dispatches_inventory_only_on_successful_publication(tmp_path, monkeypatch, bind_ok):
    from agent_py_agent.agent.gateway_parts import io
    from agent_py_agent.cli import gateway_process as process
    from agent_py_agent.tests.test_plan_w1_lifecycle import fixture_context

    context = fixture_context(tmp_path, monkeypatch)
    context.agent.root = tmp_path
    generation = object()
    phases = []

    def older_data(_context):
        return SimpleNamespace(before_opening=lambda checkpoint: checkpoint("") or phases.append("older data"))

    def publish(request):
        assert not request.context.cold_start_ready_event.is_set()
        if not bind_ok:
            raise OSError("synthetic bind failure")
        phases.append("published")
        return (SimpleNamespace(), None, None, None, None)

    def inventory(paths, held):
        assert paths is context.paths and held is generation
        assert context.cold_start_ready_event.is_set()
        phases.append("inventory")

    monkeypatch.setattr(process, "make_agent", lambda _: context.agent)
    monkeypatch.setattr(process, "gateway_paths", lambda _: context.paths)
    monkeypatch.setattr(process, "_gateway_run_context_from_args", lambda _: context)
    monkeypatch.setattr(process, "_preflight_required_local_credential", lambda _: None)
    monkeypatch.setattr(process, "take_restart_marker", lambda _: None)
    monkeypatch.setitem(context.__dict__, "older_data", older_data(context))
    monkeypatch.setattr(process, "_cmd_gateway_run_threads", publish)
    monkeypatch.setattr(io, "start_gateway_lock_inventory", inventory)
    # 发布后即终止模拟，避免安装宿主信号处理器或启动服务。
    class Published(Exception):
        pass

    def after_publish(*args):
        raise Published

    monkeypatch.setattr(process, "_install_gateway_signal_handlers", after_publish)
    args = SimpleNamespace(config=tmp_path / "agent.yaml")
    if bind_ok:
        with pytest.raises(Published):
            process._run_standalone_gateway(args, generation)
    else:
        assert process._run_standalone_gateway(args, generation) == 2
    assert phases == ["older data", *(["published", "inventory"] if bind_ok else [])]
