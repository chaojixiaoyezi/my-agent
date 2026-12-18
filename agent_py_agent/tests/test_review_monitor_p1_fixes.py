"""Storage-only reviews of late task edits. All originals live in this test's own fixture."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation import store_tasks
from agent_py_agent.agent.conversation.models import ThreadTaskLink
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.local_storage.segment_store import SegmentStore, initialize_segments
from agent_py_agent.agent.local_storage.stream_frames import SegmentRecord
from agent_py_agent.agent.user_space import task_record_pack as pack
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

_TASK = "tiles-a"
_REF = {"message_id": "side-observer"}
_CHANNELS = ("local/main", "feishu")


def _task(tmp_path, channel):
    identity = (OwnerIdentity.local_main() if channel == "local/main"
                else OwnerIdentity.provider_user("feishu", "ou_monthly_review"))
    root = Path(resolve_owner_home(tmp_path.resolve() / "synthetic", identity).home_dir)
    store = ConversationStore(root / "conversations", initialize=False)
    path = store.storage.task_path(_TASK)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    link = ThreadTaskLink("thread-monthly", _TASK, "count tiles", status="completed")
    path.write_bytes(json.dumps(link.to_dict(), sort_keys=True).encode())
    path.chmod(0o600)
    return store, path


# A second concrete writer re-materializes the *verified* bytes in a synthetic storage view,
# then takes the ordinary continuation write path. It neither runs nor fakes production retirement.
_OTHER_WRITER = """
import json, sqlite3, sys
from contextlib import closing
from pathlib import Path
from agent_py_agent.agent.common.json_io import locked_json_path, write_private_text_file_atomic_unlocked
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.local_storage.segment_store import SegmentStore
root, record, catalog, archive, stream, key, revision, task, row = json.load(sys.stdin)
path = Path(record)
with closing(sqlite3.connect(Path(catalog).as_uri() + '?mode=ro', uri=True)) as db:
    segment = SegmentStore(Path(archive), db, scope='review', stream=stream)
    raw = segment.read(key, revision).payload
with locked_json_path(path):
    assert not path.exists()
    write_private_text_file_atomic_unlocked(path, raw.decode(), ensure_parent_private=False, preserve_bytes=True)
