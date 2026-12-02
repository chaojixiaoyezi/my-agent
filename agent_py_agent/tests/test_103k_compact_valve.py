from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.backends.tool_schema import tool_model_specs_to_anthropic_tools
from agent_py_agent.agent.conversation import compact_request_budget
from agent_py_agent.agent.conversation.compact import (
    ConversationCompactOptions,
    prepare_conversation_context,
)
from agent_py_agent.agent.conversation.compact_projection import ConversationCompactProjection
from agent_py_agent.agent.conversation.compact_provider_surface import (
    ConversationCompactProviderSurface,
)
from agent_py_agent.agent.conversation.compact_tool_admission import (
    CompactToolPlan,
    plan_compact_tool_headroom,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.tool_discovery import (
    PENDING_DISCOVERED_TOOLS_KEY,
    eligible_cold_compact_tool_names,
    persist_discovered_tools,
    record_session_discovered_tools,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.models import (
    TOOL_DISCOVERY_ENTRY_NAMES,
    BaseTool,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from agent_py_agent.agent.tooling.tool_search_state import ordered_tool_names
from agent_py_agent.tests.test_b2w2b_s208_compact_admission import (
    _agent_and_thread,
    _transcript_generation,
)


def _tool_digest(specs: dict[str, ToolModelSpec], names: tuple[str, ...]) -> str:
    rendered = tool_model_specs_to_anthropic_tools([specs[n] for n in names])
    return hashlib.sha256(json.dumps(rendered, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _search_capable_registry(
    specs_list: list[ToolModelSpec],
    *,
    deferred_categories: tuple[str, ...] = ("deferred",),
    preloaded: tuple[str, ...] = (),
    surface_eager: frozenset[str] = frozenset({"tool_search"}),
    search_available: bool = True,
    search_category: str = "search",
):
    specs = {spec.name: spec for spec in specs_list}
    search_spec = ToolModelSpec(
        "tool_search",
        "search tools",
        {"type": "object", "properties": {"action": {"type": "string", "enum": ["search", "load"]}}},
        hints=ToolModelHints(category=search_category),
    )
    specs["tool_search"] = search_spec
    runtimes = {
        name: SimpleNamespace(
            model_spec=spec,
            availability=SimpleNamespace(available=(search_available if name == "tool_search" else True)),
            exposure=SimpleNamespace(model_visible=True),
        )
        for name, spec in specs.items()
    }
    deferred_set = set(deferred_categories)

    def model_visible_specs(*, allowed_tools=None, loaded_tool_names=None, runtime_snapshot=None):
        del runtime_snapshot
        allowed_set = set(allowed_tools) if allowed_tools is not None else None
        loaded_set = set(loaded_tool_names or ())
        out = []
        seen = set()
        for name in (loaded_tool_names or ()):
            if name in specs and (allowed_set is None or name in allowed_set):
                out.append(specs[name])
                seen.add(name)
        for name, spec in specs.items():
            if name in seen:
                continue
            if allowed_set is not None and name not in allowed_set:
                continue
            if name in TOOL_DISCOVERY_ENTRY_NAMES or name in preloaded or name in surface_eager:
                out.append(spec)
                seen.add(name)
                continue
            is_cat_deferred = spec.category in deferred_set and allowed_set is None
            is_decl_deferred = bool(getattr(spec.hints, "default_deferred", False)) and search_available and (
                search_category not in deferred_set
            )
            if is_cat_deferred or is_decl_deferred:
                if name in loaded_set:
                    out.append(spec)
                    seen.add(name)
            else:
                out.append(spec)
                seen.add(name)
        return out

    snapshot = SimpleNamespace(
        available_tool_names=frozenset(specs),
        loaded_tool_names=(),
        specs=tuple(specs.values()),
        runtimes=tuple(runtimes.values()),
        preloaded_tool_names=tuple(preloaded),
        surface_eager_names=frozenset(surface_eager),
        presentation_deferred_names=frozenset(),
        allowed_tools=None,
        runtime=lambda name: runtimes.get(name),
    )
    registry = SimpleNamespace(
        model_visible_specs=model_visible_specs,
        runtime_snapshot=lambda: snapshot,
        catalog_deferred_categories=tuple(deferred_categories),
    )
    return registry, snapshot, specs


def test_healthy_compact_preserves_block1_bytes_and_order(tmp_path, monkeypatch):
    monkeypatch.setattr(
        compact_request_budget,
        "generate_auxiliary_model_response",
        lambda _req: ModelResponse(text="关键摘要。", backend="fake"),
    )
    names = ("alpha", "zeta", "beta", "omega")
    agent, store, thread, _snap, specs = _agent_and_thread(
        tmp_path, names, {"alpha": 200, "zeta": 250, "beta": 300, "omega": 350},
    )
    before_digest = _tool_digest(specs, names)
    res = _transcript_generation(agent, store, thread, 1, 25_000, 103_000)
    assert res.compacted
    assert res.thread.loaded_tool_names == names
    assert _tool_digest(specs, res.thread.loaded_tool_names) == before_digest

    # Direct valve check guarantees 0 re-measurements when healthy.
    calls: list[tuple[str, ...]] = []
    plan = plan_compact_tool_headroom(
        names,
        baseline_tokens=30_000,
        baseline_projection=ConversationCompactProjection(30_000, object()),
        target_tokens=30_000,
        input_ceiling_tokens=103_000,
        measure=lambda cand: calls.append(cand) or (1_000, ConversationCompactProjection(1_000, object(), effective_loaded_tool_names_applied=True, admitted_loaded_tool_names=cand)),
        cold_tool_names=names,
    )
    assert isinstance(plan, CompactToolPlan)
    assert plan.disposition == "preserved"
    assert plan.measurements == 0
    assert calls == []
    assert plan.loaded_tool_names == names
    assert plan.removed_tool_names == ()


def test_healthy_compact_preserves_exposed_table_above_count_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(
        compact_request_budget,
        "generate_auxiliary_model_response",
        lambda _req: ModelResponse(text="关键摘要。", backend="fake"),
    )
    names = tuple(f"tool_{idx:02d}" for idx in range(40))
    agent, store, thread, _snap, specs = _agent_and_thread(
        tmp_path, names, dict.fromkeys(names, 120),
    )
    res = _transcript_generation(agent, store, thread, 1, 28_000, 103_000)
    assert res.compacted
    assert len(res.thread.loaded_tool_names) == 40
    assert res.thread.loaded_tool_names == names
    assert _tool_digest(specs, res.thread.loaded_tool_names) == _tool_digest(specs, names)


def test_healthy_compact_does_not_promote_pending_discoveries(tmp_path, monkeypatch):
    monkeypatch.setattr(
        compact_request_budget,
        "generate_auxiliary_model_response",
        lambda _req: ModelResponse(text="关键摘要。", backend="fake"),
    )
    names = ("tool_a", "tool_b")
    pending = ("late_p1", "late_p2")
    agent, store, thread, _snap, _specs = _agent_and_thread(
        tmp_path, names, dict.fromkeys((*names, *pending), 120),
    )
    params = SimpleNamespace(task_attributes={"conversation_thread_id": thread.thread_id})
    assert record_session_discovered_tools(agent, pending, params=params, native=False)
    res = _transcript_generation(agent, store, thread, 1, 25_000, 103_000)
    assert res.compacted
    assert res.thread.loaded_tool_names == names
    assert res.thread.metadata[PENDING_DISCOVERED_TOOLS_KEY] == list(pending)


def test_under32_heavy_table_recovers_to_target():
    baseline = ("core_a", "cold_heavy", "cold_small", "pinned_b")
    token_cost = {"core_a": 10_000, "pinned_b": 10_000, "cold_heavy": 80_000, "cold_small": 10_000}

    def measure_sum(cand: tuple[str, ...]):
        toks = sum(token_cost[n] for n in cand)
        return toks, ConversationCompactProjection(
            toks, object(), effective_loaded_tool_names_applied=True, admitted_loaded_tool_names=cand,
        )

    plan = plan_compact_tool_headroom(
        baseline,
        baseline_tokens=110_000,
        baseline_projection=ConversationCompactProjection(110_000, object()),
        target_tokens=30_000,
        input_ceiling_tokens=103_000,
        measure=measure_sum,
        cold_tool_names=("cold_heavy", "cold_small"),
        protected_tool_names=frozenset({"core_a", "pinned_b"}),
    )
    assert plan.disposition == "recovered"
    assert plan.tokens == 30_000
    assert plan.removed_tool_names == ("cold_heavy",)
    assert plan.loaded_tool_names == ("core_a", "cold_small", "pinned_b")

    # Numerical regression matrix: 110000->30000, 90000->45000, 40000->20000
    p1 = plan_compact_tool_headroom(
        ("heavy", "keep"),
        baseline_tokens=110_000,
        baseline_projection=ConversationCompactProjection(110_000, object()),
        target_tokens=30_000,
        input_ceiling_tokens=103_000,
        measure=lambda c: (30_000, ConversationCompactProjection(30_000, object(), effective_loaded_tool_names_applied=True, admitted_loaded_tool_names=c)),
        cold_tool_names=("heavy",),
        protected_tool_names=frozenset({"keep"}),
    )
    assert (p1.disposition, p1.tokens, p1.loaded_tool_names) == ("recovered", 30_000, ("keep",))

    p2 = plan_compact_tool_headroom(
        ("heavy", "keep"),
        baseline_tokens=90_000,
        baseline_projection=ConversationCompactProjection(90_000, object()),
        target_tokens=30_000,
        input_ceiling_tokens=103_000,
        measure=lambda c: (45_000, ConversationCompactProjection(45_000, object(), effective_loaded_tool_names_applied=True, admitted_loaded_tool_names=c)),
        cold_tool_names=("heavy",),
        protected_tool_names=frozenset({"keep"}),
    )
    assert (p2.disposition, p2.tokens, p2.loaded_tool_names, p2.removed_tool_names) == (
        "target_unreachable", 45_000, ("keep",), ("heavy",),
    )

    p3 = plan_compact_tool_headroom(
        ("heavy", "keep"),
        baseline_tokens=40_000,
        baseline_projection=ConversationCompactProjection(40_000, object()),
        target_tokens=30_000,
        input_ceiling_tokens=103_000,
        measure=lambda c: (20_000, ConversationCompactProjection(20_000, object(), effective_loaded_tool_names_applied=True, admitted_loaded_tool_names=c)),
        cold_tool_names=("heavy",),
        protected_tool_names=frozenset({"keep"}),
    )
    assert (p3.disposition, p3.tokens, p3.loaded_tool_names) == ("recovered", 20_000, ("keep",))


def test_target_and_strict_ceiling_boundaries():
    proj = ConversationCompactProjection(30_000, object())

    def measure(c):
        return (
            25_000,
            ConversationCompactProjection(
                25_000, object(), effective_loaded_tool_names_applied=True, admitted_loaded_tool_names=c,
            ),
        )

    # Exactly at target_tokens and strictly below ceiling -> preserved
    at_target = plan_compact_tool_headroom(
        ("cold", "keep"), baseline_tokens=30_000, baseline_projection=proj,
        target_tokens=30_000, input_ceiling_tokens=30_001, measure=measure, cold_tool_names=("cold",),
    )
    assert (at_target.disposition, at_target.measurements, at_target.loaded_tool_names) == ("preserved", 0, ("cold", "keep"))

    # Equal to input_ceiling_tokens MUST breach strict `< ceiling` inequality
    at_ceiling = plan_compact_tool_headroom(
        ("cold", "keep"), baseline_tokens=30_000, baseline_projection=proj,
        target_tokens=30_000, input_ceiling_tokens=30_000, measure=measure, cold_tool_names=("cold",),
    )
    assert (at_ceiling.disposition, at_ceiling.measurements, at_ceiling.loaded_tool_names) == ("recovered", 1, ("keep",))

    # Omitted ceiling falls back cleanly to <= target_tokens
    no_ceiling_ok = plan_compact_tool_headroom(
        ("cold", "keep"), baseline_tokens=30_000, baseline_projection=proj,
        target_tokens=30_000, input_ceiling_tokens=None, measure=measure, cold_tool_names=("cold",),
    )
    assert (no_ceiling_ok.disposition, no_ceiling_ok.measurements) == ("preserved", 0)


def test_protected_and_eager_tools_never_evict(tmp_path):
    store = ConversationStore(tmp_path / "store")
    thread = store.threads.get_or_create({
        "canonical_user_id": "local/valve",
        "channel": "test",
        "channel_conversation_id": "valve",
        "channel_user_id": "local/valve",
    })
    loaded = ("tool_search", "core_eager", "preload_t", "surface_t", "pinned_t", "retained_t", "cold_a", "cold_b")
    thread = store.threads.update_atomic(
        thread.thread_id,
        lambda t: replace(
            t,
            loaded_tool_names=loaded,
            metadata={
                **t.metadata,
                "discovered_tool_history": ["cold_a", "cold_b", "pinned_t", "retained_t"],
                "pinned_tool_names": ["pinned_t"],
            },
        ),
    )
    specs = [
        ToolModelSpec("core_eager", "core", {"type": "object", "properties": {}}, hints=ToolModelHints(category="core")),
        ToolModelSpec("preload_t", "pre", {"type": "object", "properties": {}},
                      hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="pre")),
        ToolModelSpec("surface_t", "surf", {"type": "object", "properties": {}},
                      hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="surf")),
        ToolModelSpec("pinned_t", "pin", {"type": "object", "properties": {}},
                      hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="pin")),
        ToolModelSpec("retained_t", "ret", {"type": "object", "properties": {}},
                      hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="ret")),
        ToolModelSpec("cold_a", "ca", {"type": "object", "properties": {}},
                      hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="ca")),
        ToolModelSpec("cold_b", "cb", {"type": "object", "properties": {}},
                      hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="cb")),
    ]
    registry, snapshot, _ = _search_capable_registry(
        specs,
        preloaded=("preload_t",),
        surface_eager=frozenset({"tool_search", "surface_t"}),
    )
    agent = SimpleNamespace(tools=registry, _tool_runtime_snapshot=lambda: snapshot)
    cold = eligible_cold_compact_tool_names(
        agent, thread, protected_tool_names=frozenset({"retained_t"}),
    )
    assert cold == ("cold_a", "cold_b")

    # When search cannot load or search category is deferred, nothing is evictable.
    reg_no_search, snap_no_search, _ = _search_capable_registry(specs, search_available=False)
    assert eligible_cold_compact_tool_names(
        SimpleNamespace(tools=reg_no_search), thread, runtime_snapshot=snap_no_search,
    ) == ()
    reg_def_search, snap_def_search, _ = _search_capable_registry(specs, deferred_categories=("deferred", "search"))
    assert eligible_cold_compact_tool_names(
        SimpleNamespace(tools=reg_def_search), thread, runtime_snapshot=snap_def_search,
    ) == ()


