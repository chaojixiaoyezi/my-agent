"""W13：真实展示归档写入、维护通道与读回的生命周期及隔离反例。"""
import json
import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.conversation import display_archive as archive
from agent_py_agent.agent.conversation import display_archive_maintenance as maintenance
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.memory_store import retention_scan, retention_scan_budget
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_quota import owner_logical_usage_bytes
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    owner_conversation_roots,
    resolve_storage_lane,
    validate_lane_receipt,
)
from agent_py_agent.tests.test_display_archive import _file_calls
from agent_py_agent.tests.test_s8_5_sharded_directories import legacy_archive

NOW = 2_000_000_000.0
DAY = 86400


@pytest.fixture
def owners(tmp_path, monkeypatch):
    """每个 owner 有两处会话根；固定引用扫描的单调时钟，使单轮生命周期断言可重复。"""
    monkeypatch.setattr(retention_scan_budget, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(archive, "time", lambda: NOW)
    result = []
    for name in ("owner-a", "owner-b"):
        home = home_paths(tmp_path / name)
        if name == "owner-b":
            home = home_paths_with_owner(home, resolve_owner_home(home.root, OwnerIdentity.provider_user("feishu", "synthetic")))
        roots = (
            home.owner_home_dir / "conversations",
            home.owner_workspace_dir / "runtime" / "workspaces" / "scope-test" / "conversations",
        )
        for root in roots:
            (root / "threads").mkdir(parents=True)
        home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()))
        assert owner_conversation_roots(home) == roots
        result.append((home, roots))
    return result


def store(root):
    return SimpleNamespace(storage=SimpleNamespace(root=root), threads=SimpleNamespace(load=lambda _: True))


def day_path(root, archive_id):
    return archive._day_path(root, int(archive_id[:4], 16))


def write_archive(root, *, age=0, text="展示原文" * 4000):
    with patch.object(archive, "time", lambda: NOW - age * DAY):
        return archive.archive_display_rows(
            SimpleNamespace(conversation_store=store(root)), thread_id="thread-w13", rows=[{"text": text}],
        )


def request(home, cursor=None, *, now=NOW, maximum=128, commit=None, legal_hold=False):
    return StorageLaneRequest(
        kind="display_archives", home=home, now=now, cursor={} if cursor is None else cursor,
        budget=StorageLaneBudget(maximum, None, None), legal_hold=legal_hold,
        include_global_indexes=False, pressure=None, commit=commit,
    )


def drain(home, *, now=NOW, maximum=128, commit=None):
    cursor, receipts = {}, []
    for _ in range(500):
        receipt = maintenance.maintain_display_archives_lane(
            request(home, cursor, now=now, maximum=maximum, commit=commit),
        )
        assert validate_lane_receipt(receipt) == receipt
        receipts.append(receipt)
        if receipt["complete"]:
            assert receipt["cursor"] == {}
            return receipts
        cursor = receipt["cursor"]
    pytest.fail("归档通道未在有界轮次内完成")


