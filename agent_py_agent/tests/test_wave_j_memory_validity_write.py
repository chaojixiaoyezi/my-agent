"""正式记忆新增的有效区间去重合同。"""

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability.memory_tool import RememberTool
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.conversation.learning_source import user_dialogue_projection
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

_CONTENT = "处理归档时保留原文件时间戳。"
_START = "2000-01-01T00:00:00+00:00"
_END = "2099-01-01T00:00:00+00:00"


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_wave_j")],
                ids=["local-main", "feishu-owner"])
def owner_agent(request, tmp_path):
    identity = request.param
    root = tmp_path / "home"
    agent = SimpleAgent(
        AgentConfig(my_agent_home=str(root), prompt_files=[], my_agent_owner_provider=identity.provider,
                    my_agent_owner_kind=identity.owner_kind, my_agent_owner_id=identity.owner_id),
        tmp_path / "workspace",
    )
    owner = resolve_owner_home(root, identity)
    assert agent.home_paths.owner_id == owner.owner_id
    assert agent.memory.path == owner.long_term_jsonl

    channel = "feishu" if identity.provider == "feishu" else "internal"
    inbound = SimpleNamespace(channel=channel, channel_conversation_id="wave-j-chat",
                              channel_user_id=identity.owner_id)
    thread = agent.conversation_store.threads.get_or_create({
        **vars(inbound),
        "canonical_user_id": identity.owner_id,
        "owner_id": owner.owner_id,
        "owner_home": str(owner.home_dir),
        "learning_source": user_dialogue_projection(),
    })
    request_id = "wave-j-remember"
    agent.conversation_store.messages.append({
        "thread_id": thread.thread_id,
        "role": "user",
        "content": _CONTENT,
        "metadata": {"gateway_request_id": request_id},
    })
    agent._current_run_params = SimpleNamespace(
        request_id=request_id, run_id="wave-j-run", task_id="wave-j-task",
        task_attributes={"conversation_thread_id": thread.thread_id},
        host_channel_actor=actor_from_scope(agent, inbound, thread.thread_id, request_id),
    )
    return agent


def _add(agent, *, kind="fact", valid_from=_START, valid_until=_END):
    result = RememberTool(agent).execute({
        "action": "add",
        "content": _CONTENT,
        "kind": kind,
        "origin": "user_explicit",
        "subject_key": "archive.timestamp",
        "scope": {"scope_type": "personal", "scope_key": "personal"},
        "valid_from": valid_from,
        "valid_until": valid_until,
    })
    payload = json.loads(result.output)
    assert result.ok, payload
    [receipt] = payload["results"]
    return payload, receipt


@pytest.mark.parametrize("kind", ["fact", "event"], ids=["candidate-replay", "formal-add-dedup"])
def test_equivalent_timezone_offsets_reuse_original_receipt(owner_agent, kind):
    initial, original = _add(owner_agent)
    assert initial["saved"] and initial["active_memory_changed"]
    records = owner_agent.memory.all()

    payload, receipt = _add(owner_agent, kind=kind,
                            valid_from="2000-01-01T08:00:00+08:00",
                            valid_until="2098-12-31T19:00:00-05:00")

    assert payload["saved"] and not payload["active_memory_changed"]
    assert receipt["promotion_ref"] == original["promotion_ref"]
    if kind == "fact":
        assert receipt["candidate_id"] == original["candidate_id"]
        assert receipt["reason_code"] == "ALREADY_PROMOTED"
    else:
        assert receipt["candidate_id"] != original["candidate_id"]
        assert receipt["reason_code"] == "PROMOTED"
    assert owner_agent.memory.all() == records


