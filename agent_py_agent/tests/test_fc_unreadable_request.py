"""One unreadable request in the queue is sealed with a reason and holds up nobody behind it."""
from __future__ import annotations

import json

from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_ready_index import select_ready_requests
from agent_py_agent.tests.kept_helpers import kept_text, put_kept


def test_an_unreadable_request_is_sealed_and_the_next_one_is_served(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    good = {"id": "good", "kind": "ask", "prompt": "你好", "status": "pending", "created_at": 2.0}
    put_kept(paths.inbox / "bad.json", b"{ not json")
    put_kept(paths.inbox / "good.json", json.dumps(good))
    found = dict(select_ready_requests(paths.inbox).candidates)
    assert set(found) == {paths.inbox / "bad.json", paths.inbox / "good.json"}
    assert found[paths.inbox / "bad.json"] == {} and found[paths.inbox / "good.json"]["id"] == "good"
    assert claim_request(paths, paths.inbox / "bad.json") is None
    assert claim_request(paths, paths.inbox / "good.json") is not None
    assert "bad" in kept_text(paths.failed / "bad.json")
    assert not select_ready_requests(paths.inbox).candidates
