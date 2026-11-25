"""S4-6：服务主循环在预热之后再冻结一次 GC 永久代。

启动时那次 gc.freeze() 冻不到其后陆续建成的缓存、索引与懒加载模块；自由线程运行时每次回收都是全量，
空载诊断里一次回收 75–98 ms。

锁定：
- 运行满 GATEWAY_GC_REFREEZE_AFTER_SECONDS 后先 gc.collect() 再 gc.freeze()，整个服务循环只做一次；
- 未到时间不额外回收或冻结；退出时原 finally 的 gc.unfreeze() 照样释放整个永久代；
- 再冻结出错只记录，不中断服务循环。
"""
from __future__ import annotations

import gc
from types import SimpleNamespace

import pytest

from agent_py_agent.cli import gateway_process


@pytest.fixture
def service_loop(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(gateway_process.gc, "freeze", lambda: calls.append("freeze"))
    monkeypatch.setattr(gateway_process.gc, "unfreeze", lambda: calls.append("unfreeze"))
    monkeypatch.setattr(gateway_process.gc, "collect", lambda *args: calls.append("collect") or 0)
    monkeypatch.setattr(gateway_process, "_gateway_context_process_identity", lambda context: {})
    context = SimpleNamespace(config=None, paths=SimpleNamespace(stop_request=tmp_path / "no-stop"),
                              process_started_at=0)

    def run(ticks):
        reports = iter([None] * (ticks - 1) + [{"summary": "fixture complete"}])

        def drain(*_args):
            calls.append("tick")
            return next(reports)

        monkeypatch.setattr(gateway_process, "drain_for_requested_restart", drain)
        assert gateway_process._run_gateway_service_loop(context) == {"summary": "fixture complete"}
        return calls

    return run


def test_service_loop_refreezes_once_after_warmup(service_loop, monkeypatch):
    monkeypatch.setattr(gateway_process, "GATEWAY_GC_REFREEZE_AFTER_SECONDS", 0.0)
    calls = service_loop(3)
    assert calls == ["freeze", "collect", "freeze", "tick", "tick", "tick", "unfreeze"], "先回收再冻结，只做一次"


def test_service_loop_does_not_refreeze_before_warmup(service_loop):
    assert gateway_process.GATEWAY_GC_REFREEZE_AFTER_SECONDS >= 60
    calls = service_loop(2)
    assert calls == ["freeze", "tick", "tick", "unfreeze"]


def test_refreeze_failure_is_logged_and_the_loop_keeps_running(service_loop, monkeypatch):
    monkeypatch.setattr(gateway_process, "GATEWAY_GC_REFREEZE_AFTER_SECONDS", 0.0)
    errors = []
    monkeypatch.setattr(gateway_process, "_print_gateway_loop_error",
                        lambda stage, worker, error: errors.append((stage, str(error))))

    def broken():
        raise MemoryError("no room")

    monkeypatch.setattr(gateway_process.gc, "get_freeze_count", broken)
    calls = service_loop(2)
    assert calls == ["freeze", "tick", "tick", "unfreeze"]
    assert errors == [("gateway.gc.refreeze", "MemoryError")]


def test_refreeze_moves_live_objects_into_the_permanent_generation():
    gc.unfreeze()
    try:
        before = gc.get_freeze_count()
        keep = [[] for _ in range(1000)]  # 列表受 GC 跟踪，冻结后计入永久代
        gateway_process._refreeze_gateway_heap()
        assert gc.get_freeze_count() >= before + len(keep)
    finally:
        gc.unfreeze()
