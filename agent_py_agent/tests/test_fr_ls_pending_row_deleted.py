"""Gemini review A P1-2: a regular K2a round that stopped after publishing its pending checkpoint must not
wedge for good when the pending row is deleted before the next slice (foreground delete or TTL prune)."""
from __future__ import annotations

import pytest

from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.tests.test_fr_ls_j1_deferred_young_bodies import (
    DAY,
    _add,
    _exists,
    _read,
    _settle,
    _setup,
)


@pytest.mark.parametrize("feishu", [False, True])
def test_deleted_pending_row_does_not_wedge_the_regular_round(tmp_path, monkeypatch, feishu):
    env = _setup(tmp_path, monkeypatch, feishu=feishu)
    s = env.store
    rows = [_add(s, f"old-{i}", env.ts - 10 * DAY, monkeypatch) for i in range(3)]
    publish = bodies._publish_pending
    seen = []

    def stop_at_durable_boundary(page, pending):
        publish(page, pending)
        seen.append(pending)
        raise InterruptedError("fixture stopping after the checkpoint, before unlink")

    with monkeypatch.context() as step:
        step.setattr(bodies, "_publish_pending", stop_at_durable_boundary)
        for _ in range(48):
            work = bodies.WorkspacePass(layout=env.layout, plan=env.plan)
            if bodies.eligible(env.root, work=work):
                bodies.activate_stores(env.root, ready=True, proof_for=None, deadline_s=float("inf"), work=work)
            if seen:
                break
    cursor, _, _ = _read(s)
    assert seen and cursor["pending"] and cursor["pending"][1] == seen[0][1]
    victim = next(r for r in rows if r.id == seen[0][1])
    # The owner deletes that record before the next idle slice; the store has no K2a ticket on this path.
    assert s.delete_record(victim.id)
    env.plan = bodies.WorkspacePass().plan
    _settle(env)
    cursor, _, inventory = _read(s)
    assert cursor["pending"] is None and "pending_version" not in cursor
    survivors = [r for r in rows if r.id != victim.id]
    assert not any(_exists(s, r) for r in survivors)
    assert len(inventory) == len(survivors)
