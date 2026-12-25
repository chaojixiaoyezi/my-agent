"""租约归档保留原先的私有替换和试锁边界。"""

import sqlite3
import stat
from contextlib import closing

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.store_io import LEDGER_ARCHIVE_DIR
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths


@pytest.fixture
def claim(tmp_path):
    owner = home_paths(tmp_path).owner_home_dir
    with kept_files.writable_process_scope(True):
        store = ConversationStore(owner / "conversations")
        try:
            thread = store.threads.create(owner_id="local/main")
            row = store.claims.acquire({"thread_id": thread.thread_id, "task_id": "gateway:q", "now": 1})
            store.claims.finish({"thread_id": thread.thread_id, "claim_id": row["claim_id"],
                                 "status": "finished", "now": 2})
            path = store.storage.background_claim_path(thread.thread_id)
            dest = store.storage.root / LEDGER_ARCHIVE_DIR / "claims" / path.name
            yield owner, store, path, dest
        finally:
            kept_files.close_connections(owner, scope="user")


def test_archive_replaces_the_old_name_with_private_bytes(claim):
    _, store, path, dest = claim
    raw = kept_files.read(path)
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"old")
    dest.chmod(0o644)
    assert store.claims.archive_stale(current=100, retention_seconds=10) == 1
    assert dest.read_bytes() == raw
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert not kept_files.exists(path)


def test_archive_does_not_write_through_a_link(claim, tmp_path):
    _, store, path, dest = claim
    target = tmp_path / "other"
    target.write_bytes(b"unrelated")
    dest.parent.mkdir(parents=True)
    dest.symlink_to(target)
    assert store.claims.archive_stale(current=100, retention_seconds=10) == 0
    assert target.read_bytes() == b"unrelated"
    assert kept_files.exists(path)


def test_busy_archive_keeps_the_only_copy_in_the_database(claim):
    owner, store, path, dest = claim
    with closing(sqlite3.connect(kept_files.db_path_for_root(owner, "user"))) as other:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(BlockingIOError):
            store.claims._archive_released_claim(path, dest.parent, current=100, retention_seconds=10, blocking=False)
    assert kept_files.exists(path)
    assert not dest.exists()
