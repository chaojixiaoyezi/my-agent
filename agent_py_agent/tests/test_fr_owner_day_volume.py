"""R1a: synthetic physical bytes only; no service, live owner, model, or family switch."""

from __future__ import annotations

import base64
import errno
import hashlib
import importlib
import importlib.util
import json
import os
import subprocess
import sys
import tarfile
import time
from datetime import date
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import owner_retention
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

DAY = date(2024, 2, 28)
NEXT_DAY = date(2024, 2, 29)
MIB = 1024 * 1024
REL1208 = "155d6e71a514093a82a6c9c988487b53176a606f"
PACKAGE = "agent_py_agent.agent.user_space.owner_day_volume"


def _api():
    assert importlib.util.find_spec(PACKAGE) is not None, "the shared owner day-volume primitive is absent"
    return importlib.import_module(PACKAGE)


@pytest.fixture(params=("local/main", "providers/feishu/users/synthetic"))
def owner(tmp_path, request):
    root = tmp_path / "owners" / request.param
    root.mkdir(mode=0o700, parents=True)
    return root


def _wire(key, path, body):
    # Independent wire oracle: compact UTF-8, same field order, standard base64, one trailing LF.
    digest = hashlib.sha256(body).hexdigest().encode("ascii")
    def quote(value):
        return json.dumps(value, ensure_ascii=False).encode("utf-8")
    return (b'{"schema_generation":1,"path":' + quote(path) + b',"request_id":' + quote(key)
            + b',"digest":"' + digest + b'","body":"' + base64.b64encode(body) + b'"}\n')


def _publish_legacy(owner, key, members):
    paths = gateway_paths_from_root(owner / "synthetic-gateway")
    paths.root.mkdir(mode=0o700)
    _, segment, _, _ = owner_retention._publish_receipt_segment(paths, [(key, members)])
    assert [owner_retention.lookup_sealed_receipt(paths, path) for path, _ in members] == [v for _, v in members]
    return (paths.receipt_archive / segment).read_bytes()


def test_legacy_receipt_wire_and_raw_body_limit_unchanged(owner):
    key = "toy-收"
    members = [('fixtures/键"1', bytes(range(256))), ("fixtures/empty", b""), ("fixtures/full", b"x" * MIB)]
    assert _publish_legacy(owner, key, members) == b"".join(_wire(key, path, body) for path, body in members)


def _add(api, owner, key, path, body, *, stream="turn", day=DAY):
    from agent_py_agent.agent.user_space.owner_quota import owner_day_volume_writer

    writer = owner_day_volume_writer(owner)
    assert type(writer) is api.OwnerDayVolumeWriter
    return writer.append(stream, day, path, key, body)


def test_day_wire_matches_old_publisher(owner):
    api = _api()
    key, path, body = "toy-收", 'fixtures/键"1', b"\x00\xfe\xff\n"
    span = _add(api, owner, key, path, body)
    assert span.file(owner).read_bytes() == _publish_legacy(owner, key, [(path, body)]) == _wire(key, path, body)
    assert (span.sequence, span.offset, span.length, span.opened) == (1, 0, len(_wire(key, path, body)), "day")
    assert span.digest == hashlib.sha256(body).hexdigest()
    assert span.read(owner, path, key) == body