def test_survivor_order_and_cold_priority_are_stable(tmp_path):
    store = ConversationStore(tmp_path / "store")
    thread = store.threads.get_or_create({
        "canonical_user_id": "local/order",
        "channel": "test",
        "channel_conversation_id": "order",
        "channel_user_id": "local/order",
    })
    # Deliberately out of history order in loaded_tool_names
    baseline = ("hot_new", "cold_oldest", "pin_mid", "cold_second", "warm_used")
    thread = store.threads.update_atomic(
        thread.thread_id,
        lambda t: replace(
            t,
            loaded_tool_names=baseline,
            metadata={
                **t.metadata,
                "discovered_tool_history": ["cold_oldest", "cold_second", "warm_used", "pin_mid", "hot_new"],
                "discovered_tool_revisions": {"cold_oldest": 1, "cold_second": 2, "warm_used": 2, "hot_new": 4},
                "pinned_tool_names": ["pin_mid"],
            },
        ),
    )
    specs = [
        ToolModelSpec(name, name, {"type": "object", "properties": {}},
                      hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary=name))
        for name in baseline
    ]
    registry, snapshot, _ = _search_capable_registry(specs)
    agent = SimpleNamespace(tools=registry, _tool_runtime_snapshot=lambda: snapshot)
    cold = eligible_cold_compact_tool_names(
        agent, thread, recent_used_tool_names=("warm_used",),
    )
    # cold_oldest (rev 1, not recent) -> cold_second (rev 2, not recent) -> hot_new (rev 4, not recent) -> warm_used (recent)
    assert cold == ("cold_oldest", "cold_second", "hot_new", "warm_used")

    plan = plan_compact_tool_headroom(
        baseline,
        baseline_tokens=110_000,
        baseline_projection=ConversationCompactProjection(110_000, object()),
        target_tokens=30_000,
        input_ceiling_tokens=103_000,
        measure=lambda cand: (
            (29_000 if len(cand) <= 3 else 50_000),
            ConversationCompactProjection(
                29_000 if len(cand) <= 3 else 50_000,
                object(),
                effective_loaded_tool_names_applied=True,
                admitted_loaded_tool_names=cand,
            ),
        ),
        cold_tool_names=cold,
        protected_tool_names=frozenset({"pin_mid"}),
    )
    assert plan.removed_tool_names == ("cold_oldest", "cold_second")
    assert plan.loaded_tool_names == ("hot_new", "pin_mid", "warm_used")


