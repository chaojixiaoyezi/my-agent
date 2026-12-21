from __future__ import annotations

import pytest

from agent_py_agent.agent.agent_core import tool_ir_history
from agent_py_agent.agent.agent_core.model.context_estimate_cache import ContextEstimateMemo
from agent_py_agent.agent.backends import message_adapter
from agent_py_agent.agent.backends.tool_ir import UserTurn


def _prior_messages(count: int, *, repetitions: int = 14) -> list[dict]:
    return [
        {
            "role": "assistant" if index % 2 else "user",
            "content": [
                {
                    "type": "text",
                    "text": f"Inventory note {index}: "
                    + "Scheduled shipment quantity and destination are listed. " * repetitions,
                }
            ],
        }
        for index in range(count)
    ]


def _count_snapshot_work(monkeypatch) -> dict[str, int]:
    counts = {"projection_entries": 0, "prior_row_snapshots": 0}
    entry_bytes = tool_ir_history._projection_entry_bytes
    clone = tool_ir_history._clone_prior_value

    def count_entry(key, entry):
        counts["projection_entries"] += 1
        return entry_bytes(key, entry)

    def count_prior(value, *, _depth=0):
        counts["prior_row_snapshots"] += _depth == 0
        return clone(value, _depth=_depth)

    monkeypatch.setattr(tool_ir_history, "_projection_entry_bytes", count_entry)
    monkeypatch.setattr(tool_ir_history, "_clone_prior_value", count_prior)
    return counts


@pytest.mark.parametrize(
    ("prior_count", "prior_repetitions", "current_count"),
    [(512, 14, 1), (1024, 14, 1), (100, 31, 100)],
    ids=["512-prior", "1024-prior", "prior-and-current"],
)
def test_large_native_history_falls_back_before_building_a_snapshot(
    monkeypatch, prior_count, prior_repetitions, current_count,
):
    prior = _prior_messages(prior_count, repetitions=prior_repetitions)
    history = [
        UserTurn(f"Review inventory note {index}. " + "Confirm the shipment has arrived as planned. " * 40)
        for index in range(current_count)
    ]
    expected = message_adapter.project_native_history_messages(history, prior)
    memo = ContextEstimateMemo()
    counts = _count_snapshot_work(monkeypatch)
    for _ in range(2):
        counted = tool_ir_history.project_native_provider_messages(
            history, prior_messages=prior, memo=memo, copy_prior=False,
        )
        outgoing = tool_ir_history.project_native_provider_messages(history, prior_messages=prior, memo=memo)
        assert counted == outgoing == expected
        assert counted[0] is prior[0]
        outgoing[0]["content"][0]["text"] = "Local outbound edit."
        assert prior[0] == expected[0]
    assert memo.ir_projection() is None
    assert counts == {"projection_entries": 0, "prior_row_snapshots": 0}


@pytest.mark.parametrize(("prefix_repetitions", "tail_count"), [(1, 256), (4500, 96)])
def test_large_tail_skips_snapshot_without_replacing_the_warm_prefix(monkeypatch, prefix_repetitions, tail_count):
    prior = _prior_messages(4)
    first = [UserTurn("Summarize the inventory. " + "Check each shipment destination. " * prefix_repetitions)]
    expanded = [
        *first,
        *(
            UserTurn(f"Inventory follow-up {index}. " + "Verify the shipment schedule. " * 60)
            for index in range(tail_count)
        ),
    ]
    project = tool_ir_history.project_native_provider_messages
    memo = ContextEstimateMemo()
    project(first, prior_messages=prior, memo=memo)
    prefix = memo.ir_projection()
    assert prefix is not None
    counts = _count_snapshot_work(monkeypatch)

    actual = project(expanded, prior_messages=prior, memo=memo)
    assert actual == message_adapter.project_native_history_messages(expanded, prior)
    assert memo.ir_projection() is prefix
    assert counts == {"projection_entries": 0, "prior_row_snapshots": 0}


def test_short_native_history_reuses_cached_values_and_projects_only_the_added_turn(monkeypatch):
    prior = _prior_messages(4)
    history = [UserTurn("Summarize the inventory.")]
    adapter = message_adapter.project_native_history_messages
    calls = []

    def observe(items, previous=(), *, copy_prior=True):
        calls.append((len(items), len(previous)))
        return adapter(items, previous, copy_prior=copy_prior)

    monkeypatch.setattr(message_adapter, "project_native_history_messages", observe)
    project = tool_ir_history.project_native_provider_messages
    memo = ContextEstimateMemo()

    expected = adapter(history, prior)
    counted = project(history, prior_messages=prior, memo=memo, copy_prior=False)
    outgoing = project(history, prior_messages=prior, memo=memo)
    assert outgoing == counted == expected
    outgoing[0]["content"][0]["text"] = "Local outbound edit."
    assert prior[0] == expected[0]
    assert project(history, prior_messages=prior, memo=memo) == expected
    assert calls == [(1, 4)]

    history.append(UserTurn("Include the next shipment."))
    assert project(history, prior_messages=prior, memo=memo) == adapter(history, prior)
    assert calls == [(1, 4), (1, 0)]

    prior[0]["content"][0]["text"] = "Inventory was recounted."
    assert project(history, prior_messages=prior, memo=memo) == adapter(history, prior)
    assert calls == [(1, 4), (1, 0), (2, 4)]
