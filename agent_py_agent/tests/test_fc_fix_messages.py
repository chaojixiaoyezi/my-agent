"""同一用户正常读写与维护的合成回归。"""
from unittest.mock import patch

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home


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