def test_measure_every_removal_across_calibration_discontinuity():
    baseline = ("c1", "c2", "c3", "keep")

    def measure_knee(cand: tuple[str, ...]):
        if cand == ("c2", "c3", "keep"):
            # Calibration knee jumps UP on first eviction!
            toks = 115_000
        elif cand == ("c3", "keep"):
            toks = 28_000
        else:
            toks = 120_000
        return toks, ConversationCompactProjection(
            toks, object(), effective_loaded_tool_names_applied=True, admitted_loaded_tool_names=cand,
        )

    plan = plan_compact_tool_headroom(
        baseline,
        baseline_tokens=110_000,
        baseline_projection=ConversationCompactProjection(110_000, object()),
        target_tokens=30_000,
        input_ceiling_tokens=103_000,
        measure=measure_knee,
        cold_tool_names=("c1", "c2", "c3"),
        protected_tool_names=frozenset({"keep"}),
    )
    assert plan.disposition == "recovered"
    assert plan.measurements == 2
    assert plan.removed_tool_names == ("c1", "c2")
    assert plan.loaded_tool_names == ("c3", "keep")
    assert plan.tokens == 28_000


def test_projection_unavailable_never_claims_recovery():
    baseline = ("cold_a", "keep")
    base_proj = ConversationCompactProjection(110_000, object())

    for bad_measure in (
        lambda _cand: None,
        lambda _cand: (1_000, None),
        lambda _cand: (1_000, ConversationCompactProjection(1_000, object(), effective_loaded_tool_names_applied=False)),
        lambda _cand: (1_000, ConversationCompactProjection(1_000, object(), effective_loaded_tool_names_applied=True, admitted_loaded_tool_names=("wrong",))),
    ):
        plan = plan_compact_tool_headroom(
            baseline,
            baseline_tokens=110_000,
            baseline_projection=base_proj,
            target_tokens=30_000,
            input_ceiling_tokens=103_000,
            measure=bad_measure,
            cold_tool_names=("cold_a",),
            protected_tool_names=frozenset({"keep"}),
        )
        assert plan.disposition == "unmeasurable"
        assert plan.loaded_tool_names == baseline
        assert plan.removed_tool_names == ()
        assert plan.tokens == 110_000


