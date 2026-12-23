"""真实插话读写不应为缺失队列保留来源投影。"""

import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.conversation import observation_index
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig


@pytest.fixture
def store(tmp_path):
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(tmp_path / "home"),
            auto_save_memory=False,
        ),
        tmp_path,
    )
    return agent.conversation_store


def _standalone_store(tmp_path):
    return ConversationStore(tmp_path / "standalone_conversations")


def _projection_path(root):
    paths = list(root.rglob(".guidance-pending.sqlite3"))
    assert len(paths) == 1
    return paths[0]


def _rows(path, query, parameters=()):
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        return conn.execute(query, parameters).fetchall()


def test_missing_targets_do_not_create_null_sources(store, tmp_path):
    seeded = store.guidance.append(
        {"target_type": "thread", "target_id": "live-seed", "message": "保留真实来源"}
    )
    assert store.guidance.pending_report("thread", "live-seed", limit=5) == ([seeded], [])
    for i in range(3):
        assert store.guidance.pending_report("agent_run", f"gwreq-msg-missing{i}", limit=5) == (
            [], []
        )
    assert list((tmp_path / "home").rglob(".guidance-pending.sqlite3")) == []
    assert store.guidance.recent_readonly("thread", "live-seed", limit=20) == [seeded]
    for i in range(3):
        assert store.guidance.recent_readonly("agent_run", f"gwreq-msg-missing{i}", limit=20) == []
    db_scope = observation_index.resolve_conv_db_scope(store.storage.root)
    assert db_scope is not None
    from agent_py_agent.agent.user_space import kept_files

    with kept_files._borrow_read_connection(db_scope[0], "user") as conn:
        assert [
            tuple(r)
            for r in conn.execute(
                "SELECT target_type, target_id FROM conversation_guidance_entries WHERE conv_scope=?",
                (db_scope[1],),
            ).fetchall()
        ] == [("thread", "live-seed")]

    legacy = _standalone_store(tmp_path)
    legacy_seeded = legacy.guidance.append(
        {"target_type": "thread", "target_id": "live-seed", "message": "保留真实来源"}
    )
    assert legacy.guidance.pending_report("thread", "live-seed", limit=5) == ([legacy_seeded], [])
    for i in range(3):
        assert legacy.guidance.pending_report("agent_run", f"gwreq-msg-missing{i}", limit=5) == (
            [], []
        )
    path = _projection_path(legacy.storage.root)
    assert _rows(path, "SELECT COUNT(*) FROM sources WHERE stamp='null'")[0][0] == 0


def test_first_install_prunes_legacy_null_sources(store, tmp_path):
    entry = store.guidance.append(
        {"target_type": "thread", "target_id": "live", "message": "保留真实来源"}
    )
    assert store.guidance.pending_report("thread", "live", limit=5) == ([entry], [])
    assert list((tmp_path / "home").rglob(".guidance-pending.sqlite3")) == []
    assert store.guidance.recent_readonly("thread", "live", limit=20) == [entry]
    db_scope = observation_index.resolve_conv_db_scope(store.storage.root)
    assert db_scope is not None
    from agent_py_agent.agent.user_space import kept_files

    with kept_files._borrow_read_connection(db_scope[0], "user") as conn:
        assert [
            tuple(r)
            for r in conn.execute(
                "SELECT target_type, target_id FROM conversation_guidance_entries WHERE conv_scope=?",
                (db_scope[1],),
            ).fetchall()
        ] == [("thread", "live")]

    legacy = _standalone_store(tmp_path)
    legacy_entry = legacy.guidance.append(
        {"target_type": "thread", "target_id": "live", "message": "保留真实来源"}
    )
    assert legacy.guidance.pending_report("thread", "live", limit=5) == ([legacy_entry], [])
    path = _projection_path(legacy.storage.root)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "INSERT INTO sources VALUES (?,?,?)", ("/legacy/ghost.jsonl", "null", 0)
        )
        conn.commit()
    assert _rows(path, "SELECT COUNT(*) FROM sources WHERE stamp='null'")[0][0] == 1

    # 清空安装缓存模拟进程重启；不改变磁盘代次或真实队列。
    with observation_index._INSTALLED_LOCK:
        observation_index._INSTALLED.clear()
    assert legacy.guidance.pending_report("thread", "live", limit=5) == ([legacy_entry], [])

    assert _rows(path, "SELECT COUNT(*) FROM sources WHERE stamp='null'")[0][0] == 0
    source = str(legacy.storage.guidance_path("thread", "live"))
    assert _rows(path, "SELECT path FROM sources") == [(source,)]


def test_vanished_queue_removes_source_entries_and_pending(store, tmp_path):
    owner_entry = store.guidance.append(
        {"target_type": "thread", "target_id": "vanished", "message": "待删除队列"}
    )
    assert store.guidance.pending_report("thread", "vanished", limit=5) == ([owner_entry], [])
    store.guidance.ledger.mark_delivered((owner_entry.guidance_id,))
    assert store.guidance.pending_report("thread", "vanished", limit=5) == ([], [])
    assert list((tmp_path / "home").rglob(".guidance-pending.sqlite3")) == []

    legacy = _standalone_store(tmp_path)
    entry = legacy.guidance.append(
        {"target_type": "thread", "target_id": "vanished", "message": "待删除队列"}
    )
    assert legacy.guidance.pending_report("thread", "vanished", limit=5) == ([entry], [])
    path = _projection_path(legacy.storage.root)
    source = legacy.storage.guidance_path("thread", "vanished")
    assert _rows(path, "SELECT path FROM sources WHERE path=?", (str(source),))
    assert _rows(path, "SELECT id FROM entries") == [(entry.guidance_id,)]
    assert _rows(path, "SELECT id FROM pending") == [(entry.guidance_id,)]

    source.unlink()
    assert legacy.guidance.ledger.pending_index().refresh("thread", "vanished")

    assert _rows(path, "SELECT path FROM sources WHERE path=?", (str(source),)) == []
    assert _rows(path, "SELECT id FROM entries") == []
    assert _rows(path, "SELECT id FROM pending") == []
