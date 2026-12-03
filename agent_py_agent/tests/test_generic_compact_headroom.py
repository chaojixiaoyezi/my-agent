from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.compact_calibration import CompactRequestCalibration
from agent_py_agent.agent.conversation.compact_headroom import (
    EmptyFloor,
    MeasuredTable,
    admit_compact_headroom,
    prove_fixed_floor,
)
from agent_py_agent.agent.conversation.tool_discovery import (
    _rediscoverable_cold_order,
    _wire_tools_removed_in_order,
)


def _table(names, tokens):
    return MeasuredTable(names, tokens, tokens, repr(names), object())


def test_healthy_equals_target_reuses_original_without_cold_or_probe():
    baseline = _table(("second", "first"), 98)

    def unexpected(*_args):
        pytest.fail("健康路径不能枚举冷名或投影备选表")

    result = admit_compact_headroom(baseline, recovery_target=98, ceiling=99,
                                    cold_order=unexpected, measure=unexpected)
    assert result.status == "healthy" and result.chosen is baseline


def test_pressure_passes_growth_and_stops_on_first_healthy_wire():
    baseline = _table(("fixed", "old", "recent", "mid", "last"), 110)
    measurements = []

    def measure(names):
        measurements.append(names)
        return _table(names, (130, 119, 50)[len(measurements) - 1])

    result = admit_compact_headroom(
        baseline, recovery_target=50, ceiling=100, cold_order=lambda: ("mid", "old", "last", "recent"),
        measure=measure,
    )
    assert result.status == "healthy"
    assert measurements == [
        ("fixed", "old", "recent", "last"), ("fixed", "recent", "last"), ("fixed", "recent"),
    ]
    assert result.chosen.names == measurements[-1]


def test_pressure_rejects_equal_ceiling_and_invalid_candidate_projection():
    baseline = _table(("tool",), 99)
    rejected = admit_compact_headroom(
        baseline, recovery_target=99, ceiling=99, cold_order=lambda: (), measure=lambda _: None,
    )
    assert rejected.status == "over_ceiling" and rejected.complete
    unknown = admit_compact_headroom(
        baseline, recovery_target=90, ceiling=110, cold_order=lambda: ("tool",), measure=lambda _: None,
    )
    assert unknown.status == "best_effort" and not unknown.complete and unknown.chosen is baseline


def test_unverified_later_probe_does_not_discard_measured_best_effort():
    baseline = _table(("older", "last"), 120)
    smaller = _table(("last",), 90)
    result = admit_compact_headroom(
        baseline, recovery_target=80, ceiling=100, cold_order=lambda: ("older", "last"),
        measure=lambda names: smaller if names == smaller.names else None,
    )
    assert result.status == "best_effort" and result.chosen is smaller
    assert not result.complete


def test_fixed_floor_requires_all_tables_and_includes_calibration_discontinuity():
    baseline = _table(("cold",), 110)
    decision = admit_compact_headroom(
        baseline, recovery_target=40, ceiling=45, cold_order=lambda: ("cold",), measure=lambda n: _table(n, 99),
    )
    seen = []

    def measure(names):
        seen.append(names)
        return EmptyFloor(98, repr(names), True, "surface")

    calibration = CompactRequestCalibration(raw_estimated_tokens=100, provider_input_tokens=10)
    assert prove_fixed_floor(decision, ceiling=45, measure_empty=measure, calibration=calibration) is None
    assert prove_fixed_floor(decision, ceiling=45, measure_empty=measure).lower_bound == 98
    assert seen[-2:] == [("cold",), ()]
    assert prove_fixed_floor(decision, ceiling=45, measure_empty=lambda n: measure(n) if n else None) is None


def _wire(names, *, system="fixed", mark=False):
    tools = tuple({"name": name, "input_schema": {"type": "object"}} for name in names)
    if mark:
        tools[-1]["cache_control"] = {"type": "ephemeral"}
    return SimpleNamespace(tool_names=names, tools=tools, payload={"system": system, "tools": list(tools)})


def test_effective_reduction_must_preserve_payload_and_fixed_tool_cache_bytes():
    old = _wire(("fixed", "cold", "cold-last"), mark=True)
    assert _wire_tools_removed_in_order(old, _wire(("fixed", "cold"), mark=True), {"cold-last"},
                                        cold_names={"cold", "cold-last"})
    assert not _wire_tools_removed_in_order(old, _wire(("fixed",), mark=True), {"cold", "cold-last"},
                                            cold_names={"cold", "cold-last"})
    assert not _wire_tools_removed_in_order(old, _wire(("fixed", "cold"), system="new", mark=True), {"cold-last"},
                                            cold_names={"cold", "cold-last"})


def test_rediscoverable_order_protects_canonical_retained_tool_use(tmp_path, monkeypatch):
    from agent_py_agent.tests.test_compactcall_websocket import _setup

    agent, thread, _prior, _records = _setup(tmp_path, monkeypatch, False)
    snapshot = agent.tools.runtime_snapshot()
    retained, cold = "read_file", "write_file"
    assert all(snapshot.runtime(name) is not None for name in (retained, cold))
    params = SimpleNamespace(
        tool_runtime_snapshot=snapshot,
        provider_history_messages=[
            {"role": "user", "content": [{"type": "tool_use", "name": cold}]},
            {"role": "assistant", "content": [{"type": "tool_use", "name": retained}]},
        ],
    )
    current = SimpleNamespace(loaded_tool_names=(retained, cold), metadata={
        **thread.metadata, "discovered_tool_history": [retained, cold],
    })
    assert _rediscoverable_cold_order(agent, params, current, _wire(("tool_search", retained, cold)), ()) == (cold,)