def test_irreducible_floor_has_bounded_truthful_outcome():
    # Over ceiling with no cold tools -> bounded 0 measurements, over_ceiling
    no_cold = plan_compact_tool_headroom(
        ("keep_a", "keep_b"),
        baseline_tokens=110_000,
        baseline_projection=ConversationCompactProjection(110_000, object()),
        target_tokens=30_000,
        input_ceiling_tokens=103_000,
        measure=lambda _c: (1_000, None),
        cold_tool_names=(),
        protected_tool_names=frozenset({"keep_a", "keep_b"}),
    )
    assert (no_cold.disposition, no_cold.measurements, no_cold.loaded_tool_names) == (
        "over_ceiling", 0, ("keep_a", "keep_b"),
    )

    # All cold tools evicted still >= ceiling -> over_ceiling with bounded scans
    calls: list[tuple[str, ...]] = []
    still_over = plan_compact_tool_headroom(
        ("c1", "c2", "keep"),
        baseline_tokens=115_000,
        baseline_projection=ConversationCompactProjection(115_000, object()),
        target_tokens=30_000,
        input_ceiling_tokens=103_000,
        measure=lambda c: calls.append(c) or (108_000, ConversationCompactProjection(108_000, object(), effective_loaded_tool_names_applied=True, admitted_loaded_tool_names=c)),
        cold_tool_names=("c1", "c2"),
        protected_tool_names=frozenset({"keep"}),
    )
    assert still_over.disposition == "over_ceiling"
    assert still_over.measurements == 2
    assert len(calls) == 2


