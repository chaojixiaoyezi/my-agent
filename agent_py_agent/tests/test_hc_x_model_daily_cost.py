"""普通模型和 Compact 共用宿主每日成本账本。"""

import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.model import llm_metrics
from agent_py_agent.agent.agent_core.tool_model_generation import (
    ModelGenerateParams,
    generate_model_response,
)
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.conversation.auxiliary_model_call import (
    AuxiliaryModelCallRequest,
    generate_auxiliary_model_response,
)
from agent_py_agent.agent.llm_scale import cost_ledger
from agent_py_agent.agent.observability import metrics
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.settings.parameter_registry import parameter_registry
from agent_py_agent.agent.settings.user_config_capability import EFFECT_GATEWAY_RESTART
from agent_py_agent.tests.test_tool_model_generation import _tool_loop_params

_MODEL = "claude-sonnet-4-6"
_DAY = "2026-11-20"
_A = "fixture-private-owner-a"
_B = "fixture-private-owner-b"


class _CostBackend:
    name = "fixture-budgeted-backend"
    model_name = _MODEL

    def generate(self, prompt, on_chunk=None):
        assert prompt in {"fixture-secret-normal", "fixture-secret-compact"}
        return ModelResponse("fixture-secret-response", self.name, usage={
            "input_tokens": 1_000_000, "output_tokens": 0, "private_field": "fixture-secret-usage",
        })


