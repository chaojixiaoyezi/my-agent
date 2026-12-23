"""从独立生成的普通合成快照恢复全局活动提示，不触碰原账。"""
from pathlib import Path

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.owner_activity_index import OwnerActivityIndex, next_hint_revision


def _saved_hint_snapshot(folder: Path) -> bytes:
    path = folder / "source.sqlite3"
    index = OwnerActivityIndex(path)
    index.note_facts(("feishu", "user", "cold"), False, False, revision=next_hint_revision())
    return path.read_bytes()


@pytest.mark.parametrize("snapshot", ["blank", "short", "unreadable"])
def test_saved_activity_copy_is_repopulated_from_owner_homes(tmp_path, caplog, snapshot):
    source = _saved_hint_snapshot(tmp_path)
    saved = {"blank": b"", "short": source[:len(source) // 2], "unreadable": b"unreadable synthetic backup"}[snapshot]
    owners = tmp_path / "target/owners"
    (owners / "providers/feishu/users/cold").mkdir(parents=True)
    path = owners.parent / "global_index/owner_activity.sqlite3"
    path.parent.mkdir()
    path.write_bytes(saved)
    index = OwnerActivityIndex(path)
    binding = discovery.bind_owner_activity_index(owners, index, sweep_seconds=60, freshness_seconds=30)
    try:
        binding.page(owners, limit=8, after_cursor=None)
    finally:
        binding.close()
    assert index.row(("feishu", "user", "cold")) is not None
    assert (tmp_path / "source.sqlite3").read_bytes() == source
    kept = [p for p in path.parent.glob(path.name + ".damaged-*")
            if not p.name.endswith(("-wal", "-shm", "-journal", ".lock"))]
    assert [p.read_bytes() for p in kept] == [saved]
    OwnerActivityIndex(path)
    message = "OWNER_ACTIVITY_EMPTY_SNAPSHOT" if snapshot == "blank" else "OWNER_ACTIVITY_INDEX_REBUILT"
    assert caplog.text.count(message) == 1