t = ConversationStore(Path(root), initialize=False).tasks
changed = t.append_continuation_ref({"task_id": task, "row": row})
assert changed and changed.continuation_refs == (row,)
"""


@pytest.mark.parametrize("channel", _CHANNELS)
def test_earlier_absence_cannot_cancel_a_late_write_after_another_writer_put_the_record_back(
        tmp_path, monkeypatch, channel):
    store, path = _task(tmp_path, channel)
    original = path.read_bytes()
    archive, catalog = tmp_path / "independent-segment", tmp_path / "component.sqlite"
    archive.mkdir(mode=0o700)
    revision = pack._revision(path.stat(), original)
    key = f"conversations/tasks/{path.name}"
    with closing(sqlite3.connect(catalog)) as db:
        initialize_segments(db)
        seg = SegmentStore(archive, db, scope="review", stream=pack.TASK_RECORD_STREAM)
        seg.append(SegmentRecord(key, revision, 1_700_000_000, original), source_stamp=revision)
        assert seg.read(key, revision).payload == original

    actual_update = store_tasks.update_json_file_atomic
    attempts = 0
    # Deterministic interleave at the ordinary atomic-update boundary. The first failure is emitted
    # by the real require-existing read; no OSError, release witness, or returned payload is invented.
    def interleave(target, updater, **opts):
        nonlocal attempts
        assert target == path
        attempts += 1
        if attempts != 1:
            return actual_update(target, updater, **opts)
        with locked_json_path(path):
            path.rename(tmp_path / "unchanged-original")
        try:
            return actual_update(target, updater, **opts)
        except FileNotFoundError:
            repo = Path(__file__).resolve().parents[2]
            proc = subprocess.run([sys.executable, "-B", "-X", "gil=0", "-c", _OTHER_WRITER],
                                  cwd=repo, env={**{k: os.environ[k] for k in ("HOME", "MY_AGENT_HOME", "TMPDIR")},
                                                 "PATH": os.defpath, "PYTHONPATH": str(repo), "PYTHONDONTWRITEBYTECODE": "1"},
                                  input=json.dumps([str(path.parent.parent), str(path), str(catalog), str(archive),
                                                    pack.TASK_RECORD_STREAM, key, revision, _TASK, _REF]),
                                  capture_output=True, text=True, timeout=60)
            assert proc.returncode == 0, proc.stderr[-1000:]
            raise

    monkeypatch.setattr(store_tasks, "update_json_file_atomic", interleave)
    try:
        changed = store.tasks.update_goal({"task_id": _TASK, "goal": "count blue tiles"})
    except FileNotFoundError:
        changed = None
    result = store.tasks.load(_TASK)
    assert (tmp_path / "unchanged-original").read_bytes() == original
    assert result and result.status == "completed" and result.continuation_refs == (_REF,)
    assert changed and result.goal == "count blue tiles" and attempts <= 2


@pytest.mark.parametrize("channel", _CHANNELS)
def test_missing_input_inside_an_already_started_updater_is_not_replayed(tmp_path, channel):
    _, path = _task(tmp_path, channel)
    before = path.read_bytes(), path.stat().st_mtime_ns
    callbacks = []
    missing = tmp_path / "input-that-is-not-the-task"

    def updater(record):
        callbacks.append(record["task_id"])
        missing.read_bytes()
        return record

    with pytest.raises(FileNotFoundError) as error:
        store_tasks.update_task_link_file(path, updater)
    assert Path(error.value.filename) == missing
    assert callbacks == [_TASK] and (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_deferred_directory_batch_yields_without_polling_it_again_in_the_same_page(tmp_path, monkeypatch):
    """Zero names need not be end-of-directory. A deferred reader must get its next scheduling turn."""
    import time

    from agent_py_agent.agent.user_space import directory_paging, wake_ledger_pack

    directory = tmp_path / "conversations/wake_queue/handled"
    directory.mkdir(parents=True)
    (directory / "old-not-a-ledger.txt").touch()
    calls = []

    def deferred(*args, **kwargs):
        calls.append(1)
        assert len(calls) == 1, "the same already-deferred storage page was polled again without yielding"
        # A supported empty/incomplete response from the directory reader, not a pack or release permit.
        return [], {"last_scanned": 0}, False

    monkeypatch.setattr(directory_paging, "directory_page", deferred)
    page = wake_ledger_pack._Page(tmp_path, time.time(), time.monotonic() - 1, None, set())
    # 跟随 SA-11 886a49c01：发现续点是字典，起始续点为空字典。
    _cursor, complete = wake_ledger_pack._discover(page, {})
    assert not complete and not page.items and not page.orphans


def test_nonempty_tool_output_inventory_does_not_read_an_entire_rejected_directory(tmp_path, monkeypatch):
    """The optional empty blob directories must not defeat the run inventory entry bound."""
    from contextlib import ExitStack

    from agent_py_agent.agent.user_space import run_dir_pack

    run = tmp_path / "one-run"
    artifacts = run / "work" / "blobs" / "tool_outputs"
    artifacts.mkdir(parents=True)
    cap = run_dir_pack._UNIT_MAX_ENTRIES
    for seq in range(cap + 7):
        (artifacts / f"image-{seq:03d}.txt").write_text("a tile")
    identity = artifacts.stat()
    observed = 0

    def watched(fd):
        info = os.fstat(fd) if isinstance(fd, int) else os.stat(fd)
        return (info.st_dev, info.st_ino) == (identity.st_dev, identity.st_ino)

    class CountedIterator:
        def __init__(self, it):
            self.it = it

        def __iter__(self):
            return self

        def __next__(self):
            nonlocal observed
            item = next(self.it)
            observed += 1
            return item

        def close(self):
            return self.it.close()

        def __enter__(self):
            self.it.__enter__()
            return self

        def __exit__(self, *exc):
            return self.it.__exit__(*exc)

    class DirectoryObserver:
        # Only this module's two listing calls are counted, after the real filesystem returns.
        def __getattr__(self, name):
            return getattr(os, name)

        def listdir(self, fd):
            nonlocal observed
            result = os.listdir(fd)
            if watched(fd):
                observed += len(result)
            return result

        def scandir(self, fd):
            result = os.scandir(fd)
            return CountedIterator(result) if watched(fd) else result

    monkeypatch.setattr(run_dir_pack, "os", DirectoryObserver())
    with ExitStack() as stack:
        fd = os.open(run, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, fd)
        assert run_dir_pack._walk(fd, stack) is None
    assert observed <= cap, f"rejected a nonempty directory only after reading {observed} names (unit cap {cap})"


def test_nonblocking_late_edit_reports_ordinary_sqlite_contention_without_sleeping(tmp_path, monkeypatch):
    """The caller asked not to wait. Use one real update, an ordinary transaction and preserved bytes."""
    import errno
    import time

    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    _store, path = _task(tmp_path, "local/main")
    root = path.parents[2]
    raw = path.read_bytes()
    revision = pack._revision(path.stat(), raw)
    key = f"conversations/tasks/{path.name}"
    archive = root / "archive"
    archive.mkdir(mode=0o700)
    preserved = tmp_path / "original-task-link"
    with locked_json_path(path):
        path.rename(preserved)
    with RuntimeRepository(root / "runtime.db").transaction() as db:
        db.execute("SELECT 1")
    with closing(sqlite3.connect(":memory:")) as catalog, closing(sqlite3.connect(root / "runtime.db")) as writer:
        initialize_segments(catalog)
        seg = SegmentStore(archive, catalog, scope="review", stream=pack.TASK_RECORD_STREAM)
        seg.append(SegmentRecord(key, revision, 1_700_000_000, raw), source_stamp=revision)
        sleeps = []

        class ClockObservation:
            def __getattr__(self, name):
                return getattr(time, name)

            def sleep(self, seconds):
                sleeps.append(seconds)
                return time.sleep(seconds)

        monkeypatch.setattr(pack, "time", ClockObservation())
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        writer.execute("BEGIN EXCLUSIVE")
        try:
            with pytest.raises(OSError) as error:
                store_tasks.update_task_link_file(path, lambda link: link, blocking=False)
        finally:
            writer.rollback()
        assert preserved.read_bytes() == seg.read(key, revision).payload == raw
        assert not path.exists()
        assert (error.value.errno, sleeps) == (errno.EAGAIN, [])


def test_task_page_entry_limit_counts_names_replayed_after_a_cold_resume(tmp_path, monkeypatch):
    """Count real physical results for both the original name-list reader and its portable replacement."""
    import time

    from agent_py_agent.agent.user_space import directory_paging

    root = tmp_path / "home"
    parts = ("conversations", "tasks")
    tasks = root.joinpath(*parts)
    tasks.mkdir(parents=True)
    cap = pack._TASK_RECORD_PACK_PAGE_ENTRIES
    for i in range(2 * cap + 64):
        (tasks / f"tile-{i:05}.txt").touch()
    counts = []
    listing = getattr(pack, "directory_page", None)
    if listing is None:
        original = pack._sorted_names

        def counted(directory):
            result = original(directory)
            if isinstance(result, list):
                counts[-1] += len(result)
                return result

            def iterate():
                for item in result:
                    counts[-1] += 1
                    yield item

            return iterate()

        monkeypatch.setattr(pack, "_sorted_names", counted)
        position = ""
    else:
        # The cursor comes from the unmodified portable backend in a separate process. No stream
        # cache is shared. Its visited=cap-1 is an ordinary final batch boundary of the task pager.
        script = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.common.bounded_walk import directory_page
root, parts, limit = json.load(sys.stdin)
names, cursor, done = directory_page(Path(root), tuple(parts), {}, limit, require_dir_fd=False,
                                    native_directory_supported=lambda: False)
assert len(names) == limit and not done and cursor["visited"] == limit
print(json.dumps(cursor))
"""
        repo = Path(__file__).resolve().parents[2]
        child = subprocess.run([sys.executable, "-B", "-X", "gil=0", "-c", script], cwd=repo,
                               env={**{k: os.environ[k] for k in ("HOME", "MY_AGENT_HOME", "TMPDIR")},
                                    "PYTHONPATH": str(repo), "PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
                               input=json.dumps([str(root), list(parts), cap - 1]), capture_output=True,
                               text=True, timeout=60, check=True)
        position = {"dir": json.loads(child.stdout), "queue": [], "eof": False}
        monkeypatch.setattr(directory_paging, "_native_directory_supported", lambda: False)

        def watch(*args, **kwargs):
            names, state, eof = listing(*args, **kwargs)
            counts[-1] += state.get("last_scanned", len(names))
            return names, state, eof

        monkeypatch.setattr(pack, "directory_page", watch)

    for _ in range(24):
        counts.append(0)
        page = pack._Page(time.time(), time.monotonic() + 30, time.time_ns())
        position, done = pack._discover(root, None, position, page, frozenset(), frozenset())
        assert not page.pairs and not page.orphans
        if done or counts[-1] > cap:
            break
    assert max(counts) <= cap, f"one page consumed {max(counts)} physical names; budget {cap}"
    assert done
