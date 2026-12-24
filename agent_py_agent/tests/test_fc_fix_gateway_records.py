"""普通合成网关记录：文件与入库路径的调度和保全语义。"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager

import pytest

from agent_py_agent.agent.gateway_parts import queue_service
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_exists, kept_json, put_kept


@pytest.fixture
def paths(tmp_path):
    root = tmp_path / "gateway"
    root.mkdir()
    kept_files.enable_root(root, scope="gateway")
    try:
        yield gateway_paths_from_root(root)
    finally:
        kept_files.close_connections(root, scope="gateway")


def test_claim_opens_durable_outer_transaction(paths, monkeypatch):
    pending = paths.inbox / "normal.json"
    put_kept(pending, {"id": "normal", "kind": "ask", "goal": "合成问题", "status": "pending"})
    original = kept_files.transaction
    modes = []

    @contextmanager
    def observe(root, *args, **kwargs):
        modes.append(kwargs.get("durable", True))
        with original(root, *args, **kwargs) as value:
            yield value

    monkeypatch.setattr(kept_files, "transaction", observe)
    assert queue_service.claim_request(paths, pending) is not None
    assert modes and modes[0] is True
    assert not kept_exists(pending)
    assert kept_json(paths.processing / pending.name)["id"] == "normal"


def test_ready_wakes_after_outer_commit(paths, monkeypatch):
    from agent_py_agent.agent.gateway_parts import request_event_hub, request_ready_index

    pending = paths.inbox / "visible.json"
    payload = {"id": "visible", "status": "pending"}
    observed = []
    monkeypatch.setattr(request_event_hub, "notify_dispatch_ready",
                        lambda root: observed.append((root, kept_json(pending))))
    with kept_files.transaction(paths.root):
        with ExitStack() as callbacks:
            with request_ready_index.pending_ready_change(pending, payload, after_ready=callbacks.callback):
                put_kept(pending, payload)
        assert observed == []
    assert observed == [(paths.root, payload)]


def test_ready_due_and_wake_match_request_not_before(paths):
    from agent_py_agent.agent.gateway_parts.request_ready_index import select_ready_requests

    for name, extra in (("later", {}), ("stopping", {"cancel_requested": True}), ("final", {})):
        put_kept(paths.inbox / f"{name}.json", {"id": name, "not_before_at": 150, **extra})
    put_kept(paths.terminal / "final.json", {"id": "final"})
    put_kept(paths.inbox / "provider.json", {"id": "provider", "not_before_at": 150,
             "active_turn_recovery": {"schema_version": "gateway_active_turn_recovery.v1", "request_id": "provider",
                                      "provider_retry_deadline_at": 120}})
    early = select_ready_requests(paths.inbox, now=100)
    assert {p.stem for p, _ in early.candidates} == {"final", "stopping"}
    assert early.next_due == 120
    middle = select_ready_requests(paths.inbox, now=120)
    assert "provider" in {p.stem for p, _ in middle.candidates} and middle.next_due == 150
    assert "later" in {p.stem for p, _ in select_ready_requests(paths.inbox, now=150).candidates}
