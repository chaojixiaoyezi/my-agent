"""合法同户源的迁移进度、回执代次、取消与原读口。"""
from __future__ import annotations

import errno
import json
import subprocess
import sys
import weakref
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import store_wake_publication as publication
from agent_py_agent.agent.io.bounded_directory import directory_generation
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.scheduler.watchdog import EVIDENCE_LIMIT_COUNT
from agent_py_agent.tests.test_wake_root_live_progress import _new_store, _root_rows


def _emit(store, thread, root, key="", *, urgent=False):
    return store.wakes.raise_signal({
        "thread_id": thread, "urgency": "urgent" if urgent else "normal",
        "reason": "agent_event", "root_task_id": root, "dedupe_key": key, "now": 100.0,
    })


def _anchor(store):
    return publication._UNKNOWN_INDEX_REBUILDS.get(str(store.storage.root.resolve()))


def _verified(store, part, path):
    anchor = _anchor(store)
    return anchor is not None and anchor.record.inspection.examined[part].get(path.name) == path.stat().st_ino


@contextmanager
def _observe(store, monkeypatch, *, failure_path=None, fault=None):
    original = Path.read_text
    attempted, bodies = [], []

    def read(path, *args, **kwargs):
        counted = path.is_relative_to(store.storage.wake_queue_dir) and path.suffix == ".json"
        if counted:
            attempted.append(path)
        if path == failure_path:
            raise fault
        text = original(path, *args, **kwargs)
        if counted:
            bodies.append(path)
        return text

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", read)
        yield attempted, bodies


def _advance_until(store, predicate, *, limit=EVIDENCE_LIMIT_COUNT):
    for _ in range(48):
        assert not publication.advance_root_wake_index(store.storage, limit)
        if predicate():
            return
    pytest.fail("同户原件仍未纳入清单")


def test_no_locator_is_examined_and_completed_without_repeated_original_reads(tmp_path, monkeypatch):
    store, thread = _new_store(tmp_path)
    invisible = _emit(store, thread, "", "valid-without-locator")
    queue = store.storage.wake_signal_path(invisible)
    receipt = store.storage.wake_dedupe_path(thread, invisible.dedupe_key)
    old = {_emit(store, thread, f"historical-{n}", f"historical-{n}").wake_signal_id for n in range(96)}
    new = set()
    body_count = Counter()
    assert not publication.advance_root_wake_index(store.storage, EVIDENCE_LIMIT_COUNT, rebuild=True)
    old_handle = store
    changed_ticks = 0
    first_ready = None
    for n in range(12):
        if n == 3:
            store = ConversationStore(store.storage.root, initialize=False)
            assert _anchor(store) is old_handle.storage.__dict__["_wake_index_rebuild"]
        old_generation = directory_generation(queue.parent)
        new.add(_emit(store, thread, f"new-{n}", f"new-{n}").wake_signal_id)
        assert directory_generation(queue.parent) != old_generation
        with _observe(store, monkeypatch) as (_, bodies):
            ready = publication.advance_root_wake_index(store.storage, EVIDENCE_LIMIT_COUNT)
        if first_ready is None:
            changed_ticks += 1
            assert len(bodies) <= EVIDENCE_LIMIT_COUNT
            body_count.update(bodies)
            if ready:
                first_ready = n + 1
    assert changed_ticks > 1 and first_ready is not None
    assert body_count[queue] == body_count[receipt] == 1
    assert _root_rows(store, thread) == Counter((wake,) for wake in old | new)
    assert publication.published_signal(store.storage, thread, invisible.dedupe_key) == invisible
    assert _anchor(store) is None and old_handle.storage.__dict__["_wake_index_rebuild"].record is None


