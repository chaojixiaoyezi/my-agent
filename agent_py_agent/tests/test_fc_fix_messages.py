"""同一用户正常读写与维护的合成回归。"""
import hashlib
from collections import UserDict
from dataclasses import replace
from unittest.mock import call, patch

from agent_py_agent.agent.common.cache_freshness import cache_stat_signature
from agent_py_agent.agent.conversation import (
    ConversationStore,
    message_selection,
    transcript_generation,
)
from agent_py_agent.agent.conversation.models import MessageLogEntry
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.tests.kept_helpers import kept_paths
from agent_py_agent.tests.support.curator_scan_cases import encode_row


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


def test_short_append_does_not_copy_a_10000_row_position_index(tmp_path, monkeypatch):
    path = tmp_path / "chat.jsonl"
    with path.open("wb") as out:
        for i in range(10_000):
            out.write(encode_row(MessageLogEntry(f"m{i}", path.stem, "user", "在").to_dict()))
    before = cache_stat_signature(path.stat())
    transcript_generation.record_append_signatures(None, before)
    index = message_selection.message_position_index(path, before[2], publish_positions=False)
    assert len(index.entries) == len(index.by_id) == 10_000
    visits = {"rows": 0, "ids": 0}

    class CountedRows(tuple):
        def __iter__(self):
            for row in super().__iter__():
                visits["rows"] += 1
                yield row

    class CountedIds(UserDict):
        def __iter__(self):
            for key in self.data:
                visits["ids"] += 1
                yield key

    observed = replace(index, entries=CountedRows(index.entries), by_id=CountedIds(index.by_id))
    monkeypatch.setitem(message_selection._POSITION_CACHE, index.identity, observed)
    entry = MessageLogEntry("next", path.stem, "assistant", "在呢")
    raw = encode_row(entry.to_dict())
    with path.open("ab") as out:
        out.write(raw)
    after = cache_stat_signature(path.stat())
    transcript_generation.record_append_signatures(before, after)
    assert transcript_generation.follow(observed.generation, after) is not None
    message_selection.note_appended_position_row(before, after, raw, hashlib.sha256(raw).digest(), entry)
    assert visits == {"rows": 0, "ids": 0}
    assert message_selection._POSITION_CACHE[index.identity] is observed
