"""Ordinary reads: evicting an iterator or renaming an open document must remain observable."""
import os
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from agent_py_agent.agent.user_space import owner_quota as quota


@contextmanager
def buffered_cookies(block_entries):
    """Model a buffered directory reader's opaque, block-end cookies using real DirEntries."""
    real_open = quota.open_directory_beneath
    real_seek = os.lseek
    cookies = {}

    def opened(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        cookies[fd] = 0
        return fd

    origin = 1 << 48

    def seek(fd, offset, whence):
        if fd not in cookies:
            return real_seek(fd, offset, whence)
        if whence == os.SEEK_SET:
            cookies[fd] = offset
        return cookies[fd]

    @contextmanager
    def rows(fd):
        # Read actual names/metadata; only cookie granularity is synthesized.
        with os.scandir(fd) as stream:
            entries = sorted(stream, key=lambda e: e.name)
            start = cookies[fd] - origin if cookies[fd] else 0

            def buffered():
                for i in range(start, len(entries)):
                    end = min((i // block_entries + 1) * block_entries, len(entries))
                    cookies[fd] = origin + end
                    yield entries[i]

            yield buffered()

    with (patch.object(quota, "open_directory_beneath", opened), patch.object(os, "lseek", seek),
          patch.object(quota, "_quota_scandir", rows)):
        yield


def test_readable_root_progresses_after_each_buffered_cookie_eviction(tmp_path):
    root = tmp_path / "reading-room"
    root.mkdir()
    expected = 1439
    with buffered_cookies(1327):
        assert quota.reconcile_owner_quota_slice(root, max_entries=256, max_ms=5000)["complete"]
        for i in range(expected):
            (root / f"page-{i:04}").write_bytes(b"ok")
        previous = None
        while True:
            step = quota.reconcile_owner_quota_slice(root, max_entries=256, max_ms=5000)
            if step["complete"]:
                break
            cursor = step["cursor"]
            progress = (cursor["last_relpath"], cursor.get("prep", {}).get("enumerated", 0))
            scan = quota._QUOTA_SCANS.pop((os.getpid(), str(root.resolve())))
            scan["iterator"].close()
            assert previous is None or progress > previous, (previous, progress, step["settled_entries"])
            previous = progress
    assert step["usage_authoritative"]
    assert (step["used_bytes"], step["inode_count"]) == (2 * expected, expected)


def test_document_moved_during_direntry_stat_leaves_typed_observation_then_recovers(tmp_path):
    root = tmp_path / "reading-room"
    shelf, tail = root / "a-shelf", root / "z-pages"
    shelf.mkdir(parents=True)
    tail.mkdir()
    document = shelf / "draft"
    document.write_bytes(b"old")
    for i in range(150):
        (tail / f"page-{i:03}").write_bytes(b"x")
    count = quota.reconcile_owner_quota_slice
    assert count(root, max_entries=500, max_ms=5000)["used_bytes"] == 153
    first = count(root, max_entries=12, max_ms=5000)
    assert not first["complete"] and "a-shelf" in first["cursor"]["dir_stamps"]
    (shelf / "print-copy").write_bytes(b"printed")
    archived = tmp_path / "archived-draft"

    @contextmanager
    def reading(fd):
        with os.scandir(fd) as stream:
            def observed(entry):
                if entry.name != document.name:
                    return entry

                def stat(*, follow_symlinks):
                    document.rename(archived)
                    return entry.stat(follow_symlinks=follow_symlinks)

                return SimpleNamespace(name=entry.name, stat=stat)

            yield (observed(entry) for entry in stream)

    with patch.object(quota, "os", SimpleNamespace(**{**vars(os), "scandir": reading})):
        raced = count(root, max_entries=500, max_ms=5000)
    assert archived.exists(), "changed-directory settlement never observed the real DirEntry.stat"
    assert raced["complete"] and not raced["usage_authoritative"]
    assert raced["cursor"]["drift"] == {"path": "a-shelf/draft", "reason": "quota_drift:ENOENT"}
    assert raced["used_bytes"] == 153
    clean = count(root, max_entries=500, max_ms=5000)
    assert clean["complete"] and clean["usage_authoritative"]
    assert (clean["used_bytes"], clean["inode_count"]) == (157, 151)
