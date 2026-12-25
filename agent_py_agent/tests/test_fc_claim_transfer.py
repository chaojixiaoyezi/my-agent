"""领取一条请求：看过它以后、真正领走之前，别的进程可能刚写了停止，或者已经领走。那一笔不能被旧样子盖掉。"""
from concurrent.futures import ThreadPoolExecutor
from time import time

import pytest

from agent_py_agent.agent.gateway_parts import io, queue_service
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.observability.concurrency_metrics import _metrics
from agent_py_agent.agent.user_space import kept_files


@pytest.fixture
def pending(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    kept_files.enable_gateway_on_startup(paths.root)
    payload = {"id": "one", "user_id": "local", "prompt": "你好", "status": "pending", "created_at": time()}
    yield paths, io.write_gateway_request(paths, payload), payload
    kept_files.close_connections(paths.root)


@pytest.mark.parametrize("target", ["pending", "processing"])
def test_claim_leaves_a_request_alone_that_changed_in_between(pending, monkeypatch, target):
    paths, path, payload = pending
    processing = paths.processing / path.name
    changed = path if target == "pending" else processing
    update = {**payload, "cancel_requested": True, "turn_phase": "closing"}
    original, waited = queue_service._gateway_claim_payload, _metrics().gateway_queue_wait
    counted = waited._counts[()][-1]

    def overlap(root, observed, dest):
        candidate = original(root, observed, dest)
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(io.write_json_file_atomic, changed, update).result(timeout=10)
        return candidate

    with monkeypatch.context() as patched:
        patched.setattr(queue_service, "_gateway_claim_payload", overlap)
        with io.gateway_request_deadline_scope(30):
            assert queue_service.claim_request(paths, path) is None
            assert not io.gateway_request_effect_started()
    assert io.read_json_file(changed) == update
    assert kept_files.exists(path)
    assert kept_files.exists(processing) == (target == "processing")
    assert waited._counts[()][-1] == counted, "没有领到就不算一次排队"


def test_waiting_time_is_counted_once_when_the_request_is_taken(pending):
    paths, path, _payload = pending
    waited = _metrics().gateway_queue_wait
    counted = waited._counts[()][-1]
    claim = queue_service.claim_request(paths, path)
    assert claim is not None and claim.lease_epoch == 1
    assert waited._counts[()][-1] == counted + 1