@pytest.fixture
def observed_costs(monkeypatch):
    registry = metrics.MetricsRegistry()
    memory = cost_ledger.CostLedger()
    monkeypatch.setattr(metrics, "_DEFAULT_REGISTRY", registry)
    monkeypatch.setattr(llm_metrics, "_METRICS", None)
    monkeypatch.setattr(cost_ledger, "_GLOBAL_LEDGER", memory)

    class FrozenDay(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is timezone.utc
            return cls(2026, 11, 20, 23, 59, tzinfo=timezone.utc)

    monkeypatch.setattr(cost_ledger, "datetime", FrozenDay)
    return registry, memory


def _agent(directory, owner, *, mode="daily"):
    return SimpleNamespace(
        config=AgentConfig(model_name=_MODEL, my_agent_owner_id=owner, local_cost_persistence=mode),
        home_paths=SimpleNamespace(system_metrics_dir=directory),
        backend=_CostBackend(),
    )


def _normal(agent, run):
    params = replace(_tool_loop_params(), request_id=f"{run}.request", run_id=run)
    return generate_model_response(ModelGenerateParams(agent, params, "fixture-secret-normal", 0))


def _compact(agent, run):
    return generate_auxiliary_model_response(AuxiliaryModelCallRequest(
        agent=agent, prompt="fixture-secret-compact", request_id=f"{run}.request", run_id=run,
        purpose="conversation_compact_summary",
    ))


def _reopen(database):
    script = (
        "import json,sys;"
        "from pathlib import Path;"
        "from agent_py_agent.agent.llm_scale.cost_ledger import CostLedger;"
        "ledger=CostLedger(database=Path(sys.argv[1]));"
        "from datetime import date;"
        "print(json.dumps([ledger.total_cost(),ledger.tenant_day_cost(sys.argv[2],date.fromisoformat(sys.argv[4])),"
        "ledger.tenant_day_cost(sys.argv[3],date.fromisoformat(sys.argv[4])),ledger.run_cost('fixture-private-main')]))"
    )
    options = ["-X", "gil=0"] if hasattr(sys, "_is_gil_enabled") and not sys._is_gil_enabled() else []
    output = subprocess.check_output([sys.executable, *options, "-c", script, str(database), _A, _B, _DAY],
                                     text=True, timeout=60)
    return json.loads(output)


def test_normal_and_compact_share_utc_day_across_restart(tmp_path, observed_costs):
    registry, memory = observed_costs
    metrics_dir = tmp_path / "system" / "metrics"
    a, b = _agent(metrics_dir, _A), _agent(metrics_dir, _B)
    assert _normal(a, "fixture-private-main").text == "fixture-secret-response"
    assert _compact(a, "fixture-private-compact").text == "fixture-secret-response"
    assert _normal(b, "fixture-private-other").text == "fixture-secret-response"
    ledger = llm_metrics.cost_ledger_for_agent(a)
    assert ledger is llm_metrics.cost_ledger_for_agent(b)
    assert ledger.flush(timeout=10)
    database = metrics_dir / "local-model-cost.sqlite3"
    with closing(sqlite3.connect(database)) as connection:
        assert set(connection.execute("SELECT tenant, day, usd FROM cost_totals")) == {
            ("", "", 9.0), (_A, "", 6.0), (_B, "", 3.0), (_A, _DAY, 6.0), (_B, _DAY, 3.0),
        }
    assert memory.total_cost() == 0
    assert _reopen(database) == [9.0, 6.0, 3.0, 0.0]
    exposition = registry.render()
    assert 'agent_llm_cost_usd_total{model="claude-sonnet-4-6"} 9' in exposition
    assert "fixture-private" not in exposition and "fixture-secret" not in exposition


def test_model_memory_and_daily_write_failure_share_fixed_metrics(tmp_path, observed_costs):
    registry, memory = observed_costs
    unused = tmp_path / "unused"
    memory_agent = _agent(unused, _A, mode="memory")
    _normal(memory_agent, "fixture-private-memory-main")
    _compact(memory_agent, "fixture-private-memory-compact")
    assert memory.tenant_cost(_A) == 6.0
    assert not unused.exists()

    obstructed = tmp_path / "not-a-directory"
    obstructed.write_text("fixture-secret-path")
    writer = _agent(obstructed, _B)
    ledger = llm_metrics.cost_ledger_for_agent(writer)
    assert _normal(writer, "fixture-private-error-main").text == "fixture-secret-response"
    assert _compact(writer, "fixture-private-error-compact").text == "fixture-secret-response"
    deadline = time.monotonic() + 10
    assert ledger.flush(timeout=10)
    assert ledger.run_cost("fixture-private-error-main") == 3.0
    assert ledger.run_cost("fixture-private-error-compact") == 3.0
    coverage = ledger.coverage()
    assert coverage["process_status"] == "partial" and coverage["process_persistence_errors"] == 2
    assert coverage["last_persistence_error_code"]
    # flush 只证明队列结算；写者在锁外发指标，回到空队列时再次通知同一个条件。
    expected = 'agent_llm_cost_accounting_issues_total{reason="write_error"} 2'
    with ledger._condition:
        assert ledger._condition.wait_for(
            lambda: expected in registry.render().splitlines(), timeout=max(0, deadline - time.monotonic())
        )
    exposition = registry.render()
    assert expected in exposition.splitlines()
    assert "fixture-private" not in exposition and "fixture-secret" not in exposition


def test_cost_configuration_uses_default_yaml_and_deployment_registry(tmp_path):
    default_yaml = Path(__file__).resolve().parents[1] / "config" / "agent_config.yaml"
    assert AgentConfig().local_cost_persistence == load_config(default_yaml).local_cost_persistence == "daily"
    config_file = tmp_path / "cost.yaml"
    config_file.write_text("local_cost_persistence: memory\n")
    assert load_config(config_file).local_cost_persistence == "memory"
    for invalid in ("false", "weekly"):
        config_file.write_text(f"local_cost_persistence: {invalid}\n")
        with pytest.raises(ValueError, match="local_cost_persistence"):
            load_config(config_file)
    spec = parameter_registry()["local_cost_persistence"]
    assert (spec.default, spec.range) == ("daily", "daily|memory")
    assert spec.tier == "deployment" and not spec.writable and spec.effect == EFFECT_GATEWAY_RESTART
