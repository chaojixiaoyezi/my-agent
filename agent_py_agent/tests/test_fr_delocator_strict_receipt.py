"""Storage receipt only. No owner maintenance, dispatch or removal of the source pair."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation import store_wake_publication as publication
from agent_py_agent.agent.conversation.models import WakeSignal
from agent_py_agent.agent.conversation.store_layout import ConversationStorage


@pytest.fixture(params=("local/main", "providers/feishu/users/fixture"))
def image(tmp_path, request):
    storage = ConversationStorage(tmp_path / request.param / "conversations", initialize=False)
    for kind in ("normal", "urgent", "handled", "dedupe"):
        (storage.wake_queue_dir / kind).mkdir(parents=True)
    target = WakeSignal("wake-a", "thread", reason="session_task", root_task_id="root", source_agent_id="source",
                        status="handled", handled_at=10.0, dedupe_key="key-a", metadata={"session_task_id": "task"})
    peer = replace(target, wake_signal_id="wake-b", dedupe_key="key-b")
    with closing(sqlite3.connect(storage.wake_task_index_path)) as db, db:
        publication._create_task_index(db, "unknown")
        for signal in (target, peer):
            publication._index_signal(db, signal, True)
    handled = storage.wake_handled_dir / "wake-a.json"
    dedupe = storage.wake_dedupe_path(target.thread_id, target.dedupe_key)
    handled.write_text(json.dumps(target.to_dict()), encoding="utf-8")
    frozen = publication._prepare(replace(target, status="pending", handled_at=0.0), None, False)
    dedupe.write_text(json.dumps({**frozen, "phase": "published"}), encoding="utf-8")
    return storage, target, (handled, dedupe)


def _sources(paths):
    return [(p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes()) for p in paths]


def _rows(storage):
    with closing(sqlite3.connect(storage.wake_task_index_path.as_uri() + "?mode=ro", uri=True)) as db:
        assert dict(db.execute("SELECT key, value FROM metadata"))["coverage"] == "unknown"
        return (list(db.execute("SELECT task_id, wake_id FROM locators ORDER BY 1,2")),
                list(db.execute("SELECT root, wake_id FROM root_locators ORDER BY 1,2")))


@contextmanager
def _failure(storage, cause):
    if cause.startswith("stat-"):
        # A regular file is not a directory; stat of its child really raises ENOTDIR.
        directory = storage.wake_queue_dir / cause.removeprefix("stat-")
        directory.rmdir()
        directory.touch()
        try:
            yield
        finally:
            directory.unlink()
            directory.mkdir()
    elif cause == "readonly":
        path = storage.wake_task_index_path
        mode = path.stat().st_mode
        path.chmod(0o444)
        try:
            if os.access(path, os.W_OK):
                pytest.skip("filesystem identity can write a 0444 file")
            with closing(sqlite3.connect(path)) as db, pytest.raises(sqlite3.OperationalError) as exc:
                db.execute("UPDATE metadata SET value=value WHERE key='coverage'")
            assert exc.value.sqlite_errorcode == sqlite3.SQLITE_READONLY
            yield
        finally:
            path.chmod(mode)
    elif cause == "rollback":
        # The task-row delete succeeds first, then an ordinary SQLite constraint rejects a root-row
        # delete. All target rows must survive the failed transaction, not just the last one.
        with closing(sqlite3.connect(storage.wake_task_index_path)) as db, db:
            db.execute("CREATE TRIGGER hold_root BEFORE DELETE ON root_locators "
                       "BEGIN SELECT RAISE(ABORT,'row is held'); END")
        try:
            yield
        finally:
            with closing(sqlite3.connect(storage.wake_task_index_path)) as db, db:
                db.execute("DROP TRIGGER hold_root")
    else:
        # Genuine pending input must not be confused with an absent position.
        pending = storage.wake_queue_dir / "normal" / "wake-a.json"
        pending.write_text("{}", encoding="utf-8")
        try:
            yield
        finally:
            pending.unlink()


@pytest.mark.parametrize("cause", ["stat-urgent", "stat-normal", "rollback", "readonly", "pending"])
def test_unconfirmed_is_not_an_unlink_receipt_then_one_ordinary_retry(image, cause):
    storage, target, paths = image
    before, sources = _rows(storage), _sources(paths)
    assert before == ([(key, wid) for key in ("task",) for wid in ("wake-a", "wake-b")],
                      [(key, wid) for key in ("root", "source", "task") for wid in ("wake-a", "wake-b")])
    with _failure(storage, cause):
        proof = publication.remove_task_locator(storage, target, blocking=False)
        assert _rows(storage) == before and _sources(paths) == sources
        assert proof is False

    assert publication.remove_task_locator(storage, target, blocking=False) is True
    assert _rows(storage) == tuple([row for row in table if row[1] == "wake-b"] for table in before)
    assert _sources(paths) == sources


def test_busy_stays_nonblocking_and_leaves_the_index_intact(image):
    storage, target, paths = image
    before, sources = _rows(storage), _sources(paths)
    with closing(sqlite3.connect(storage.wake_task_index_path, timeout=0)) as busy:
        busy.execute("BEGIN IMMEDIATE")
        with pytest.raises(BlockingIOError) as exc:
            publication.remove_task_locator(storage, target, blocking=False)
        assert isinstance(exc.value.__cause__, sqlite3.OperationalError)
        assert _rows(storage) == before and _sources(paths) == sources
    publication.remove_task_locator(storage, target, blocking=False)
    assert _rows(storage) == tuple([row for row in table if row[1] == "wake-b"] for table in before)
    assert _sources(paths) == sources


def test_confirmed_absence_in_a_valid_index_or_no_indexable_key(image):
    storage, target, paths = image
    before, sources = _rows(storage), _sources(paths)
    assert publication.remove_task_locator(storage, replace(target, wake_signal_id="never-indexed"),
                                           blocking=False) is True
    plain = WakeSignal("plain", "thread", status="handled")
    unused = ConversationStorage(storage.root / "unused", initialize=False)
    assert publication.remove_task_locator(unused, plain, blocking=False) is True
    assert not unused.root.exists() and _rows(storage) == before and _sources(paths) == sources


def test_general_settlement_can_still_ignore_a_nonbusy_failure(image):
    storage, target, paths = image
    before, sources = _rows(storage), _sources(paths)
    with _failure(storage, "rollback"):
        publication.remove_task_locator(storage, target)  # Existing best-effort call, no exception.
    assert _rows(storage) == before and _sources(paths) == sources


@pytest.mark.parametrize("cause", ["stat-normal", "rollback"])
def test_shared_destructive_precondition_rejects_unknown_then_accepts_a_fresh_transaction(image, cause):
    storage, target, paths = image
    before, sources = _rows(storage), _sources(paths)
    # This is precisely the shared precondition used inside both write guards, not either
    # retirement controller. No irreversible file action is taken even after proof succeeds.
    with _failure(storage, cause):
        with pytest.raises(OSError) as refused:
            publication.require_removed_task_locator(storage, target)
        assert getattr(refused.value, "code", None) == "wake_locator_unconfirmed"
        assert _rows(storage) == before and _sources(paths) == sources
    publication.require_removed_task_locator(storage, target)
    assert _rows(storage) == tuple([row for row in table if row[1] == "wake-b"] for table in before)
    assert _sources(paths) == sources