def test_examined_receipt_is_reread_after_ordinary_same_name_successor(tmp_path, monkeypatch):
    store, thread = _new_store(tmp_path)
    first = _emit(store, thread, "settled-root", "stable-key")
    assert store.wakes.mark_handled(first.wake_signal_id, now=400).status == "handled"
    for n in range(44):
        handled = _emit(store, thread, f"ordinary-{n}", f"ordinary-{n}")
        assert store.wakes.mark_handled(handled.wake_signal_id, now=400).status == "handled"
    receipt = store.storage.wake_dedupe_path(thread, first.dedupe_key)
    previous_inode = receipt.stat().st_ino
    assert not publication.advance_root_wake_index(store.storage, 8, rebuild=True)
    _advance_until(store, lambda: _verified(store, 2, receipt), limit=8)

    successor = _emit(store, thread, "still-pending", first.dedupe_key)
    assert successor.wake_signal_id != first.wake_signal_id
    assert receipt.stat().st_ino != previous_inode
    assert publication.published_signal(store.storage, thread, first.dedupe_key) == successor
    seen = []
    for _ in range(32):
        with _observe(store, monkeypatch) as (_, bodies):
            ready = publication.advance_root_wake_index(store.storage, EVIDENCE_LIMIT_COUNT)
        if not seen:
            assert len(bodies) <= EVIDENCE_LIMIT_COUNT
        seen.extend(bodies)
        if ready:
            break
    assert ready and receipt in seen
    assert not publication.root_wake_pending(store.storage, ("settled-root",), "", EVIDENCE_LIMIT_COUNT)
    assert publication.root_wake_pending(store.storage, ("still-pending",), "", EVIDENCE_LIMIT_COUNT)
    assert _anchor(store) is None


def test_prepared_locator_without_queue_is_reexamined_on_normal_replay(tmp_path, monkeypatch):
    store, thread = _new_store(tmp_path)
    key = "prepared-owner"
    receipt = store.storage.wake_dedupe_path(thread, key)
    original = publication.write_private_json_file_atomic
    failed = []
    cause = OSError(errno.EIO, "single ordinary owner install failure")

    def install(path, *args, **kwargs):
        if path.parent.name == "urgent" and not failed:
            failed.append(path)
            raise cause
        return original(path, *args, **kwargs)

    for n in range(48):
        other = _emit(store, thread, f"other-{n}", f"other-{n}")
        store.wakes.mark_handled(other.wake_signal_id, now=400)
    assert not publication.advance_root_wake_index(store.storage, 8, rebuild=True)
    with monkeypatch.context() as patch:
        patch.setattr(publication, "write_private_json_file_atomic", install)
        with pytest.raises(OSError) as exc:
            _emit(store, thread, "prepared-root", key, urgent=True)
    assert exc.value is cause
    (source,) = failed
    frozen = json.loads(receipt.read_bytes())
    assert frozen["phase"] == "prepared" and not source.exists()
    assert _root_rows(store, thread)[(source.stem,)] == 1
    _advance_until(store, lambda: _verified(store, 2, receipt), limit=8)
    old_inode = receipt.stat().st_ino

    replay = _emit(store, thread, "prepared-root", key, urgent=True)
    assert replay.wake_signal_id == source.stem
    assert store.wakes.pending_one(replay.wake_signal_id) == replay
    assert receipt.stat().st_ino != old_inode
    with _observe(store, monkeypatch) as (_, bodies):
        for _ in range(48):
            if publication.advance_root_wake_index(store.storage, EVIDENCE_LIMIT_COUNT):
                break
        else:
            pytest.fail("正常 prepared 重放后未能完整覆盖")
    assert source in bodies and receipt in bodies
    assert publication.root_wake_pending(store.storage, ("prepared-root",), "", EVIDENCE_LIMIT_COUNT)


def test_changed_page_keeps_original_error_out_of_examined_and_rechecks(tmp_path, monkeypatch):
    store, thread = _new_store(tmp_path)
    for n in range(48):
        _emit(store, thread, f"healthy-{n}", f"healthy-{n}")
    assert not publication.advance_root_wake_index(store.storage, 8, rebuild=True)
    fresh = _emit(store, thread, "failed-read", "failed-read", urgent=True)
    source = store.storage.wake_signal_path(fresh)
    cause = OSError(errno.EIO, "ordinary read error", str(source))
    with _observe(store, monkeypatch, failure_path=source, fault=cause) as (attempted, bodies):
        with pytest.raises(DataCorruptionError) as failed:
            publication.advance_root_wake_index(store.storage, EVIDENCE_LIMIT_COUNT)
    assert failed.value.__cause__ is cause and source in attempted and source not in bodies
    assert 0 < len(bodies) < EVIDENCE_LIMIT_COUNT
    assert not _verified(store, 0, source)
    assert publication._task_index_coverage(store.storage) == "unknown"
    new = _emit(store, thread, "next-root", "next-root")
    with _observe(store, monkeypatch) as (_, reopened):
        for _ in range(48):
            if publication.advance_root_wake_index(store.storage, EVIDENCE_LIMIT_COUNT):
                break
        else:
            pytest.fail("恢复源读取后未完成")
    assert source in reopened and _anchor(store) is None
    assert _root_rows(store, thread)[(fresh.wake_signal_id,)] == 1
    assert _root_rows(store, thread)[(new.wake_signal_id,)] == 1


