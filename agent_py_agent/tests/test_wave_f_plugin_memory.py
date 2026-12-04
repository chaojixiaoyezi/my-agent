"""正式记忆插件读取合同的双 owner 组件回归。"""

import json

import pytest

from agent_py_agent.agent.memory_store.generation_manifest import MemoryGenerationStore
from agent_py_agent.agent.memory_store.jsonl import JsonlMemory, read_memory_records_from_path
from agent_py_agent.agent.plugin_host import memory as plugin_memory
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.test_plugin_host_v2_observations import (
    Harness,
    memory_row,
    put_memories,
    result,
)


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_wave_f")],
                ids=["local-main", "feishu-owner"])
def owner(request, tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch), resolve_owner_home(tmp_path, request.param)


def test_legacy_row_uses_canonical_stable_identity(owner):
    env, home = owner
    row = memory_row("unused")
    del row["entry_id"]
    put_memories(home, [row])
    canonical = read_memory_records_from_path(home.long_term_jsonl)[0]
    page = result(env.memory, env.authorize("memory.search", {"query": "中文"}, home=home))
    assert page["complete"] and [row["entry_id"] for row in page["items"]] == [canonical.entry_id]
    item = result(env.memory, env.authorize("memory.get", {"entry_id": canonical.entry_id}, home=home))
    assert item["text"] == canonical.content


def test_committed_hot_and_cold_memory_with_permanent_deletion(owner):
    env, home = owner
    put_memories(home, [
        memory_row("cold", "中文冷" * 6000),
        memory_row("hot", "中文热", created_at=2.0),
        memory_row("forgotten", "中文忘", created_at=3.0),
        memory_row("hidden", "中文秘密", attributes={"secret": True}),
    ])
    memory = JsonlMemory(home.long_term_jsonl)
    root = memory.migrate_tiers()
    assert {row["tier"] for row in root["segments"]} == {"active", "cold"}
    assert json.loads(home.long_term_jsonl.read_bytes())["schema_version"] == "memory-generation.v1"
    memory.remove("forgotten", expected_version=1)
    page = result(env.memory, env.authorize("memory.search", {"query": "中文"}, home=home))
    assert page["complete"] and {row["entry_id"] for row in page["items"]} == {"cold", "hot"}
    item = result(env.memory, env.authorize("memory.get", {"entry_id": "hot"}, home=home))
    assert item["text"] == "中文热"
    with pytest.raises(HostAPIError) as caught:
        env.memory.call(env.authorize("memory.get", {"entry_id": "forgotten"}, home=home))
    assert caught.value.status == 404


def test_committed_segments_share_input_byte_budget(owner, monkeypatch):
    env, home = owner
    put_memories(home, [memory_row("cold", "中" * 17000), memory_row("hot", "中文", created_at=2)])
    memory = JsonlMemory(home.long_term_jsonl)
    memory.migrate_tiers()
    store = MemoryGenerationStore(home.long_term_jsonl)
    monkeypatch.setattr(plugin_memory, "OBSERVATION_STORE_MAX_BYTES", store.manifest_path.stat().st_size + 4096)
    with pytest.raises(HostAPIError) as caught:
        env.memory.call(env.authorize("memory.get", {"entry_id": "hot"}, home=home))
    assert caught.value.status == 503


def test_legacy_source_cannot_restore_permanently_forgotten_content(owner):
    env, home = owner
    put_memories(home, [memory_row("old-id", "中文删除"), memory_row("keep", "中文保留")])
    memory = JsonlMemory(home.long_term_jsonl)
    memory.remove("old-id", expected_version=1)
    # 模拟正文回切到 1203 的单文件形态，永久删除账保留当前代次。
    MemoryGenerationStore(memory.path).manifest_path.unlink()
    put_memories(home, [
        memory_row("old-id", "中文不同正文"),
        memory_row("new-id", "中文删除"),
        memory_row("keep", "中文保留"),
    ])
    page = result(env.memory, env.authorize("memory.search", {"query": "中文"}, home=home))
    assert page["complete"] and [row["entry_id"] for row in page["items"]] == ["keep"]


def test_migrated_body_rechecks_revocation_before_return(owner, monkeypatch):
    env, home = owner
    put_memories(home, [memory_row("hot")])
    JsonlMemory(home.long_term_jsonl).migrate_tiers()
    read = plugin_memory._formal_records

    def read_then_revoke(context):
        records, snapshot, errors = read(context)
        assert [row.entry_id for row in records] == ["hot"] and not errors
        env.revoked = True
        return records, snapshot, errors

    monkeypatch.setattr(plugin_memory, "_formal_records", read_then_revoke)
    with pytest.raises(HostAPIError) as caught:
        env.memory.call(env.authorize("memory.get", {"entry_id": "hot"}, home=home))
    assert (caught.value.code, caught.value.status) == ("CAPABILITY_DENIED", 403)