def contents(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_lane_roundtrip_lifecycle_in_two_owner_writer_roots(owners):
    cases = []
    for home, roots in owners:
        rows = []
        for root in roots:
            old = write_archive(root, age=15)
            middle = write_archive(root, age=14)
            fresh = write_archive(root)
            before = [archive.read_display_archive_page(store(root), middle, page)["rows"]
                      for page in range(middle["page_count"])]
            assert middle["page_count"] > 1
            fresh_dir = day_path(root, fresh["archive_id"])
            rows.append((root, old, middle, fresh, before, fresh_dir.read_bytes()))
        cases.append((home, rows))
    other_before = contents(owners[1][0].owner_home_dir)
    assert resolve_storage_lane("display_archives") is maintenance.maintain_display_archives_lane
    for index, (home, rows) in enumerate(cases):
        receipts = drain(home)
        assert not any(row.get("errors") for row in receipts)
        assert sum(row.get("deleted_items", 0) for row in receipts) == 2
        if index == 0:
            assert contents(owners[1][0].owner_home_dir) == other_before
        for root, old, middle, fresh, before, fresh_before in rows:
            old_dir = day_path(root, old["archive_id"])
            assert not old_dir.exists()
            with pytest.raises(archive.DisplayArchiveError) as caught:
                archive.read_display_archive_page(store(root), old, 0)
            assert caught.value.code == "DISPLAY_ARCHIVE_EXPIRED"
            assert [archive.read_display_archive_page(store(root), middle, page)["rows"]
                    for page in range(middle["page_count"])] == before
            assert day_path(root, fresh["archive_id"]).read_bytes() == fresh_before
        drain(home, now=NOW + 31 * DAY)
        assert all(not day_path(root, fresh["archive_id"]).exists()
                   for root, _, _, fresh, *_ in rows)


def test_conversation_message_reference_projection_pins_archive(owners, monkeypatch):
    home, roots = owners[0]
    pinned = write_archive(roots[0], age=15)
    sibling = write_archive(roots[0], age=15)
    unpinned = write_archive(roots[0], age=16)
    legacy, folder = legacy_archive(roots[0] / "display_archives", form="stub")
    # 引用来源是规范线程中保留的消息投影；正文中仅提及 ID 不产生 pin。
    thread = ConversationThread(
        thread_id="thread-w13", canonical_user_id="owner-a",
        metadata={"message": {"role": "assistant", "display_archive_ref": [pinned, legacy],
                              "content": unpinned["archive_id"]}},
    )
    (roots[0] / "threads" / "thread-w13.json").write_text(json.dumps(thread.to_dict()))
    # 首片真实耗尽时，两档均应保留；下一轮按完整引用投影仅清无引用档。
    ticks = iter((0.0,))
    deadline = retention_scan_budget.RETENTION_SCAN_SLICE_MS / 1000
    monkeypatch.setattr(retention_scan_budget, "time", SimpleNamespace(monotonic=lambda: next(ticks, deadline)))
    deferred = drain(home)
    assert sum(row.get("skipped", {}).get("pins_incomplete", 0) for row in deferred) == 1
    assert all(not row["deleted_items"] and not row.get("errors") for row in deferred)
    for reference in (pinned, unpinned):
        assert archive.read_display_archive_page(store(roots[0]), reference, 0)["rows"]
    drain(home)
    assert folder.exists() and archive.read_display_archive_page(store(roots[0]), sibling, 0)["rows"]
    assert archive.read_display_archive_page(store(roots[0]), pinned, 0)["rows"]
    assert not day_path(roots[0], unpinned["archive_id"]).exists()


def test_incomplete_pins_prevent_writes_and_are_fetched_once(owners, monkeypatch):
    home, roots = owners[0]
    reference = write_archive(roots[0], age=15)
    calls, commits = [], []

    def incomplete(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(ids=set(), complete=False), False

    def commit(operation):
        commits.append(1)
        return operation()

    monkeypatch.setattr(retention_scan, "current_retention_pins", incomplete)
    expired = maintenance.maintain_display_archives_lane(request(home, commit=commit))
    assert expired["deleted_items"] == 0 and expired["skipped"]["pins_incomplete"] == 1
    assert len(calls) == 1 and not commits
    assert calls[0][0][1] == roots
    assert calls[0][1]["now"].timestamp() == NOW
    assert archive.read_display_archive_page(store(roots[0]), reference, 0)["rows"]


def test_legal_hold_keeps_cursor_and_every_byte_without_discovery_or_commit(owners, monkeypatch):
    from agent_py_agent.agent.user_space import storage_lanes

    home, roots = owners[0]
    write_archive(roots[0], age=60)
    before = contents(home.owner_home_dir)
    cursor = {"root": str(roots[0]), "phase": "expire"}

    def forbidden(*args):
        pytest.fail("法律保留不应发现或改写目录")

    monkeypatch.setattr(storage_lanes, "owner_conversation_roots", forbidden)
    row = maintenance.maintain_display_archives_lane(request(home, cursor, legal_hold=True, commit=forbidden))
    assert row == {"cursor": cursor, "complete": True, "items": 0, "bytes": 0, "deferred_reason": "legal_hold"}
    assert contents(home.owner_home_dir) == before


def test_expiry_reduces_exact_logical_usage(owners):
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        home, roots = owners[0]
        reference = write_archive(roots[0], age=15, text="配额中的真实正文" * 6000)
        before = owner_logical_usage_bytes(home.owner_home_dir, exact=True)
        row = maintenance.maintain_display_archives_lane(
            request(home, {"root": str(roots[0]), "phase": "expire"}),
        )
        after = owner_logical_usage_bytes(home.owner_home_dir, exact=True)
        assert row["deleted_items"] == 1 and row["bytes"] == 0
        assert "freed_bytes" not in row and 0 < after < before
        assert not day_path(roots[0], reference["archive_id"]).exists()
        assert after == sum(path.stat().st_size for path in home.owner_home_dir.rglob("*") if path.is_file())


def test_symlinked_workspace_levels_never_reach_other_owner(owners):
    home, roots = owners[0]
    other_home, other_roots = owners[1]
    write_archive(other_roots[0], age=60)
    before = contents(other_home.owner_home_dir)
    runtime = roots[1].parent.parent
    (runtime / "linked-scope").symlink_to(other_roots[0].parent, target_is_directory=True)
    unsafe = runtime / "linked-conversations"
    unsafe.mkdir()
    (unsafe / "conversations").symlink_to(other_roots[0], target_is_directory=True)
    assert owner_conversation_roots(home) == roots
    drain(home)
    assert contents(other_home.owner_home_dir) == before


def test_windows_branch_preserves_without_discovery(owners, monkeypatch):
    home, _ = owners[0]
    monkeypatch.setattr(maintenance, "os", SimpleNamespace(name="nt"))
    row = maintenance.maintain_display_archives_lane(request(home))
    assert row == {"cursor": {}, "complete": True, "items": 0, "bytes": 0, "deferred_reason": "posix_only"}


def test_missing_roots_and_stale_cursors_complete_without_writes(owners):
    home, roots = owners[0]
    rootless = replace(home, owner_home_dir=home.owner_home_dir / "absent")
    assert maintenance.maintain_display_archives_lane(request(rootless))["complete"]
    stale = {"root": str(home.owner_home_dir / "zz-no-longer-present"), "phase": "expire"}
    assert maintenance.maintain_display_archives_lane(request(home, stale))["cursor"] == {}
    assert not any((root / "display_archives").exists() for root in roots)


def test_missing_retention_policy_cannot_authorize_expiry(owners):
    home, roots = owners[0]
    reference = write_archive(roots[0], age=60)
    home.owner_retention_json.unlink()
    row = maintenance.maintain_display_archives_lane(
        request(home, {"root": str(roots[0]), "phase": "expire"}),
    )
    assert row["deleted_items"] == 0 and row["skipped"]["pins_incomplete"] == 1
    assert row["errors"] == [{"code": "display_archive_errors", "path": "conversations"}]
    assert archive.read_display_archive_page(store(roots[0]), reference, 0)["rows"]


@pytest.mark.parametrize("flat", [False, True])
def test_legacy_pages_bundle_and_tombstone(owners, flat):
    home, (root, _) = owners[0]
    legacy = root / "display_archives"
    for form in ("page", "bundle", "stub"):
        ref, directory = legacy_archive(legacy, form=form, flat=flat)
        if form == "stub":
            with pytest.raises(archive.DisplayArchiveError) as caught:
                archive.read_display_archive_page(store(root), ref, 0)
            assert caught.value.code == "DISPLAY_ARCHIVE_EXPIRED"
        else:
            assert archive.read_display_archive_page(store(root), ref, 0)["rows"][0]["text"] == "旧原文"
        os.utime(directory, (NOW - 13 * DAY,) * 2)
    assert sum(r["deleted_items"] for r in drain(home)) == 0 and directory.exists()
    assert sum(r["deleted_items"] for r in drain(home, now=NOW + 2 * DAY)) == 3 and not directory.exists()


def test_preserve_bad_leaves_and_unknown_names(owners):
    home, (root, other) = owners[0]
    write_archive(root, age=15)
    write_archive(other, age=15)
    days = root / "display_days"
    (days / "2024-02-31.pages").touch()
    (days / "2024-02-01.notes").touch()
    (days / "2024-01-01.pages").symlink_to(home.owner_retention_json)
    legacy = root / "display_archives"
    broken = [legacy_archive(legacy)[1] for _ in range(3)]
    (broken[0] / "extra").touch()
    (broken[1] / "1.json").symlink_to(home.owner_retention_json)
    os.link(days / "2024-02-01.notes", broken[2] / "1.json")
    for folder in broken:
        os.utime(folder, (NOW - 15 * DAY,) * 2)
    before = contents(legacy)
    rows = drain(home)
    assert rows[0]["errors"] and sum(r["deleted_items"] for r in rows) == 2
    assert len(list(days.iterdir())) == 3 and contents(legacy) == before


def test_old_folder_cost_and_cursor_after_interruption(owners):
    counts = []
    for size, (home, (root, _)) in zip((128, 1280), owners, strict=True):
        bucket = root / "display_archives/aa"
        bucket.mkdir(parents=True)
        write_archive(root)
        obsolete = root / ".display_archives.cursor.json"
        obsolete.touch()
        for index in range(size):
            folder = bucket / f"aa00000000004{index:019x}"
            folder.mkdir()
            (folder / "0.json").write_text('{"rows":[]}')
            os.utime(folder, (NOW,) * 2)

        def measured(action):
            value, calls = _file_calls(action)
            print(size, len(calls), calls.count("scandir"), calls.count("lstat"))
            assert calls.count("scandir") == 2 and calls.count("lstat") == 129 and "read" not in calls
            counts.append(len(calls))
            return value

        first = maintenance.maintain_display_archives_lane(request(home, commit=measured))
        cursor = json.loads(json.dumps(first["cursor"]))
        assert cursor == {"root": str(root), "bucket": "aa", "after": f"aa00000000004{127:019x}"}
        assert first["items"] == 128 and not obsolete.exists()
    assert counts[0] == counts[1]
    empty = bucket / ("aa" + "f" * 30)
    empty.mkdir()
    (folder / (".pages_bundle.json." + "a" * 32 + ".tmp")).touch()
    for path in (empty, folder):
        os.utime(path, (NOW - 15 * DAY,) * 2)
    with patch.object(maintenance, "_remove_old", side_effect=SystemExit), pytest.raises(SystemExit):
        maintenance.maintain_display_archives_lane(request(home, cursor))
    with patch.object(maintenance, "_expire_days", side_effect=AssertionError):
        while cursor:
            row = maintenance.maintain_display_archives_lane(request(home, cursor, maximum=999))
            assert row["items"] <= 128 and not row["errors"]
            cursor = row["cursor"]
    assert not empty.exists() and not folder.exists() and not obsolete.exists()
