"""插件删除已立案，数据库写入失败需保留同一删除记录供恢复。"""
import sqlite3
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.plugin_host.contracts import OwnerReadContext
from agent_py_agent.agent.plugin_host.thread_settings_v2 import ThreadSettingsV2Handlers
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home


@pytest.mark.parametrize("identity", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_delete")])
def test_denied_metadata_delete_is_resumable(tmp_path, monkeypatch, identity):
    home = resolve_owner_home(tmp_path, identity)
    home.home_dir.mkdir(parents=True, exist_ok=True)
    with kept_files.writable_process_scope():
        try:
            store = ConversationStore(home.home_dir / "conversations")
            tid = store.threads.create(owner_id=home.owner_id, owner_home=str(home.home_dir)).thread_id
            store.messages.append({"thread_id": tid, "role": "user", "content": "原文"})
            scope = {"threads": {"scope": "owner_all"}}
            binding = SimpleNamespace(installation_ref="delete", grant=scope)
            context = OwnerReadContext(identity, home, binding)
            authorized = SimpleNamespace(binding=binding, resource_scope=scope)
            handler = ThreadSettingsV2Handlers(store, context, authorized=authorized)
            remove = kept_files.remove
            calls = []

            def blocked(path, *, missing_ok):
                calls.append(path)
                with kept_files.transaction(home.home_dir, scope="user") as conn:
                    conn.execute("PRAGMA query_only=ON")
                    try:
                        return remove(path, missing_ok=missing_ok)
                    except sqlite3.OperationalError as error:
                        assert error.sqlite_errorcode == sqlite3.SQLITE_READONLY
                        raise
                    finally:
                        conn.execute("PRAGMA query_only=OFF")

            params = {"thread_id": tid}
            with monkeypatch.context() as patch:
                patch.setattr(kept_files, "remove", blocked)
                result = handler.delete_thread(params)
            assert calls == [store.storage.thread_path(tid)]
            assert result["cleanup_pending"] and result["cleanup_code"] == "THREAD_DELETE_STORAGE_BLOCKED"
            assert store.messages.recent(tid)[0].content == "原文"
            assert handler.delete_thread(params) == {"thread_id": tid, "deleted": True}
            assert not kept_files.exists(store.storage.thread_path(tid))
        finally:
            kept_files.close_connections(home.home_dir)