@pytest.mark.parametrize("kind", ["fact", "event"], ids=["candidate-replay", "formal-add-dedup"])
@pytest.mark.parametrize("changed", ["valid_from", "valid_until"])
def test_changed_validity_requires_exact_versioned_replace(owner_agent, kind, changed):
    initial, original = _add(owner_agent)
    assert initial["saved"] and initial["active_memory_changed"]
    [entry] = owner_agent.memory.all()
    candidate = owner_agent.memory_candidates.get(original["candidate_id"])
    contents = owner_agent.memory.path.read_bytes()

    payload, receipt = _add(owner_agent, kind=kind, **{changed: "2050-01-01T00:00:00Z"})

    assert not payload["saved"] and not payload["active_memory_changed"]
    assert receipt["reason_code"] == "MEMORY_VALIDITY_CONFLICT_REQUIRES_REPLACE"
    assert not receipt["promoted"]
    assert receipt["promotion_ref"] == original["promotion_ref"]
    assert receipt["target_entry_id"] == entry.entry_id
    assert receipt["target_entry_version"] == entry.version
    assert "replace" in payload["hint"]
    if kind == "fact":
        assert receipt["candidate_id"] == original["candidate_id"]
        assert receipt["not_started"] is True
    else:
        assert receipt["candidate_id"] != original["candidate_id"]
    assert owner_agent.memory_candidates.get(original["candidate_id"]) == candidate
    assert owner_agent.memory.all() == [entry]
    assert owner_agent.memory.path.read_bytes() == contents


def test_add_uses_current_validity_after_versioned_replace(owner_agent):
    initial, original = _add(owner_agent)
    assert initial["saved"]
    [entry] = owner_agent.memory.all()
    new_end = "2050-01-01T00:00:00Z"
    replacement = RememberTool(owner_agent).execute({
        "action": "replace",
        "entry_id": entry.entry_id,
        "origin": "user_explicit",
        "content": _CONTENT,
        "valid_from": _START,
        "valid_until": new_end,
    })
    payload = json.loads(replacement.output)
    assert replacement.ok, payload
    if not payload["saved"]:
        [receipt] = payload["results"]
        approved = owner_agent.memory_promotion.review(receipt["candidate_id"], approved=True, reviewer="owner")
        committed = owner_agent.memory_promotion.promote(approved.candidate_id, confirmed=True)
        assert committed.promoted, committed
    [current] = owner_agent.memory.all()
    assert current.entry_id == entry.entry_id
    assert current.version > entry.version

    stale, conflict = _add(owner_agent)
    assert not stale["saved"] and not stale["active_memory_changed"]
    assert conflict["reason_code"] == "MEMORY_VALIDITY_CONFLICT_REQUIRES_REPLACE"
    assert conflict["target_entry_id"] == current.entry_id
    assert conflict["target_entry_version"] == current.version

    equivalent, replay = _add(owner_agent, valid_until=new_end)
    assert equivalent["saved"] and not equivalent["active_memory_changed"]
    assert replay["reason_code"] == "ALREADY_PROMOTED"
    assert replay["promotion_ref"] == original["promotion_ref"]
    assert owner_agent.memory.all() == [current]


def test_formal_dedup_conflict_does_not_expose_out_of_scope_target(owner_agent, monkeypatch):
    from agent_py_agent.agent.capability import memory_tool
    from agent_py_agent.agent.memory_store.recall import MemoryRecallScope

    initial, _ = _add(owner_agent)
    assert initial["saved"]
    current = owner_agent.memory.path.read_bytes()

    monkeypatch.setattr(
        memory_tool, "model_long_term_scope",
        lambda *_args, **_kwargs: MemoryRecallScope(keys=(("project", "project:other"),)),
    )
    payload, receipt = _add(owner_agent, kind="event", valid_until="2050-01-01T00:00:00Z")
    assert not payload["saved"]
    assert receipt["reason_code"] == "MEMORY_VALIDITY_CONFLICT_REQUIRES_REPLACE"
    assert receipt["promotion_ref"] == ""
    assert "target_entry_id" not in receipt and "target_entry_version" not in receipt
    assert owner_agent.memory.path.read_bytes() == current