def test_new_interpreter_restarts_old_cursor_and_complete_releases_progress(tmp_path):
    store, thread = _new_store(tmp_path)
    old = {_emit(store, thread, f"reopen-{n}", f"reopen-{n}").wake_signal_id for n in range(40)}
    assert not publication.advance_root_wake_index(store.storage, 8, rebuild=True)
    _advance_until(store, lambda: bool(_anchor(store).record.inspection.examined[1]), limit=8)
    anchor = _anchor(store)
    inspection = weakref.ref(anchor.record.inspection)
    root = store.storage.root
    # 子解释器自带隔离的 HOME/TMPDIR，不依赖外层是否设置（Linux 选跑没有 TMPDIR）。
    env = {"HOME": str(tmp_path / "home"), "MY_AGENT_HOME": str(tmp_path / "home" / ".my-agent"), "TMPDIR": str(tmp_path)}
    repo = Path(__file__).resolve().parents[2]
    env.update(PATH="/usr/bin:/bin", PYTHONPATH=str(repo), PYTHONDONTWRITEBYTECODE="1")
    script = """
import sys
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation import store_wake_publication as p
home, thread = sys.argv[1:3]
store = ConversationStore(home, initialize=False)
key = str(store.storage.root.resolve())
assert key not in p._UNKNOWN_INDEX_REBUILDS
assert not p.advance_root_wake_index(store.storage, 8)
assert p._UNKNOWN_INDEX_REBUILDS[key].record.checkpoint[0] == 0
for turn in range(48):
    if p.advance_root_wake_index(store.storage, 8):
        break
else:
    raise AssertionError("fresh process did not complete")
for n in range(40):
    assert p.root_wake_pending(store.storage, (f"reopen-{n}",), "", 32)
assert key not in p._UNKNOWN_INDEX_REBUILDS
print("FRESH_INTERPRETER previous cookie restarted; 40 original roots read; clear on complete.")
"""
    checked = subprocess.run([sys.executable, "-B", "-X", "gil=0", "-c", script, str(root), thread],
                             cwd=repo, env=env, capture_output=True, text=True, timeout=30, check=True)
    assert "FRESH_INTERPRETER previous cookie restarted; 40 original roots read; clear on complete." in checked.stdout
    assert _root_rows(store, thread) == Counter((wake,) for wake in old)
    # Different interpreters cannot share in-memory state. The next normal use of
    # this still-live handle must drop its stale proof once it sees disk complete.
    assert publication.advance_root_wake_index(store.storage, 8)
    assert _anchor(store) is None and inspection() is None


def test_native_deadline_keeps_first_unread_dirent_in_original_cookie(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import agent_py_agent.agent.io.bounded_directory as native

    store, thread = _new_store(tmp_path)
    all_ids = {_emit(store, thread, f"native-{n}", urgent=True).wake_signal_id for n in range(20)}
    urgent = store.storage.wake_queue_dir / "urgent"
    entries = native.directory_entry_page(urgent, limit=32)
    expected = [name for name, _, _ in entries.entries if name.endswith(".json")]
    assert len(expected) > 2
    clock = [0.]
    original = publication._project_wake_source

    def read_item(storage, conn, path, *, receipt):
        result = original(storage, conn, path, receipt=receipt)
        clock[0] += 0.04
        return result

    with monkeypatch.context() as patch:
        patch.setattr(publication, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        patch.setattr(publication, "_project_wake_source", read_item)
        assert not publication.advance_root_wake_index(store.storage, 32, rebuild=True)
    frozen = _anchor(store).record
    assert len(frozen.inspection.examined[0]) == 2
    position = frozen.checkpoint
    assert position[0] == 0
    resumed = native.directory_entry_page(urgent, position[1], limit=32)
    assert next(name for name, _, _ in resumed.entries if name.endswith(".json")) == expected[2]
    with _observe(store, monkeypatch) as (_, bodies):
        for _ in range(24):
            if publication.advance_root_wake_index(store.storage, 32):
                break
        else:
            pytest.fail("原游标未读完最后一项")
    assert not {path.name for path in bodies} & set(expected[:2])
    assert _root_rows(store, thread) == Counter((wake,) for wake in all_ids)
