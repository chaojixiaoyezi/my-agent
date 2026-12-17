"""R1b: real transactions and self-interrupting interpreters; only private synthetic ordinary files."""
from __future__ import annotations

import errno
import hashlib
import importlib
import importlib.util
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tarfile
import time
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import owner_day_volume as physical
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space.owner_quota import owner_day_volume_writer
from agent_py_agent.tests.test_fr_owner_day_volume import _publish_legacy, _wire

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "agent_py_agent.agent.user_space.owner_day_volume_publish"
RELEASES = {"1208": "155d6e71a514093a82a6c9c988487b53176a606f", "1217": "1c0e8c325dd6332915bf5089c6e300bef8e35d44"}
DAY = date(2024, 2, 29)
KEY, REQUEST, BODY = 'fixtures/键"1', "toy-A", b"\x00\xff\nfixture"
STREAM = "fr-publish-test"


def _api():
    assert importlib.util.find_spec(PACKAGE), "missing K0-backed day-volume publication"
    return importlib.import_module(PACKAGE)


@pytest.fixture(params=("local/main", "providers/feishu/users/synthetic"))
def owner(tmp_path, request):
    root = tmp_path.resolve() / "owners" / request.param
    root.mkdir(mode=0o700, parents=True)
    db = root / "runtime.db"
    ensure_private_sqlite_birth(db)
    RuntimeRepository(db)
    assert raise_storage_generation(db)
    doc = {"example": {"after": "a"}}
    json_io.write_private_json_file_atomic(root / core.CURSOR.sources[0].pattern, doc)
    assert state.activate(root, core.CURSOR, ready=True).state == "imported"
    return root


def _pub(owner):
    return _api().DayVolumePublisher.open(owner)


def _put(pub, path=KEY, body=BODY, *, expected=0, day=DAY):
    return pub.put(day, path, REQUEST, body, expected_rev=expected, ready=True)


