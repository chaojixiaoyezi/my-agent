"""Single-turn fallback with owner-local synthetic catalogs and no transport."""
from dataclasses import dataclass, field
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent import gateway_model_observation as gateway
from agent_py_agent.agent import model_request_selection
from agent_py_agent.agent.agent_core import _tool_loop_service as loop
from agent_py_agent.agent.agent_core import native_tool_protocol
from agent_py_agent.agent.agent_core.runtime import loop_support
from agent_py_agent.agent.backends.errors import ProviderTimeoutError, ProviderTransientError
from agent_py_agent.agent.settings import model_scope as scope


class _Agent:
    config = scope.ModelScopedAttribute("config")
    backend = scope.ModelScopedAttribute("backend")


@dataclass
class _Params:
    request_id = "request"
    run_id = "run"
    context_scope = "conversation"
    source = "gateway"
    task_attributes = {"conversation_thread_id": "thread"}
    effective_on_chunk = compact_context = conversation_history_seed = None
    executed_tools = archive_tool_calls = ()
    tool_runtime_snapshot = ()
    tool_protocol_snapshot: object = None
    tool_ir_history: list = field(default_factory=list)
    provider_history_messages: list = field(default_factory=list)
    live_archive_state: dict = field(default_factory=dict)


@pytest.fixture(params=["tui", "feishu"])
def turn(request, monkeypatch):
    channel = request.param
    owner = "local/main" if channel == "tui" else "feishu/user/demo"
    thread = NS(thread_id="thread", owner_id=owner, model_profile_id="primary", model_selection_revision=1,
                model_selection_last_explicit_revision=1, model_selection_selected_at=1)
    agent = _Agent()
    agent.home_paths = NS(owner_id=owner)
    agent.conversation_store = NS(threads=NS(require={"thread": thread}.__getitem__))
    context = NS(agent=agent, request_id="request", request={"kind": "ask"})
    view = {"profiles": [], "can_share": channel == "tui"}
    models, probes, failures = {}, [], {}

    def add(key, name, modalities=("text",)):
        view["profiles"].append({"id": key, "input_modalities": modalities, "available": True})
        models[key] = NS(model_name=name, model_input_modalities=modalities, model_backend="echo",
                         api_key="", enable_tools=False, config_sources={"model_name": {"profile_id": key}})

    def probe(agent, **kwargs):
        name = agent.config.model_name
        probes.append(name)
        if name in failures:
            raise failures[name]
        return name

    def dependencies(agent, config):
        return scope.ModelScopeDependencies(agent, (("config", config), ("backend", NS(name="echo"))))

    add("primary", "春风")
    add("text", "清晨")
    agent.config = models["primary"]
    monkeypatch.setattr(gateway, "model_catalog_generation", lambda home: "generation")
    monkeypatch.setattr(gateway, "execute_model_profile_operation", lambda *a, **kw: view)
    monkeypatch.setattr(gateway, "selected_model_config", lambda agent, profile_id: models[profile_id])
    monkeypatch.setattr(gateway, "prepare_model_dependencies", dependencies)
    monkeypatch.setattr(native_tool_protocol, "select_tool_protocol", probe)
    monkeypatch.setattr(loop_support, "_empty_tool_runtime_snapshot", lambda *a: ())
    original = scope.model_selection_snapshot(thread, agent.config)
    supply = gateway.ForegroundSupply(context, original, channel)
    with scope.model_dependencies_scope(agent, scope.ModelScopeDependencies(agent, (), original)), (
        scope.model_dependency_lifetime(agent)
    ), model_request_selection.model_request_selection_scope(NS(supply=supply)):
        yield NS(agent=agent, params=_Params(), supply=supply, probes=probes, failures=failures, add=add)
    assert agent.config.model_name == "春风" and thread.model_profile_id == "primary"


