"""合并消息索引后，线程删除必须收净节点库及其侧件。"""

import pytest

from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.plugin_host.thread_settings_v2 import ThreadSettingsV2Handlers
from agent_py_agent.tests.test_wave_f_plugin_thread_delete import compact_case as compact_case
from agent_py_agent.tests.test_wave_f_plugin_thread_delete import rotated as rotated


def test_delete_node_store_and_create_next_thread(rotated):
    store, context, authorized, hot, archive = rotated
    index = archive / "index"
    assert (index / ".nodes.sqlite3").is_file()
    assert (index / ".nodes.sqlite3.generation.lock").is_file()
    handler = ThreadSettingsV2Handlers(store, context, authorized=authorized)
    target = {"thread_id": hot.stem}
    result = handler.delete_thread(target)
    assert not list(archive.rglob("*.lock")), result
    assert result == {"thread_id": hot.stem, "deleted": True}
    assert not archive.exists()
    with pytest.raises(HostAPIError) as missing:
        handler.delete_thread(target)
    assert missing.value.code == "RESOURCE_NOT_FOUND"
    owner = context.owner_home
    fresh = store.threads.create(owner_id=owner.owner_id, owner_home=str(owner.home_dir))
    assert handler.delete_thread({"thread_id": fresh.thread_id})["deleted"] is True


def test_resume_deletion_after_legacy_intent_lock(rotated):
    store, context, authorized, hot, archive = rotated
    index = archive / "index"
    stale = index / ".nodes.sqlite3.recovery-intent.json.lock"
    stale.touch(mode=0o600)
    handler = ThreadSettingsV2Handlers(store, context, authorized=authorized)
    result = handler.delete_thread({"thread_id": hot.stem})
    assert result == {"thread_id": hot.stem, "deleted": True}
    assert not archive.exists()