def _mebibyte_item(key):
    # Pad only the logical name to align base64's 4-byte quantum with the exact byte cap.
    path = "fixtures/项"
    path += "x" * ((MIB - len(_wire(key, path, b""))) % 4)
    body = b"x" * ((MIB - len(_wire(key, path, b""))) // 4 * 3)
    assert len(_wire(key, path, body)) == MIB
    return path, body


def test_size_is_encoded_with_exact_equality_and_separate_rollovers(owner):
    api = _api()
    spans = []
    for i in range(8):
        key = f"toy-{i}"
        path, body = _mebibyte_item(key)
        spans.append(_add(api, owner, key, path, body))
    assert [(s.sequence, s.offset, s.length) for s in spans] == [(1, i * MIB, MIB) for i in range(8)]
    assert [s.opened for s in spans] == ["day", *([None] * 7)]
    assert spans[-1].file(owner).stat().st_size == 8 * MIB
    with pytest.raises(ValueError, match="encoded"):
        _add(api, owner, key, path + "x", body)  # 1 byte too large; raw body unchanged.
    roll = _add(api, owner, "small", "fixtures/small", b"0")
    day = _add(api, owner, "later", "fixtures/small", b"1", day=NEXT_DAY)
    assert [(s.sequence, s.offset, s.opened) for s in (roll, day)] == [(2, 0, "capacity"), (1, 0, "day")]
    assert len({spans[0].file(owner), roll.file(owner), day.file(owner)}) == 3
    assert len(list(owner.rglob("*.jsonl"))) == 3


def test_read_is_scoped_and_does_not_create_missing_volume(owner):
    api = _api()
    assert api.read_day_item(owner, "turn", DAY, "fixtures/a", "same") is None
    assert list(owner.iterdir()) == []
    for channel, day, body in (("turn", DAY, b"a"), ("audit", DAY, b"b"), ("turn", NEXT_DAY, b"c")):
        _add(api, owner, "same", "fixtures/a", body, stream=channel, day=day)
    assert [api.read_day_item(owner, stream, day, "fixtures/a", "same")
            for stream, day in (("turn", DAY), ("audit", DAY), ("turn", NEXT_DAY))] == [b"a", b"b", b"c"]
    assert api.read_day_item(owner, "turn", DAY, "fixtures/a", "another") is None


def test_two_independent_writers_one_logical_value(owner):
    api = _api()
    from agent_py_agent.agent.user_space.owner_quota import (
        _QUOTA_LOCK_BASENAME,
        _locked_owner_quota,
    )

    child = """
import sys
from datetime import date
from pathlib import Path
from agent_py_agent.agent.user_space.owner_quota import owner_day_volume_writer
Path(sys.argv[2]).touch()
s = owner_day_volume_writer(Path(sys.argv[1])).append('turn', date(2024, 2, 28), 'fixtures/same', 'same', b'v')
print(s.offset, flush=True)
"""
    workers = []
    try:
        # Hold the existing cross-process owner gate, start two distinct interpreters, then release both.
        with _locked_owner_quota(owner / _QUOTA_LOCK_BASENAME):
            ready = [owner.parent / f"ready-{i}" for i in range(2)]
            for marker in ready:
                workers.append(subprocess.Popen([sys.executable, "-X", "gil=0", "-c", child, str(owner), str(marker)],
                                                stdout=subprocess.PIPE, text=True))
            deadline = time.monotonic() + 45
            while not all(marker.exists() for marker in ready):
                assert time.monotonic() < deadline and all(p.poll() is None for p in workers)
                time.sleep(0.01)
            assert all(p.poll() is None for p in workers)
        offsets = sorted(int(p.communicate(timeout=45)[0]) for p in workers)
        assert all(p.returncode == 0 for p in workers)
    finally:
        for p in workers:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=10)
    wire = _wire("same", "fixtures/same", b"v")
    assert offsets == [0, len(wire)]
    files = list(owner.rglob("*.jsonl"))
    assert len(files) == 1 and files[0].read_bytes() == wire * 2
    assert api.read_day_item(owner, "turn", DAY, "fixtures/same", "same") == b"v"
    assert [p.name for p in owner.rglob("*.lock")] == [_QUOTA_LOCK_BASENAME + ".lock"]


def test_duplicate_straddles_full_volume_conflicting_bytes_not_chosen(owner, monkeypatch):
    api = _api()
    wire = _wire("same", "fixtures/key", b"v")
    monkeypatch.setattr(api, "_RECEIPT_MAX_SEGMENT_BYTES", len(wire))
    one, two = [_add(api, owner, "same", "fixtures/key", b"v") for _ in range(2)]
    assert (one.sequence, two.sequence, two.opened) == (1, 2, "capacity")
    assert one.file(owner).read_bytes() == two.file(owner).read_bytes() == wire
    assert api.read_day_item(owner, "turn", DAY, "fixtures/key", "same") == b"v"
    _add(api, owner, "same", "fixtures/key", b"w")
    with pytest.raises(api.InvalidReceiptFrame, match="conflict"):
        api.read_day_item(owner, "turn", DAY, "fixtures/key", "same")


