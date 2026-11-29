"""S1-6（V2-W8）：就绪索引与终态投影段的错误行带脱敏定位字段；供应重派的决策不再静默。"""
from __future__ import annotations

import json
import re
import sqlite3
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep
from agent_py_agent.agent.gateway_parts import request_ready_index
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.cli import gateway_loops

_SECRET_SHAPES = re.compile(r"sk-[A-Za-z0-9]{8,}|bearer\s|api[_-]?key|token|secret", re.IGNORECASE)


def _busy_store(tmp_path, monkeypatch, message="database is locked"):
    # 真实 agent 层存储类的方法里抛 sqlite3.OperationalError；车道自身的派发者帧不能被当成存储类。
    def busy(self):
        raise sqlite3.OperationalError(message)

    monkeypatch.setattr(RecoveryPendingIndex, "terminal_work_state", busy)
    return RecoveryPendingIndex(tmp_path / "gateway")


def _dispatcher(tmp_path):
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher._commit_background_segment = lambda operation, watermark: operation()
    dispatcher.paths = gateway_paths_from_root((tmp_path / "gateway").resolve())
    dispatcher.paths.inbox.mkdir(parents=True, exist_ok=True)
    dispatcher.bootstrap_agent = SimpleNamespace(config=AgentConfig())
    dispatcher._admission_gate = None
    return dispatcher


def _last_error(capsys):
    lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith("[gateway-loop-error] ")]
    return json.loads(lines[-1].removeprefix("[gateway-loop-error] "))


def _assert_located(report, *, phase, context, worker, detail="database is locked"):
    assert report["store_class"] == "RecoveryPendingIndex" and report["phase"] == phase and report["attempt"] == 1
    assert report["context"] == context and report["worker_id"] == worker
    assert detail not in json.dumps({key: report[key] for key in ("store_class", "phase", "attempt")})


def test_ready_index_failure_names_store_phase_and_attempt(tmp_path, monkeypatch, capsys):
    # 使用非锁争用 OperationalError，避免与 ready-index 首次锁争用 deferral（R5-F04）耦合，保留定位字段与 attempt=1 契约。
    store = _busy_store(tmp_path, monkeypatch, message="disk I/O error")
    monkeypatch.setattr(request_ready_index, "reconcile_ready_slice", lambda *_args, **_kwargs: store.terminal_work_state())
    _dispatcher(tmp_path)._ready_index_lane_step(())
    _assert_located(_last_error(capsys), phase="ready_index_reconcile", context="gateway_ready_index.reconcile",
                    worker="ready-index", detail="disk I/O error")


def test_terminal_projection_failure_names_store_phase_and_attempt(tmp_path, monkeypatch, capsys):
    store = _busy_store(tmp_path, monkeypatch)
    monkeypatch.setattr(gateway_loops, "repair_gateway_terminal_projections",
                        lambda *_args, **_kwargs: store.terminal_work_state())
    dispatcher = _dispatcher(tmp_path)
    dispatcher._terminal_projection_startup = False
    dispatcher._projection_backoff = gateway_loops.LoopErrorBackoff()
    dispatcher._run_segment(gateway_loops._PROJECTION_SITE, dispatcher._projection_backoff,
                            dispatcher._project_terminals_once)
    _assert_located(_last_error(capsys), phase="terminal_projection",
                    context="gateway_terminal_projection.iteration", worker="terminal-projector")


@pytest.mark.parametrize(("summary", "printed"), [
    ({"provider_supply_redispatched": 0, "provider_supply_window_deferred": 4, "provider_window_wait_seconds": 12.5},
     True),
    ({"provider_supply_redispatched": 0,
      "provider_supply_recovery_blocks": [{"run_id": "run-1", "reason": "authority_unconfirmed"}]}, True),
    ({"provider_supply_redispatched": 0, "running_reclaimed": 0, "provider_supply_start_status": ""}, False),
])
def test_provider_supply_decisions_are_logged_without_secrets(monkeypatch, capsys, summary, printed):
    monkeypatch.setattr(capability_auto_sweep, "supervise_stalled_orphans", lambda _agent: dict(summary))
    report = gateway_loops._GatewayOrphanReconciler._sweep(None, "owner-a")
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("[gateway-orphan-reconcile] ")]
    assert len(lines) == (1 if printed else 0)
    if printed:
        assert json.loads(lines[0].removeprefix("[gateway-orphan-reconcile] ")) == report == {"owner": "owner-a",
                                                                                               **summary}
        assert not _SECRET_SHAPES.search(lines[0])