def test_evicted_names_remain_searchable_without_resurrection(tmp_path):
    store = ConversationStore(tmp_path / "store")
    thread = store.threads.get_or_create({
        "canonical_user_id": "local/search",
        "channel": "test",
        "channel_conversation_id": "search",
        "channel_user_id": "local/search",
    })
    agent = SimpleAgent(AgentConfig(
        tool_catalog_mode="deferred",
        tool_catalog_deferred_categories=["deferred"],
    ), tmp_path / "root")
    reg = agent.tools

    base_policy = ToolRuntimePolicy(effect_resolver=reg.tools["read_file"].runtime_policy.effect_resolver)

    class _DummyTool(BaseTool):
        def __init__(self, spec: ToolModelSpec) -> None:
            self.model_spec = spec
            self.runtime_policy = base_policy

        def execute(self, arguments, context):
            del arguments, context
            return "ok"

    reg.register(_DummyTool(ToolModelSpec(
        name="cold_evicted",
        description="searchable deferred tool",
        input_schema={"type": "object", "properties": {"x": {"type": "string"}}},
        hints=ToolModelHints(category="deferred", default_deferred=True, deferred_summary="searchable deferred tool"),
    )))
    reg.register(_DummyTool(ToolModelSpec(
        name="keep",
        description="core keep tool",
        input_schema={"type": "object", "properties": {}},
        hints=ToolModelHints(category="core"),
    )))
    agent.conversation_store = store
    thread = store.threads.update_atomic(
        thread.thread_id,
        lambda t: replace(
            t,
            loaded_tool_names=("cold_evicted", "keep"),
            metadata={**t.metadata, "discovered_tool_history": ["cold_evicted", "keep"], "pinned_tool_names": ["keep"]},
        ),
    )

    from agent_py_agent.agent.conversation.models import ConversationCompactCommit

    updated = store.threads.update_compact_state(
        thread.thread_id,
        commit=ConversationCompactCommit(
            summary="s", operation_evidence={}, checkpoint_id="ckpt-1",
            compacted_through_message_id="", compacted_through_byte_offset=0,
            source_messages=1, source_tool_pairs=0, publish_thread_view=True,
        ),
        expected_generation=thread.compact_generation,
        active_loaded_tool_names=("keep",),
        baseline_loaded_tool_names=("cold_evicted", "keep"),
    )
    assert updated.loaded_tool_names == ("keep",)
    snap = reg.runtime_snapshot()
    # Remains hidden from direct table without loaded_tool_names, yet stays in snapshot & searchable.
    visible_names = [s.name for s in reg.model_visible_specs(loaded_tool_names=list(updated.loaded_tool_names), runtime_snapshot=snap)]
    assert "cold_evicted" not in visible_names
    assert snap.runtime("cold_evicted") is not None

    # W2 tool_schema_detail(inline_only=True) guard: must NOT load, pin, or record history/revisions.
    params = SimpleNamespace(task_attributes={"conversation_thread_id": thread.thread_id})
    persist_discovered_tools(
        agent,
        params,
        {
            "tool": "tool_search",
            "tool_result_envelope": {
                "tool_search": {"loaded_tool_names": ["cold_evicted"]},
                "tool_schema_detail": {"inline_only": True, "tool_names": ["cold_evicted"]},
            },
        },
    )
    after_detail = store.threads.load(thread.thread_id)
    assert after_detail.loaded_tool_names == ("keep",)
    assert ordered_tool_names(after_detail.metadata.get("discovered_tool_history", ())) == ("cold_evicted", "keep")
    assert "cold_evicted" not in (after_detail.metadata.get("discovered_tool_revisions") or {})
