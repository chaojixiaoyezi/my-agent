"""后台策展从 owner 原始状态领取。前台占用、来源换代和越权收尾均用真实账本验证。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.request_scope import foreground_model_scope
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.memory_store.curator_state import (
    CuratorLeaseLostError,
    CuratorSuccessCommit,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, _owner_home_dir
from agent_py_agent.tests.test_curator_dispatch_eligibility import _quiet_case
from agent_py_agent.tests.test_memory_curator_v2 import _service, _StaticStructuredBackend


def _claim(service):
    service.request("admin")
    _, lease = service.state_store.acquire(reason="admin", config_revision=service.config.revision(), lease_seconds=60)
    return lease


def _complete(service, lease):
    return service.state_store.commit_success(CuratorSuccessCommit(
        lease_id=lease["lease_id"], run_id=lease["run_id"], reason="admin", per_thread_cursors={},
        last_processed_audit_event_id="", processed_messages=0, processed_audit_events=0,
        candidate_count=0, daily_event_count=0,
    ))


def test_busy_original_curator_retains_pending_work_without_model_or_state_write(tmp_path):
    _, _, _, service, backend = _quiet_case(tmp_path)
    backend.api_base = "http://synthetic-model.invalid/v1"
    service.request("admin")
    before = service.state_store.path.read_bytes()
    with foreground_model_scope(SimpleNamespace(api_base=backend.api_base)):
        result = service.run_if_due()
        assert (result.status, result.reason) == ("busy", "admin")
    assert service.state_store.path.read_bytes() == before
    assert backend.calls == 0
    assert service.run_if_due().status == "succeeded"
    assert service.state_store.load().pending_reasons == []


@pytest.mark.parametrize("change", ["changed", "removed"])
def test_original_completion_does_not_consume_new_or_removed_source(tmp_path, change):
    _, _, _, service, backend = _quiet_case(tmp_path)
    lease = _claim(service)
    store = service.state_store
    if change == "changed":
        service.request("admin")
        generation = store.load().pending_reason_generations["admin"]
        _complete(service, lease)
        after = store.load()
        assert after.pending_reasons == ["admin"]
        assert after.pending_reason_generations["admin"] == generation
    else:
        store.path.unlink()
        with pytest.raises(CuratorLeaseLostError):
            _complete(service, lease)
        assert not store.path.exists()
    assert backend.calls == 0 and service.candidate_service.list() == []


def test_another_owner_cannot_complete_or_release_original_work(tmp_path):
    def owner_service(name):
        owner = OwnerIdentity.provider_user("local", name)
        home = _owner_home_dir(tmp_path / "home", owner)
        service = _service(home, _StaticStructuredBackend({}), ConversationStore(home / "conversations"),
                           owner_id=owner.owner_id, timezone_name="UTC")
        assert service.state_store.path.is_relative_to(home)
        return service

    original, other = owner_service("first"), owner_service("second")
    original_lease, other_lease = _claim(original), _claim(other)
    before = [service.state_store.path.read_bytes() for service in (original, other)]
    with pytest.raises(CuratorLeaseLostError):
        _complete(original, other_lease)
    assert before == [service.state_store.path.read_bytes() for service in (original, other)]
    assert original.state_store.assert_lease(original_lease["lease_id"]).active_lease == original_lease