def _sql(owner, sql, params=()):
    with closing(sqlite3.connect((owner / "owner_state.sqlite3").as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(sql, params).fetchall()


def _volume(owner, day=DAY, seq=1):
    return owner / "data/day-volumes" / STREAM / day.isoformat() / physical.receipt_segment_filename(seq)


def _state(pub, day=DAY):
    w = pub.watermark(day)
    return w.published, w.sequence, w.end


def _worker(tree, code, *args, pipe=False):
    # Bound each interpreter's own lifetime. No process-list queries or signals to another PID.
    return subprocess.Popen([sys.executable, "-X", "gil=0", "-c", "import signal; signal.alarm(90)\n" + code, *map(str, args)],
                            cwd=tree, env={**os.environ, "PYTHONPATH": str(tree)},
                            stdout=subprocess.PIPE if pipe else None, text=True)


_CHILD = """
import sys
from pathlib import Path
from agent_py_agent.tests.test_fr_day_volume_publish import _child_action
_child_action(Path(sys.argv[1]), *sys.argv[2:])
"""


def _child_action(owner, point, marker=None):
    mod = _api()
    pub = _pub(owner)
    def stop(*_args, **_kwargs):
        signal.raise_signal(signal.SIGKILL)  # One sacrificial interpreter, itself.
    if point == "reserved":
        mod._materialize = stop
    elif point in ("mid-write", "written"):
        def write(fd, data):
            n = len(data) // 2 if point == "mid-write" else len(data)
            assert os.write(fd, data[:n]) == n
            stop()
        physical._write_frame = write
    elif point == "synced":
        mod._commit = stop
    elif point == "concurrent":
        Path(marker).touch()
        try:
            receipt = _put(pub)
        except state.OwnerStateError as exc:
            print(exc.code, flush=True)
        else:
            print(receipt.revision, flush=True)
        return
    else:
        assert point == "published"
    _put(pub)
    assert point == "published"
    stop()


def _interrupt(owner, point):
    proc = _worker(ROOT, _CHILD, owner, point)
    assert proc.wait() == -signal.SIGKILL


@pytest.mark.parametrize("point", ("reserved", "mid-write", "written", "synced", "published"))
def test_crash_boundaries_and_exact_retry(owner, point):
    pub = _pub(owner)
    previous = _put(pub, "fixtures/before", b"before")
    _interrupt(owner, point)
    reopened = _pub(owner)
    line = _wire(REQUEST, KEY, BODY)
    want = len(line) if point in ("written", "synced", "published") else len(line)//2 if point == "mid-write" else 0
    assert _volume(owner).stat().st_size == previous.length + want
    pending = _sql(owner, "SELECT token FROM fr_staging")
    if point == "published":
        assert not pending and reopened.get(KEY) == BODY
        token, = _sql(owner, "SELECT committed_token FROM fr_entity WHERE canonical_key=?", (KEY,))[0]
        assert reopened.recover(ready=True) is None
    else:
        assert len(pending) == 1 and reopened.get(KEY) is None
        assert _sql(owner, "SELECT COUNT(*) FROM fr_segment") == [(1,)]
        assert _state(reopened) == (1, 1, previous.length)
        token = pending[0][0]
        # The singleton's canonical key is outside FileRows' nonempty public-key space.
        # Inspect the durable binding itself (including encoded-frame hash), not the physical tail.
        stage_key, rev, manifest, physical_owner, epoch = _sql(owner,
            "SELECT s.canonical_key,s.expected_rev,s.source_signature,n.physical_owner,n.epoch "
            "FROM fr_staging s JOIN fr_namespace n ON s.ns=n.id")[0]
        fields = json.loads(manifest)
        assert (stage_key, rev, fields[:6]) == ("", 0, [1, STREAM, "fr_test_day_volume", DAY.isoformat(), KEY, REQUEST])
        assert physical_owner and epoch.startswith(physical_owner + ":")
        assert fields[6:10] == [1, previous.length, len(line), hashlib.sha256(line).hexdigest()]
        assert reopened.retry(KEY, expected_rev=0, token=token, ready=True).token == token
    receipt = _pub(owner).retry(KEY, expected_rev=0, token=token, ready=True)
    assert (receipt.revision, receipt.sequence, receipt.offset, receipt.length, receipt.sha256) == (
        1, 1, previous.length, len(line), hashlib.sha256(line).hexdigest())
    assert receipt.body_digest == hashlib.sha256(BODY).hexdigest()
    assert reopened.get(KEY) == BODY and reopened.get("fixtures/before") == b"before"
    assert _state(reopened) == (2, 1, previous.length + len(line))
    assert _sql(owner, "SELECT ordinal,byte_offset,byte_length,sha256 FROM fr_segment WHERE canonical_key=?", (KEY,)) == [
        (0, previous.length, len(line), receipt.sha256)]
    assert _volume(owner).read_bytes() == _wire(REQUEST, "fixtures/before", b"before") + line


def test_next_writer_recovers_from_intent_and_keeps_dates_separate(owner):
    pub = _pub(owner)
    _interrupt(owner, "mid-write")
    assert pub.get(KEY) is None
    for op in (lambda: physical.read_day_item(owner, STREAM, DAY, KEY, REQUEST),
               lambda: owner_day_volume_writer(owner).append(STREAM, DAY, KEY, REQUEST, b"other"),
               lambda: physical.DayFrameSpan(STREAM, DAY, 1, 0, 1, "x", None).read(owner, KEY, REQUEST)):
        with pytest.raises(physical.InvalidReceiptFrame, match="publication"):
            op()
    next_day = DAY + timedelta(days=1)
    newer = _put(pub, KEY, b"next", expected=1, day=next_day)
    assert (newer.revision, newer.sequence, newer.offset) == (2, 1, 0)
    assert pub.get(KEY) == b"next"
    assert _state(pub) == (1, 1, len(_wire(REQUEST, KEY, BODY)))
    assert _state(pub, next_day) == (1, 1, newer.length)


def test_concurrent_writers_same_key_one_refused(owner, tmp_path):
    _pub(owner)
    markers = [tmp_path / f"writing-{i}" for i in range(2)]
    procs = []
    try:
        with owner_day_volume_writer(owner)._lane():
            procs = [_worker(ROOT, _CHILD, owner, "concurrent", marker, pipe=True) for marker in markers]
            until = time.monotonic() + 70
            while not all(m.exists() for m in markers):
                assert time.monotonic() < until and all(p.poll() is None for p in procs)
                time.sleep(.02)
        out = [p.communicate()[0].strip() for p in procs]
        assert sorted(out) == ["1", "OWNER_STATE_FR_REV_CONFLICT"]
        assert all(p.returncode == 0 for p in procs)
    finally:
        for p in procs:
            p.wait()  # children self-time-out
    line = _wire(REQUEST, KEY, BODY)
    assert _volume(owner).read_bytes() == line
    assert _state(_pub(owner)) == (1, 1, len(line))
    assert _sql(owner, "SELECT COUNT(*) FROM fr_segment") == [(1,)]


@pytest.mark.parametrize("point", ("reserved", "mid-write", "synced"))
def test_revocation_burns_slot_without_advancing_visible_prefix(owner, point):
    pub = _pub(owner)
    first = _put(pub, "fixtures/kept", b"keep")
    _interrupt(owner, point)
    token = _sql(owner, "SELECT token FROM fr_staging")[0][0]
    before = _volume(owner).read_bytes()
    assert pub.tombstone(KEY, expected_rev=0, ready=True) == 1
    with pytest.raises(state.OwnerStateError, match="REV_CONFLICT|TOMBSTONED"):
        pub.retry(KEY, expected_rev=0, token=token, ready=True)
    assert pub.recover(ready=True) is None and _state(pub) == (1, 1, first.length)
    assert pub.get(KEY) is None and pub.get("fixtures/kept") == b"keep"
    next_ = _put(pub, "fixtures/after", b"after")
    assert (next_.sequence, next_.offset) == (2, 0) and _volume(owner).read_bytes() == before
    assert _state(pub) == (2, 2, next_.length)
    # Later publications cannot move the old physical prefix past the burned reservation.
    assert (pub.segment_end(DAY, 1), pub.segment_end(DAY, 2)) == (first.length, next_.length)
    assert not _sql(owner, "SELECT * FROM fr_segment WHERE canonical_key=?", (KEY,))
    assert pub.tombstone("fixtures/after", expected_rev=1, ready=True) == 2
    with pytest.raises(state.OwnerStateError, match="REV_CONFLICT|TOMBSTONED"):
        pub.retry("fixtures/after", expected_rev=0, token=next_.token, ready=True)
    assert pub.get("fixtures/after") is None


@pytest.mark.parametrize("restore_copy", (False, True))
def test_missing_or_replaced_k0_stops_without_scanning(owner, restore_copy):
    pub = _pub(owner)
    _interrupt(owner, "synced")
    path = owner / "owner_state.sqlite3"
    moved = owner.parent / "synthetic-unavailable.db"
    path.rename(moved)
    if restore_copy:
        path.write_bytes(moved.read_bytes())
        path.chmod(0o600)
    volume = _volume(owner)
    snapshot = (volume.stat().st_size, volume.stat().st_mtime_ns, volume.read_bytes())
    for op in (lambda: _pub(owner), lambda: pub.get(KEY), lambda: pub.recover(ready=True), lambda: _put(pub)):
        with pytest.raises(state.OwnerStateError, match="MISSING_WITH_WITNESS"):
            op()
    assert path.exists() == restore_copy
    assert (volume.stat().st_size, volume.stat().st_mtime_ns, volume.read_bytes()) == snapshot


def test_dir_sync_failure_retries_with_no_database_writer_during_volume_io(owner, monkeypatch):
    pub = _pub(owner)
    path = _volume(owner)
    real_sync, real_write = os.fsync, physical._write_frame
    events = []
    def write(fd, data):
        with closing(sqlite3.connect((owner / "owner_state.sqlite3").as_uri()+"?mode=rw", uri=True, timeout=0)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            assert conn.execute("SELECT count(*) FROM fr_staging").fetchone() == (1,)
            assert conn.execute("SELECT count(*) FROM fr_segment").fetchone() == (0,)
            conn.rollback()
        return real_write(fd, data)
    def sync(fd):
        for label, peer in (("file", path), ("day", path.parent), ("stream", path.parent.parent)):
            if peer.exists() and os.path.samestat(os.fstat(fd), peer.stat()):
                events.append(label)
                if label == "stream" and events.count(label) == 1:
                    raise OSError(errno.ENOSPC, "synthetic directory flush failure")
        return real_sync(fd)
    monkeypatch.setattr(physical, "_write_frame", write)
    monkeypatch.setattr(os, "fsync", sync)
    with pytest.raises(OSError) as err:
        _put(pub)
    assert err.value.errno == errno.ENOSPC
    assert pub.get(KEY) is None and _state(pub) == (0, 0, 0)
    assert pub.recover(ready=True).revision == 1 and pub.get(KEY) == BODY
    assert events == ["file", "day", "stream"] * 2


def test_rollover_uses_encoded_length_without_gaps_or_overwriting_old_revision(owner, monkeypatch):
    pub = _pub(owner)
    line = _wire(REQUEST, KEY, BODY)
    monkeypatch.setattr(physical, "_RECEIPT_MAX_SEGMENT_BYTES", len(line)*2)
    first = _put(pub)
    second = _put(pub, expected=1)
    third = _put(pub, expected=2)
    assert [(x.revision, x.sequence, x.offset) for x in (first, second, third)] == [
        (1, 1, 0), (2, 1, len(line)), (3, 2, 0)]
    assert _state(pub) == (3, 2, len(line))
    assert (pub.segment_end(DAY, 1), pub.segment_end(DAY, 2)) == (len(line)*2, len(line))
    assert _volume(owner).read_bytes() == line * 2
    assert _volume(owner, seq=2).read_bytes() == line
    assert _sql(owner, "SELECT COUNT(*) FROM fr_entity WHERE canonical_key=?", (KEY,)) == [(1,)]
    with pytest.raises(state.OwnerStateError, match="REV_CONFLICT"):
        pub.retry(KEY, expected_rev=0, token=first.token, ready=True)


def test_ordinary_unindexed_legacy_bytes_are_not_a_reservation(owner):
    pub = _pub(owner)
    leaf = _volume(owner)
    raw = _publish_legacy(owner, REQUEST, [(KEY, BODY)])
    leaf.parent.mkdir(parents=True)
    leaf.write_bytes(raw)  # preexisting ordinary sample, no K0 ticket
    assert pub.get(KEY) is None and pub.recover(ready=True) is None
    with pytest.raises(state.OwnerStateError, match="PROOF_MISMATCH"):
        _put(pub)
    assert leaf.read_bytes() == raw and _state(pub) == (0, 0, 0)
    assert not _sql(owner, "SELECT 1 FROM fr_segment") and not _sql(owner, "SELECT 1 FROM fr_staging")


def test_no_per_item_files_and_refusal_before_a_write_ticket(owner):
    pub = _pub(owner)
    def names():
        return {p.relative_to(owner).as_posix() for p in owner.rglob("*") if p.is_file()}
    before = names()
    with pytest.raises(state.OwnerStateError, match="FENCED"):
        pub.put(DAY, KEY, REQUEST, BODY, expected_rev=0)
    assert before == names()
    # Losing K0 before even the first append must not create a volume *or* a new lock anchor.
    db = owner / "owner_state.sqlite3"
    aside = owner.parent / "temporarily-unavailable.sqlite3"
    db.rename(aside)
    try:
        missing = names()
        with pytest.raises(state.OwnerStateError, match="MISSING_WITH_WITNESS"):
            _put(pub)
        assert names() == missing
    finally:
        aside.rename(db)
    _put(pub)
    after = names()
    _put(pub, "fixtures/second", b"")
    assert after == names()
    new = after - before
    assert _volume(owner).relative_to(owner).as_posix() in new
    assert all(n == ".owner-quota.lock" or n.startswith("data/day-volumes/") or
               n in {"owner_state.sqlite3-shm", "owner_state.sqlite3-wal", "runtime.db-shm", "runtime.db-wal"}
               for n in new)
    assert pub.segment_end(DAY, 1) == _volume(owner).stat().st_size


def test_one_sqlite_commit_rolls_back_head_locator_and_watermark_together(owner, monkeypatch):
    pub = _pub(owner)
    def no_watermark(*_args):
        raise InterruptedError("synthetic failure inside short CAS")
    with monkeypatch.context() as patch:
        patch.setattr(_api(), "_store_mark", no_watermark)
        with pytest.raises(InterruptedError):
            _put(pub)
    assert pub.get(KEY) is None and _state(pub) == (0, 0, 0)
    assert not _sql(owner, "SELECT 1 FROM fr_segment") and len(_sql(owner, "SELECT token FROM fr_staging")) == 1
    assert _pub(owner).recover(ready=True).revision == 1


@pytest.fixture(scope="module")
def old_tree(tmp_path_factory):
    trees = {}
    def export(label):
        if label in trees:
            return trees[label]
        commit = RELEASES[label]
        if not (ROOT / ".git").exists():
            pytest.skip("exact old reader requires Git worktree")
        out = tmp_path_factory.mktemp("old" + label)
        bundle = out / "code.tar"
        subprocess.run(["git", "archive", "-o", str(bundle), commit, "agent_py_agent/__init__.py", "agent_py_agent/agent",
                        "agent_py_agent/cli", "agent_py_agent/config", "agent_py_agent/vendor", "pyproject.toml"],
                       cwd=ROOT, check=True)
        with tarfile.open(bundle) as source:
            source.extractall(out, filter="data")
        trees[label] = out
        return out
    return export


def _old_read(tree, route, name, spans):
    code = """
import json, sys
from pathlib import Path
from types import SimpleNamespace
from agent_py_agent.agent.gateway_parts import owner_retention as archive
assert Path(archive.__file__).resolve().is_relative_to(Path.cwd())
route, name, spans = Path(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3])
for path, offset, length, digest, body in spans:
    value = archive._read_sealed_receipt_row(SimpleNamespace(root=route), path, (name,offset,length,digest), deadline=None)
    assert value.hex() == body
"""
    assert _worker(tree, code, route, name, json.dumps(spans)).wait() == 0


def test_old_writer_bytes_and_exact_1208_reader_unchanged(owner, old_tree):
    members = [(KEY, BODY), ("fixtures/empty", b"")]
    raw = _publish_legacy(owner, REQUEST, members)
    assert raw == b"".join(_wire(REQUEST, path, body) for path, body in members)
    name = physical.receipt_segment_filename(1)
    route = owner / "legacy-view"
    (route / "archive").mkdir(parents=True)
    (route / "archive" / name).write_bytes(raw)
    rows, end = [], 0
    for path, body in members:
        n = len(_wire(REQUEST, path, body))
        rows.append((path, end, n, hashlib.sha256(body).hexdigest(), body.hex()))
        end += n
    _old_read(old_tree("1208"), route, name, rows)


def test_published_spans_read_by_1208_and_k0_state_by_1217(owner, old_tree):
    pub = _pub(owner)
    records = [(KEY, BODY), ("fixtures/empty", b"")]
    entries = [_put(pub, key, body) for key, body in records]
    route = owner/"old-view"
    (route/"archive").mkdir(parents=True)
    assert len({(e.day, e.sequence) for e in entries}) == 1
    seg = _volume(owner, entries[0].day, entries[0].sequence)
    (route/"archive"/seg.name).write_bytes(seg.read_bytes())
    _old_read(old_tree("1208"), route, seg.name,
              [(e.key, e.offset, e.length, e.body_digest, b.hex()) for e, (_, b) in zip(entries, records, strict=True)])
    rev, rows, _ = state.read_snapshot(owner, core.CURSOR)
    code = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.user_space import core_state as core, owner_state as state
assert Path(state.__file__).resolve().is_relative_to(Path.cwd())
rev, rows, _ = state.read_snapshot(Path(sys.argv[1]), core.CURSOR)
assert [rev, [(r.key, r.revision, r.value.hex()) for r in rows]] == [int(sys.argv[2]), [tuple(r) for r in json.loads(sys.argv[3])]]
"""
    assert _worker(old_tree("1217"), code, owner, rev, json.dumps([(r.key, r.revision, r.value.hex()) for r in rows])).wait() == 0
