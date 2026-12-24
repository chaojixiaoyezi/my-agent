"""同一用户正常读写与维护的合成回归。"""
from unittest.mock import call, patch

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.tests.kept_helpers import kept_paths


def test_owner_history_uses_the_callers_read_and_write_budgets(tmp_path):
    owner = ensure_my_agent_home(tmp_path / "home").owner_home_dir
    ledger = GatewayHistoryLedger(ConversationStore(owner / "conversations", initialize=False))
    with kept_files.writable_process_scope(), patch.object(
        kept_files, "_begin_write", wraps=kept_files._begin_write
    ) as begin:
        for blocking, seconds, milliseconds in [(False, 5.0, 0), (True, 0.02, 20)]:
            with ledger.connection(blocking=blocking, sqlite_timeout=seconds) as conn:
                assert conn.execute("PRAGMA busy_timeout").fetchone() == (milliseconds,)
            assert begin.call_args.args[2] == milliseconds
            with ledger.read_connection(blocking=blocking, sqlite_timeout=seconds) as conn:
                assert conn.execute("PRAGMA busy_timeout").fetchone() == (milliseconds,)
                assert conn.execute("SELECT 1").fetchone() == (1,)


def test_gc_resumes_one_kept_thread_name_per_slice(tmp_path):
    owner = ensure_my_agent_home(tmp_path / "home").owner_home_dir
    with kept_files.writable_process_scope():
        store = ConversationStore(owner / "conversations", initialize=False)
        directory = store.storage.threads_dir
        for title in ("一", "二", "三"):
            store.threads.create(canonical_user_id="reader", title=title)
        names = [path.name for path in kept_paths(directory, "*.json")]
        assert len(names) == 3
        cursor = {"phase": "threads"}
        with patch.object(kept_files, "listing_page", wraps=kept_files.listing_page) as listing:
            while cursor:
                page = store.gc_stale_ledger_records(cursor=cursor, max_items=1, owner_root=owner)
                assert page["items"] <= 1 and not page["errors"]
                cursor = page["cursor"]
        assert page["complete"]
        assert [record for record in listing.call_args_list if record.args[0] == directory] == [
            call(directory, "*.json", after=after, limit=1) for after in ["", *names[:-1]]
        ]