@pytest.mark.parametrize("fault", ("short", "enospc", "partial-enospc"))
def test_incomplete_writes_are_never_success_and_next_append_repairs(owner, monkeypatch, fault):
    api = _api()
    previous = _add(api, owner, "old", "fixtures/old", b"old")
    original = previous.file(owner).read_bytes()
    def write(fd, data):
        if fault != "enospc":
            n = os.write(fd, data[:9])
            if fault == "short":
                return n
        raise OSError(errno.ENOSPC, "synthetic full device")
    with monkeypatch.context() as patch:
        patch.setattr(api, "_write_frame", write)
        with pytest.raises(OSError) as error:
            _add(api, owner, "lost", "fixtures/new", b"partial")
    assert error.value.errno == (errno.EIO if fault == "short" else errno.ENOSPC)
    assert previous.file(owner).stat().st_size == len(original) + (0 if fault == "enospc" else 9)
    assert api.read_day_item(owner, "turn", DAY, "fixtures/old", "old") == b"old"
    assert api.read_day_item(owner, "turn", DAY, "fixtures/new", "lost") is None
    following = _add(api, owner, "other", "fixtures/after", b"ok")
    assert following.sequence == 1 and following.offset == len(original)
    assert following.file(owner).read_bytes() == original + _wire("other", "fixtures/after", b"ok")


def test_full_write_late_enospc_issues_no_span_and_retry_is_unambiguous(owner, monkeypatch):
    api = _api()
    old = _add(api, owner, "kept", "fixtures/old", b"kept")
    inode = old.file(owner).stat()
    sync = os.fsync

    def fail_sync(fd):
        if os.path.samestat(os.fstat(fd), inode):
            raise OSError(errno.ENOSPC, "synthetic delayed allocation failure")
        return sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_sync)
        with pytest.raises(OSError) as error:
            _add(api, owner, "same", "fixtures/new", b"new")
        assert error.value.errno == errno.ENOSPC
    assert old.read(owner, "fixtures/old", "kept") == b"kept"
    retry = _add(api, owner, "same", "fixtures/new", b"new")
    assert retry.read(owner, "fixtures/new", "same") == b"new"
    assert api.read_day_item(owner, "turn", DAY, "fixtures/new", "same", sequences=(retry.sequence,)) == b"new"


@pytest.fixture(scope="module")
def release_tree(tmp_path_factory):
    repo = Path(__file__).resolve().parents[2]
    if not (repo / ".git").exists():
        pytest.skip("source archive has no 1208 Git object; run this whole file from a checkout")
    check = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", REL1208 + "^{commit}"], check=False)
    if check.returncode:
        pytest.skip("1208 release object unavailable; run this whole file from a complete checkout")
    export = tmp_path_factory.mktemp("release1208")
    packed = export / "source.tar"
    subprocess.run(["git", "-C", str(repo), "archive", "-o", str(packed), REL1208, "agent_py_agent/__init__.py",
                    "agent_py_agent/agent", "agent_py_agent/cli", "agent_py_agent/config"], check=True)
    with tarfile.open(packed) as tar:
        tar.extractall(export, filter="data")
    return export


def test_1208_rebuild_and_point_reader_accept_new_frames(owner, release_tree):
    api = _api()
    items = [("req-A", 'fixtures/键"1', b"\0\xff\x01"), ("req-B", "fixtures/second", b"")]
    spans = [_add(api, owner, *item) for item in items]
    # 1208 does not discover a new owner route. Give its unchanged parser the exact physical bytes and old name.
    route = owner / "release-reader"
    (route / "archive").mkdir(parents=True)
    target = route / "archive" / spans[0].file(owner).name
    target.write_bytes(spans[0].file(owner).read_bytes())
    assert target.read_bytes() == b"".join(_wire(*row) for row in items)
    child = """
import json, sqlite3, sys
from pathlib import Path
from types import SimpleNamespace
from agent_py_agent.agent.gateway_parts import owner_retention as archive
assert Path(archive.__file__).resolve().is_relative_to(Path.cwd())
root, name = Path(sys.argv[1]), sys.argv[2]
p = SimpleNamespace(root=root)
with sqlite3.connect(':memory:') as c:
    c.execute('CREATE TABLE rebuild_fragment(offset INTEGER,raw BLOB)')
    rows, end, _, finished, fragment, _ = archive._append_rebuilt_segment(
        c, p, name, byte_limit=8*1024*1024, offset=0, generation='', deadline=float('inf'))
assert finished and not fragment and end == (root/'archive'/name).stat().st_size
print(json.dumps([archive._read_sealed_receipt_row(p, path, (seg, pos, n, sha), deadline=None).hex()
                  for path, seg, pos, n, sha in rows]))
"""
    p = subprocess.run([sys.executable, "-X", "gil=0", "-c", child, str(route), target.name],
                       cwd=release_tree, env={**os.environ, "PYTHONPATH": str(release_tree)},
                       capture_output=True, text=True, check=True, timeout=60)
    assert json.loads(p.stdout) == [b.hex() for _, _, b in items]