@pytest.mark.parametrize("both", [False, True])
def test_typed_probe_timeout(turn, both):
    turn.failures["春风"] = ProviderTimeoutError("synthetic", stage="first_event")
    if both:
        turn.failures["清晨"] = ProviderTimeoutError("synthetic")
        with pytest.raises(gateway.ForegroundSupplyUnavailable, match="自动重试"):
            loop_support._tool_snapshots_for_run(turn.agent, turn.params)
    else:
        assert loop_support._tool_snapshots_for_run(turn.agent, turn.params)[1] == "清晨"
    assert turn.probes == ["春风", "清晨"]


def test_first_unanswered_sample_timeout(turn, monkeypatch):
    def timeout(*a, **kw):
        raise ProviderTimeoutError("synthetic", stage="first_event")

    monkeypatch.setattr(loop, "stale_subagent_attempt_message", lambda agent: None)
    monkeypatch.setattr(loop.capability_refresh, "refresh_subagent_capabilities", lambda agent, params: params)
    monkeypatch.setattr(loop, "begin_goal_model_turn", lambda *a: None)
    monkeypatch.setattr(loop, "sample_and_accept_model_response", timeout)
    monkeypatch.setattr(loop, "has_pending_turn_input", lambda *a: False)
    monkeypatch.setattr(loop, "input_wait_expression_failure", lambda *a: None)
    result = loop._model_turn_or_retry(turn.agent, turn.params, 0, 0)
    assert result.retry_after_provider_response and turn.agent.config.model_name == "清晨"
    assert turn.probes == ["清晨"]


def test_timeout_while_probing_backup(turn):
    turn.failures["清晨"] = ProviderTimeoutError("synthetic")
    with pytest.raises(gateway.ForegroundSupplyUnavailable, match="清晨"):
        turn.supply.on_failure(turn.agent, ProviderTransientError("synthetic"), turn.params)
    assert turn.probes == ["清晨"]


@pytest.mark.parametrize("tui", [True, False], ids=["tui", "feishu"])
def test_route_aliases_keep_preferred_authorized_row(tui):
    from agent_py_agent.agent.conversation.background_supply_backoff import alternate_supply_routes

    key = "00000000-0000-4000-8000-000000000001"
    shared = "shared:" + key
    alias = key if tui else "default"
    rows = [{"id": name, "available": True} for name in (shared, alias, "backup")]
    view = {"can_share": tui, "profiles": rows, "default_selected": alias, "initial_profile": shared}
    assert alternate_supply_routes(view, "backup") == [rows[1]]
    assert alternate_supply_routes(view, shared) == [rows[2]]
    assert alternate_supply_routes(view, alias) == [rows[2]]
    assert not alternate_supply_routes({**view, "profiles": rows[:2]}, shared)


@pytest.mark.parametrize("compatible", [True, False])
def test_historical_media_rechecks_cold_alternate(turn, compatible):
    from agent_py_agent.agent.backends.tool_ir import UserTurn

    turn.params.tool_ir_history.append(UserTurn("", media=({"sha256": "a" * 64, "media_type": "image/png"},)))
    if compatible:
        turn.add("vision", "明月", ("text", "image"))
    turn.failures["春风"] = ProviderTransientError("synthetic")
    _, turn.params.tool_protocol_snapshot = loop_support._tool_snapshots_for_run(turn.agent, turn.params)
    assert turn.probes == ["春风", "清晨"]
    if compatible:
        turn.supply.first_sample(turn.agent, turn.params)
        assert turn.probes == ["春风", "清晨", "明月"]
        assert turn.agent.config.model_name == turn.params.tool_protocol_snapshot == "明月"
        assert "春风" in turn.supply.prefix and "明月" in turn.supply.prefix
        assert turn.params.tool_ir_history[0].media
    else:
        with pytest.raises(gateway.ForegroundSupplyUnavailable) as caught:
            turn.supply.first_sample(turn.agent, turn.params)
        assert "春风" in str(caught.value) and "也连不上" not in str(caught.value)
        assert not turn.supply.prefix
