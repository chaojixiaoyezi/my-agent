"""W0: 正式 owner builder 的前台读票。两个临时物理户共用相同代码，不在前台激活。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.conversation.history_index import index_conversation_message
from agent_py_agent.agent.conversation.models import MessageLogEntry
from agent_py_agent.agent.local_storage import LocalRecordInput
from agent_py_agent.agent.local_storage.models import PREVIEW_CHARS
from agent_py_agent.agent.local_storage.schema import (
    LOCAL_DB_EPOCH_KEY,
    _read_local_state,
    _write_local_state,
)
from agent_py_agent.agent.memory_store.owner_resources import build_owner_local_store
from agent_py_agent.agent.user_space.runtime_paths import RuntimePathResolution
from agent_py_agent.tests import test_local_short_body_domain as local


def _foreground(env):
    db = env.store.db_path
    paths = RuntimePathResolution({
        "local_store_path": db,
        "local_store_files_dir": db.parent / "files",
        "local_store_events_path": db.parent / "events.jsonl",
    }, "owner_home_runtime")
    return build_owner_local_store(object(), paths, owner_home_dir=env.root)


@pytest.fixture(params=[False, True], ids=["tui", "feishu"])
def workspace(tmp_path, monkeypatch, request):
    env = local._fixture(tmp_path, monkeypatch, feishu=request.param)
    env.foreground = _foreground(env)
    env.channel = "feishu" if request.param else "tui"
    return env


def _ticket(store):
    return getattr(store, "_short_body_ticket", None)


def _advance_local_generation(store):
    # 使用影子换代在 local.db 发表的真实元数据键；仅推进本测试自建库的时点。
    with store._connection() as conn:
        value = _read_local_state(conn, LOCAL_DB_EPOCH_KEY)
        _write_local_state(conn, LOCAL_DB_EPOCH_KEY, str(int(value) + 1))
        conn.commit()


def test_empty_owner_observes_late_activation_and_revocation(workspace):
    env = workspace
    fore = env.foreground
    assert _ticket(fore) is None and fore.list_recent() == []
    receipt = local._activate(env)
    assert receipt["state"] == "active"
    old = _ticket(fore)
    assert old is not None and old.epoch == receipt["epoch"]
    assert _ticket(_foreground(env)) == old
    _advance_local_generation(env.store)
    assert _ticket(fore) not in (None, old)
    assert local._export(local._spec(env, receipt)) == 1
    assert _ticket(fore) is None and _ticket(_foreground(env)) is None


def test_read_does_not_deliver_a_snapshot_from_a_revoked_generation(workspace, monkeypatch):
    env = workspace
    item = local._write(env.foreground, "fresh-epoch")
    assert local._activate(env)["state"] == "active"
    original = env.foreground._open_content

    def advance_then_open(stored):
        _advance_local_generation(env.store)
        return original(stored)

    with monkeypatch.context() as step:
        step.setattr(env.foreground, "_open_content", advance_then_open)
        assert env.foreground.get_record(item.id) is None
    assert env.foreground.get_record(item.id).content == item.content


@pytest.mark.parametrize("operation", ["read", "search", "match"])
def test_foreground_reader_overlaps_a_real_short_body_retirement(workspace, monkeypatch, operation):
    env = workspace
    fore = env.foreground
    item = local._write(fore, "boundary", "needle 合成正文")
    assert local._activate(env)["state"] == "active"
    path = local._path(fore, item)
    original = fore._open_content
    observed = []

    def overlap(stored):
        if not observed:
            observed.append(stored)
            assert path.is_file() and local._complete(env)["retired"] == 1
            local._missing(path)
            # 模拟只读 open 后、fstat 前失去最后一个目录项；退件与之后的重开均走产品路径。
            exc = NoFollowPathError("fixture: retired during open")
            exc.unlinked_during_open = True
            raise exc
        return original(stored)

    monkeypatch.setattr(fore, "_open_content", overlap)
    if operation == "match":
        assert fore.record_matches(LocalRecordInput(item.source_type, item.source_id, item.title,
                                                   item.content, item.metadata, record_id=item.id))
    else:
        hit = fore.get_record(item.id) if operation == "read" else fore.search("needle")[0]
        assert hit.content == item.content and hit.content_path == ""
    assert observed and _ticket(fore) is not None


@pytest.mark.parametrize("operation", ["read", "search", "match"])
def test_no_stale_preview_when_record_disappears_while_reading(workspace, monkeypatch, operation):
    env = workspace
    fore = env.foreground
    item = local._write(fore, "retired", "needle stale")
    assert local._activate(env)["state"] == "active"
    assert local._complete(env)["retired"] == 1
    original = fore._open_content

    def delete_then_open(stored):
        assert env.store.delete_record(item.id)
        return original(stored)

    monkeypatch.setattr(fore, "_open_content", delete_then_open)
    if operation == "read":
        assert fore.get_record(item.id) is None
    elif operation == "search":
        assert fore.search("needle") == []
    else:
        assert not fore.record_matches(LocalRecordInput(item.source_type, item.source_id, item.title,
                                                       item.content, item.metadata, record_id=item.id))


def test_stale_leaf_and_utf8_boundary_stay_external_unless_fully_verified(workspace):
    env = workspace
    fore = env.foreground
    exact = "界" * PREVIEW_CHARS
    short = local._write(fore, "exact", exact)
    large = local._write(fore, "large", exact + "尾")
    stale = local._write(fore, "stale", "same-size-a")
    path = local._path(fore, stale)
    path.write_bytes(b"same-size-b")
    assert local._activate(env)["state"] == "active"
    assert local._complete(env)["retired"] == 1
    local._missing(local._path(fore, short))
    assert fore.get_record(short.id).content.encode() == exact.encode()
    assert fore.get_record(large.id).content == large.content and local._path(fore, large).is_file()
    assert fore.get_record(stale.id).content == "same-size-b" and path.is_file()
    assert _ticket(fore) is not None


@pytest.mark.parametrize("retired", [False, True])
def test_history_index_writes_external_and_replays_without_a_second_write(workspace, retired):
    env = workspace
    fore = env.foreground
    canonical_path = env.root / "transcript.jsonl"
    src = SimpleNamespace(storage=SimpleNamespace(message_path=lambda _thread: canonical_path))
    agent = SimpleNamespace(local_store=fore)
    row = MessageLogEntry("m1", "t1", "user", "needle 消息", env.channel, created_at=1.0)
    if not retired:
        assert local._activate(env)["state"] == "active"
    index_conversation_message(agent, src, row)
    ident = fore.make_record_id("conversation_message", "t1:m1")
    path = fore._content_file(ident)
    lock = path.with_suffix(".txt.lock")
    if retired:
        local._materialize_legacy(fore, fore.get_record(ident))
        assert path.read_bytes() == row.content.encode()
        assert local._activate(env)["state"] == "active"
        assert local._complete(env)["retired"] == 1
        local._missing(path)
    else:
        assert fore.get_record(ident).content == row.content
        local._missing(path)

    def snapshot():
        return (tuple((st.st_ino, st.st_mtime_ns) for p in (path, lock) if p.exists() for st in (p.stat(),)),
                fore.get_record(ident).updated_at)

    before = snapshot()
    index_conversation_message(agent, src, row)
    assert before == snapshot()
    assert _ticket(fore) is not None
