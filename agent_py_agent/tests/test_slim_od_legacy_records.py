import json

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.store_wake_publication import published_signal
from agent_py_agent.agent.gateway_parts.input_delivery_service import (
    gateway_input_receipt_path,
    read_gateway_input_receipt,
    require_gateway_prepared_identity,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.tooling.process_session_store import ProcessSessionStore
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.test_process_session_store import _running


@pytest.mark.parametrize("kind", ("observations", "guidance"))
def test_pre_sqlite_ack_maps_are_ignored(tmp_path, kind):
    owner = resolve_owner_home(tmp_path, OwnerIdentity.provider_user("feishu", "fixture-owner"))
    store = ConversationStore(owner.home_dir / "conversations")
    if kind == "observations":
        path = store.storage.observation_handled_path
        index = store.observations._index
        ack, lookup = index.ack, index.handled
    else:
        path = store.storage.guidance_delivered_path
        index = store.guidance.ledger.pending_index()
        ack, lookup = index.mark_delivered, index.delivered_many
    path.parent.mkdir(parents=True, exist_ok=True)
    original = b'{"old-only":10}'
    path.write_bytes(original)
    ack(["current"], 20)
    assert lookup(["current", "old-only"]) == {"current": 20}
    assert path.read_bytes() == original


def test_old_wake_receipt_is_skipped(tmp_path):
    store = ConversationStore(tmp_path / "conversation")
    storage = store.storage
    path = storage.wake_dedupe_path("thread", "key")
    path.parent.mkdir(parents=True, exist_ok=True)
    original = b'{"schema_version":"wake_dedupe.v1","thread_id":"thread","dedupe_key":"key","wake_signal_id":"old"}'
    path.write_bytes(original)
    assert published_signal(storage, "thread", "key") is None
    with pytest.raises(DataCorruptionError, match="retired receipt"):
        store.wakes.raise_signal({"thread_id": "thread", "dedupe_key": "key", "summary": "new signal"})
    assert path.read_bytes() == original


def test_old_gateway_input_receipt_is_skipped(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    path = gateway_input_receipt_path(paths, "retired")
    path.parent.mkdir(parents=True)
    original = b'{"schema_version":"gateway_input_receipt.v1","request_id":"retired","disposition":"pending"}'
    path.write_bytes(original)
    assert read_gateway_input_receipt(paths, "retired") is None
    with pytest.raises(DataCorruptionError) as error:
        require_gateway_prepared_identity(paths, {"id": "retired"})
    assert error.value.reason_code == "INPUT_RECEIPT_LEGACY_SCHEMA"
    assert path.read_bytes() == original


@pytest.mark.parametrize("schema", ["managed_process_session.v1", "managed_process_session.v2"])
def test_retired_process_record_is_skipped(tmp_path, schema):
    store = ProcessSessionStore(tmp_path)
    store.write(_running("bg-current"))
    v3 = _running("bg-shared", schema="managed_process_session.v3")
    v3.pop("retain_until_consumed")
    store.write(v3)
    payload = _running("bg-old", schema=schema)
    payload.pop("activation_scope")
    payload.pop("retain_until_consumed")
    path = store.record_path("bg-old")
    original = json.dumps(payload).encode()
    path.write_bytes(original)
    assert not store.load("bg-old").record
    with pytest.raises(ValueError, match="retired managed process"):
        store.write(_running("bg-old"))
    records, errors = store.list_records()
    assert [record["session_id"] for record in records] == ["bg-current", "bg-shared"]
    assert errors == []
    assert path.read_bytes() == original
