"""真实策展模型调用结果不确定时保留已有租约和磁盘游标。"""
import threading
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.bounded_call import BoundedCallExitUnconfirmedError
from agent_py_agent.agent.memory_store import curator_lease
from agent_py_agent.agent.memory_store.curator import _run_context
from agent_py_agent.agent.memory_store.curator_models import CuratorModelRoute, MemoryCuratorConfig
from agent_py_agent.agent.memory_store.curator_state import CuratorLeaseRequest
from agent_py_agent.tests.test_memory_curator_v2 import _conversation, _service


def _case(tmp_path, backend, agent=None):
    root = tmp_path / "curator-data"
    store, thread, message = _conversation(root)
    owner_id = "" if agent is None else agent.home_paths.owner_id
    service = _service(root, backend, store, owner_id=owner_id,
                       config=MemoryCuratorConfig(timeout_seconds=1, max_retries=0, max_input_chars=40000))
    if agent is not None:
        agent.memory_curator = service
    service.request("admin")
    return service, thread, message


def _assert_retained(service, pending_before):
    state = service.state_store.load()
    assert state.active_lease.get("phase") == "executing", state.to_dict()
    assert state.active_lease.get("lease_id")
    assert state.pending_reasons == pending_before.pending_reasons
    assert state.pending_reason_generations == pending_before.pending_reason_generations
    assert state.per_thread_cursors == pending_before.per_thread_cursors
    assert state.last_processed_audit_event_id == pending_before.last_processed_audit_event_id
    assert state.last_failure_code == pending_before.last_failure_code
    assert service.run_log.list() == []
    assert service.candidate_service.list() == []


class _SchemaShapedExitUnknown(BoundedCallExitUnconfirmedError, ValueError):
    pass


def test_typed_unknown_cannot_use_default_model_schema_fallback(tmp_path, monkeypatch):
    error = _SchemaShapedExitUnknown("bounded-call:fixture", "worker_exit_unconfirmed")
    calls = []

    selected_backend, fallback = object(), object()
    service, _thread, _message = _case(tmp_path, selected_backend)

    # 只在原选定后端注入未退出异常，备用模型不应收到同一份工作。
    def extract(backend, _context, _batch):
        calls.append("selected" if backend is selected_backend else "fallback")
        if backend is selected_backend:
            raise error
        return "fallback-result"

    monkeypatch.setattr(service, "_extract_with", extract)
    state, lease = service.committer.recover_and_acquire(CuratorLeaseRequest("admin", "fixture", 120, None))
    context_value = _run_context("admin", state, lease)
    context_value.route.update(backend=service.backend, is_default=False,
                               default=CuratorModelRoute("default", fallback, "fake", "default", is_default=True))
    batch = service._collect(state, include_formal=True)
    with pytest.raises(type(error)) as caught:
        service._extract_for_route(context_value, batch)
    assert caught.value is error and calls == ["selected"]
    assert "failure_warnings" not in context_value.route and "fallback_warnings" not in context_value.route


def test_interruption_guard_keeps_executing_for_original_typed_unknown(tmp_path):
    error = BoundedCallExitUnconfirmedError("bounded-call:fixture", "worker_exit_unconfirmed")
    service, _thread, _message = _case(tmp_path, SimpleNamespace())
    _state, lease = service.committer.recover_and_acquire(CuratorLeaseRequest("admin", "fixture", 120, None))
    before = service.state_store.path.read_bytes()
    with pytest.raises(type(error)) as caught:
        with curator_lease.curator_lease_interruption_guard(service.state_store, lease["lease_id"]):
            raise error
    assert caught.value is error and service.state_store.path.read_bytes() == before


def test_error_code_spoof_keeps_original_ordinary_failure_and_lease_cleanup(tmp_path):
    calls = []
    error = RuntimeError("synthetic ordinary provider failure")
    error.error_code = BoundedCallExitUnconfirmedError.error_code

    def generate(*_args, **_kwargs):
        calls.append("provider")
        raise error

    service, _thread, _message = _case(tmp_path, SimpleNamespace(generate_structured=generate))
    result = service.run(reason="admin")
    assert result.status == "failed" and result.failure_code == "CURATOR_MODEL_FAILED"
    assert calls == ["provider"] and service.state_store.load().active_lease == {}
    assert len(service.run_log.list()) == 1 and service.state_store.load().per_thread_cursors == {}


def test_backend_canonical_subclass_reaches_real_service_without_schema_reclassification(
    tmp_path,
):

    error = _SchemaShapedExitUnknown("bounded-call:fixture", "worker_exit_unconfirmed")
    calls = []

    # 唯一替身是无网络provider错误；claim/state/bounded/backend重试和service出口均为实际产品链。
    def generate(*_args, **_kwargs):
        calls.append(threading.current_thread())
        raise error

    service, _thread, _message = _case(tmp_path, SimpleNamespace(generate_structured=generate))
    pending = service.state_store.load()
    with pytest.raises(type(error)) as caught:
        service.run(reason="admin")
    assert caught.value is error and len(calls) == 1 and calls[0] is not threading.current_thread()
    _assert_retained(service, pending)
